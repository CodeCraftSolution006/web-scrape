"""Pagination discovery and dynamic in-page loading helpers."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from scraper.config import is_same_domain, normalize_url

logger = logging.getLogger(__name__)

_NEXT_TEXT_RE = re.compile(r"^(next|next\s*page|older|more|›|»|>)$", re.IGNORECASE)
_PAGINATION_CONTAINER_SELECTORS = (
    ".pagination a[href]",
    ".pager a[href]",
    ".page-numbers a[href]",
    "nav[aria-label*='pagination' i] a[href]",
    "[role='navigation'] a[href]",
)
_NEXT_LINK_SELECTORS = (
    "a[rel='next'][href]",
    "a.next[href]",
    "a.next-page[href]",
    "a.pagination-next[href]",
    "li.next > a[href]",
    "a[aria-label*='next' i][href]",
)


def _is_navigable_href(raw_href: str) -> bool:
    href = raw_href.strip()
    return bool(href) and not href.startswith(("#", "javascript:", "mailto:", "tel:", "data:"))


def _resolve_internal(
    raw_href: str,
    current_url: str,
    normalized_current: str,
    allowed_hosts: set[str],
    allow_subdomains: bool,
) -> str | None:
    if not _is_navigable_href(raw_href):
        return None
    resolved = urljoin(current_url, raw_href.strip())
    try:
        norm = normalize_url(resolved)
    except ValueError:
        return None
    if norm == normalized_current:
        return None
    if not is_same_domain(norm, allowed_hosts, allow_subdomains=allow_subdomains):
        return None
    return norm


def discover_pagination_links(
    html: str,
    current_url: str,
    allowed_hosts: set[str],
    mode: str = "auto",
    next_selector: str | None = None,
    allow_subdomains: bool = False,
) -> list[str]:
    """Discover next/pagination URLs from HTML markup."""
    if mode == "off":
        return []

    try:
        normalized_current = normalize_url(current_url)
    except ValueError:
        normalized_current = current_url

    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    discovered: list[str] = []
    seen: set[str] = set()

    def _add(raw_href: str) -> None:
        norm = _resolve_internal(
            raw_href,
            current_url=current_url,
            normalized_current=normalized_current,
            allowed_hosts=allowed_hosts,
            allow_subdomains=allow_subdomains,
        )
        if norm and norm not in seen:
            seen.add(norm)
            discovered.append(norm)

    if next_selector:
        for el in soup.select(next_selector):
            href = el.get("href")
            if href:
                _add(str(href))
        if mode == "selector" or discovered:
            return discovered

    if mode != "auto":
        return discovered

    for link in soup.find_all("link", href=True):
        rel_val = link.get("rel") or []
        rel_tokens = [str(r).lower() for r in (rel_val if isinstance(rel_val, list) else str(rel_val).split())]
        if "next" in rel_tokens:
            _add(str(link["href"]))

    for selector in _NEXT_LINK_SELECTORS:
        for el in soup.select(selector):
            href = el.get("href")
            if href:
                _add(str(href))

    for container_selector in _PAGINATION_CONTAINER_SELECTORS:
        for anchor in soup.select(container_selector):
            text = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))
            href = str(anchor.get("href") or "")
            if _NEXT_TEXT_RE.match(text):
                _add(href)

    for container_selector in _PAGINATION_CONTAINER_SELECTORS:
        for anchor in soup.select(container_selector):
            text = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))
            href = str(anchor.get("href") or "")
            if text.isdigit():
                _add(href)

    return discovered


def scroll_for_dynamic_content(
    page: Any,
    scroll_steps: int = 3,
    scroll_pause_ms: int = 600,
) -> int:
    """Scroll incrementally down the page to trigger lazy-loaded content."""
    if scroll_steps <= 0:
        return 0

    performed = 0
    try:
        prev_height = page.evaluate("() => document.body ? document.body.scrollHeight : 0")
    except Exception:
        return 0

    for _ in range(scroll_steps):
        try:
            page.evaluate("() => window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
            page.wait_for_timeout(scroll_pause_ms)
            performed += 1
            new_height = page.evaluate("() => document.body ? document.body.scrollHeight : 0")
            if new_height <= prev_height:
                break
            prev_height = new_height
        except Exception as exc:
            logger.debug("Scroll step stopped early: %s", exc)
            break

    try:
        page.evaluate("() => window.scrollTo(0, 0)")
    except Exception:
        pass
    return performed


def click_load_more(
    page: Any,
    load_more_selector: str,
    max_clicks: int = 10,
    wait_ms: int = 1000,
    on_after_click: Callable[[Any], bool] | None = None,
) -> int:
    """Click an in-page 'Load More' button until exhausted or max_clicks reached.

    If on_after_click returns False (e.g., access block detected), stops immediately.
    """
    if not load_more_selector or max_clicks <= 0:
        return 0

    clicks = 0
    for _ in range(max_clicks):
        locator = page.locator(load_more_selector).first
        try:
            if locator.count() == 0 or not locator.is_visible() or not locator.is_enabled():
                break
            before_html_len = len(page.content())
            before_text_len = page.evaluate("() => document.body ? document.body.innerText.length : 0")
            locator.click(timeout=5000)
            try:
                page.wait_for_load_state("networkidle", timeout=3000)
            except Exception:
                pass
            if wait_ms > 0:
                page.wait_for_timeout(wait_ms)

            if on_after_click and not on_after_click(page):
                break

            after_html_len = len(page.content())
            after_text_len = page.evaluate("() => document.body ? document.body.innerText.length : 0")
            clicks += 1
            if after_html_len == before_html_len and after_text_len == before_text_len:
                break
        except Exception as exc:
            logger.debug("Load-more click loop stopped: %s", exc)
            break

    return clicks


def has_js_next_button(page: Any, next_selector: str | None) -> bool:
    """Return True if next_selector points to a visible JS button without an HTTP href."""
    if not next_selector:
        return False
    locator = page.locator(next_selector).first
    try:
        if locator.count() == 0 or not locator.is_visible() or not locator.is_enabled():
            return False
        href = locator.get_attribute("href")
        if href and _is_navigable_href(href):
            return False
        disabled_attr = locator.get_attribute("disabled")
        aria_disabled = (locator.get_attribute("aria-disabled") or "").lower()
        return disabled_attr is None and aria_disabled != "true"
    except Exception:
        return False
