"""Robots.txt compliance and Crawl-delay policy checker."""

from __future__ import annotations

import logging
import warnings
from dataclasses import dataclass
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from scraper.config import get_origin, is_same_domain, normalize_url

logger = logging.getLogger(__name__)


@dataclass
class _RobotsPolicy:
    parser: RobotFileParser | None
    allow_all: bool
    robots_url: str
    status_note: str = ""
    sitemap_urls: tuple[str, ...] = ()


class RobotsChecker:
    """Fetches, caches, and evaluates robots.txt policies per origin."""

    def __init__(
        self,
        user_agent: str,
        robots_token: str = "GitHubWebScraper",
        timeout_seconds: float = 10.0,
    ) -> None:
        self.user_agent = user_agent
        self.robots_token = robots_token
        self.timeout_seconds = timeout_seconds
        self._cache: dict[str, _RobotsPolicy] = {}

    def _load_policy(self, origin: str) -> _RobotsPolicy:
        if origin in self._cache:
            return self._cache[origin]

        robots_url = f"{origin}/robots.txt"
        try:
            resp = requests.get(
                robots_url,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_seconds,
                allow_redirects=True,
            )
            if resp.status_code in (401, 403):
                logger.warning("robots.txt returned %s at %s; disallowing origin.", resp.status_code, robots_url)
                rp = RobotFileParser()
                rp.disallow_all = True
                policy = _RobotsPolicy(
                    parser=rp,
                    allow_all=False,
                    robots_url=robots_url,
                    status_note=f"robots.txt returned HTTP {resp.status_code} at {robots_url}",
                )
            elif resp.status_code >= 400:
                # 404/410 and similar mean no robots restrictions per RFC 9309.
                policy = _RobotsPolicy(parser=None, allow_all=True, robots_url=robots_url)
            else:
                lines = resp.text.splitlines()
                rp = RobotFileParser()
                rp.set_url(robots_url)
                rp.parse(lines)
                sitemaps: list[str] = []
                for line in lines:
                    if line.lower().startswith("sitemap:"):
                        sm = line.split(":", 1)[1].strip()
                        if sm:
                            sitemaps.append(urljoin(origin, sm))
                policy = _RobotsPolicy(
                    parser=rp,
                    allow_all=False,
                    robots_url=robots_url,
                    sitemap_urls=tuple(sitemaps),
                )
        except requests.RequestException as exc:
            logger.warning("Failed to fetch %s (%s); defaulting to allow.", robots_url, exc)
            policy = _RobotsPolicy(parser=None, allow_all=True, robots_url=robots_url)

        self._cache[origin] = policy
        return policy

    def check_url(self, url: str) -> tuple[bool, str]:
        """Return (allowed, reason) for fetching url according to robots.txt."""
        origin = get_origin(url)
        policy = self._load_policy(origin)
        if policy.allow_all or policy.parser is None:
            return True, ""
        if policy.parser.disallow_all:
            return False, policy.status_note or f"disallowed by {policy.robots_url}"
        if policy.parser.can_fetch(self.robots_token, url):
            return True, ""
        return False, f"disallowed by {policy.robots_url} (website policy forbids automated scraping of this path)"

    def is_allowed(self, url: str) -> bool:
        """Return True if fetching url is permitted by robots.txt."""
        allowed, _ = self.check_url(url)
        return allowed

    def get_crawl_delay(self, url: str) -> float | None:
        """Return Crawl-delay in seconds for url if specified in robots.txt."""
        origin = get_origin(url)
        policy = self._load_policy(origin)
        if policy.allow_all or policy.parser is None:
            return None
        delay = policy.parser.crawl_delay(self.robots_token)
        if delay is None:
            return None
        return float(delay)

    def get_sitemap_urls(self, url: str) -> list[str]:
        """Return Sitemap URLs advertised in robots.txt plus default /sitemap.xml."""
        origin = get_origin(url)
        policy = self._load_policy(origin)
        candidates = list(policy.sitemap_urls)
        default_sm = f"{origin}/sitemap.xml"
        if default_sm not in candidates:
            candidates.append(default_sm)
        return candidates


def discover_sitemap_pages(
    seed_url: str,
    allowed_hosts: set[str],
    user_agent: str,
    allow_subdomains: bool = False,
    robots_checker: RobotsChecker | None = None,
    max_urls: int = 500,
    timeout_seconds: float = 10.0,
) -> list[str]:
    """Discover same-domain page URLs from robots.txt sitemaps or /sitemap.xml."""
    origin = get_origin(seed_url)
    if robots_checker is not None:
        sitemap_queue = robots_checker.get_sitemap_urls(seed_url)
    else:
        sitemap_queue = [f"{origin}/sitemap.xml"]

    discovered: list[str] = []
    seen_pages: set[str] = set()
    visited_sitemaps: set[str] = set()

    def _fetch_xml(sm_url: str) -> str:
        resp = requests.get(
            sm_url,
            headers={"User-Agent": user_agent},
            timeout=timeout_seconds,
            allow_redirects=True,
        )
        if resp.status_code != 200:
            return ""
        ctype = resp.headers.get("content-type", "").lower()
        if "xml" not in ctype and "<urlset" not in resp.text[:500].lower() and "<sitemapindex" not in resp.text[:500].lower():
            return ""
        return resp.text

    child_sitemaps: list[str] = []
    for sm_url in sitemap_queue[:5]:
        if len(discovered) >= max_urls or sm_url in visited_sitemaps:
            continue
        visited_sitemaps.add(sm_url)
        try:
            xml_text = _fetch_xml(sm_url)
        except requests.RequestException:
            continue
        if not xml_text:
            continue

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
            soup = BeautifulSoup(xml_text, "html.parser")
        is_index = soup.find("sitemapindex") is not None
        for loc in soup.find_all("loc"):
            raw = loc.get_text(strip=True)
            if not raw:
                continue
            if is_index:
                if raw not in visited_sitemaps and len(child_sitemaps) < 10:
                    child_sitemaps.append(raw)
                continue
            try:
                norm = normalize_url(raw)
            except ValueError:
                continue
            if norm not in seen_pages and is_same_domain(norm, allowed_hosts, allow_subdomains=allow_subdomains):
                seen_pages.add(norm)
                discovered.append(norm)
                if len(discovered) >= max_urls:
                    break

    for child_url in child_sitemaps:
        if len(discovered) >= max_urls or child_url in visited_sitemaps:
            break
        visited_sitemaps.add(child_url)
        try:
            xml_text = _fetch_xml(child_url)
        except requests.RequestException:
            continue
        if not xml_text:
            continue
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
            soup = BeautifulSoup(xml_text, "html.parser")
        for loc in soup.find_all("loc"):
            raw = loc.get_text(strip=True)
            if not raw:
                continue
            try:
                norm = normalize_url(raw)
            except ValueError:
                continue
            if norm not in seen_pages and is_same_domain(norm, allowed_hosts, allow_subdomains=allow_subdomains):
                seen_pages.add(norm)
                discovered.append(norm)
                if len(discovered) >= max_urls:
                    break

    return discovered
