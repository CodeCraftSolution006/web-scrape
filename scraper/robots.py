"""Robots.txt compliance and Crawl-delay policy checker."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.robotparser import RobotFileParser

import requests

from scraper.config import get_origin

logger = logging.getLogger(__name__)


@dataclass
class _RobotsPolicy:
    parser: RobotFileParser | None
    allow_all: bool
    robots_url: str
    status_note: str = ""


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
                rp = RobotFileParser()
                rp.set_url(robots_url)
                rp.parse(resp.text.splitlines())
                policy = _RobotsPolicy(parser=rp, allow_all=False, robots_url=robots_url)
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
