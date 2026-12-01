"""Playwright Chromium browser automation and respectful block detection."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from playwright.sync_api import Browser, BrowserContext, Page, Playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from scraper.pagination import (
    click_load_more,
    has_js_next_button,
    scroll_for_dynamic_content,
)

logger = logging.getLogger(__name__)

_CHALLENGE_TITLE_RE = re.compile(
    r"(just a moment|attention required|access denied|verify you are human|"
    r"robot or human|bot verification|pardon our interruption|ddos-guard)",
    re.IGNORECASE,
)
_GATE_PHRASE_RE = re.compile(
    r"(verify you are human|are you a robot|human verification|"
    r"bot verification|checking your browser before accessing|"
    r"unusual traffic from your computer network|enable javascript and cookies to continue|"
    r"pardon our interruption)",
    re.IGNORECASE,
)
_CAPTCHA_HTML_MARKERS = (
    "/cdn-cgi/challenge-platform",
    "id=\"challenge-running\"",
    "id='challenge-running'",
    "id=\"cf-challenge-running\"",
    "class=\"cf-turnstile\"",
    "class='cf-turnstile'",
    "cf-turnstile-response",
    "g-recaptcha",
    "h-captcha",
    "altcha-widget",
    "data-sitekey",
)
_LOGIN_PATH_RE = re.compile(r"/(login|signin|sign-in|auth)(/|$|\?)", re.IGNORECASE)


@dataclass
class PageFetchResult:
    """Result of loading a page in Chromium."""

    requested_url: str
    final_url: str
    status_code: int | None
    content_type: str = ""
    title: str = ""
    html: str = ""
    screenshot_bytes: bytes | None = None
    blocked: bool = False
    block_reason: str | None = None
    error: str | None = None
    load_time_ms: int = 0
    pagination_page: int = 1
    headers: dict[str, str] = field(default_factory=dict)


def _extract_body_text_length(html: str) -> int:
    if not html:
        return 0
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "noscript", "svg"]):
        tag.decompose()
    body = soup.body or soup
    return len(re.sub(r"\s+", " ", body.get_text(" ", strip=True)))


def detect_access_block(
    status_code: int | None,
    requested_url: str,
    final_url: str,
    title: str,
    html: str,
) -> str | None:
    """Detect HTTP access blocks, CAPTCHAs, anti-bot gates, or login walls.

    Returns a descriptive block reason string, or None if access appears open.
    """
    if status_code == 401:
        return "http_401_unauthorized"
    if status_code == 403:
        return "http_403_forbidden"
    if status_code == 429:
        return "http_429_rate_limited"
    if status_code == 451:
        return "http_451_unavailable_legal"

    lower_html = html.lower()
    if _CHALLENGE_TITLE_RE.search(title or ""):
        return "anti_bot_challenge_title"

    if "/cdn-cgi/challenge-platform" in lower_html or 'id="challenge-running"' in lower_html:
        return "cloudflare_challenge"

    text_len = _extract_body_text_length(html)

    if text_len < 3000 and _GATE_PHRASE_RE.search(html):
        return "anti_bot_gate_detected"

    if (text_len < 1500 or status_code == 503) and any(marker in lower_html for marker in _CAPTCHA_HTML_MARKERS):
        return "captcha_or_challenge_detected"

    req_path = urlsplit(requested_url).path
    fin_path = urlsplit(final_url).path
    if (
        not _LOGIN_PATH_RE.search(req_path)
        and _LOGIN_PATH_RE.search(fin_path)
        and 'type="password"' in lower_html
        and text_len < 2000
    ):
        return "login_wall_redirect"

    return None


def _is_html_content_type(content_type: str) -> bool:
    if not content_type:
        return True
    ctype = content_type.split(";")[0].strip().lower()
    return ctype in ("text/html", "application/xhtml+xml", "")


class BrowserManager:
    """Manages headless Chromium lifecycle and page fetching via Playwright."""

    def __init__(
        self,
        user_agent: str,
        headless: bool = True,
        navigation_timeout_ms: int = 30000,
        network_idle_timeout_ms: int = 5000,
        viewport_width: int = 1440,
        viewport_height: int = 900,
        context_recycle_interval: int = 100,
    ) -> None:
        self.user_agent = user_agent
        self.headless = headless
        self.navigation_timeout_ms = navigation_timeout_ms
        self.network_idle_timeout_ms = network_idle_timeout_ms
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.context_recycle_interval = context_recycle_interval

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._pages_since_recycle = 0

    def __enter__(self) -> "BrowserManager":
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=self.headless,
            args=["--disable-dev-shm-usage", "--no-sandbox"],
        )
        self._create_context()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _create_context(self) -> None:
        if self._browser is None:
            raise RuntimeError("Browser has not been started")
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        self._context = self._browser.new_context(
            user_agent=self.user_agent,
            viewport={"width": self.viewport_width, "height": self.viewport_height},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            ignore_https_errors=False,
        )
        self._pages_since_recycle = 0

    def close(self) -> None:
        """Close browser context, browser, and Playwright cleanly."""
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def _ensure_context(self) -> BrowserContext:
        if self._context is None:
            self._create_context()
        elif self._pages_since_recycle >= self.context_recycle_interval:
            logger.info("Recycling Chromium browser context after %d pages", self._pages_since_recycle)
            self._create_context()
        assert self._context is not None
        return self._context

    def _wait_for_dynamic_render(
        self,
        page: Page,
        wait_selector: str | None,
        wait_after_load_ms: int,
        scroll_steps: int,
        scroll_pause_ms: int,
    ) -> None:
        if self.network_idle_timeout_ms > 0:
            try:
                page.wait_for_load_state("networkidle", timeout=self.network_idle_timeout_ms)
            except PlaywrightTimeoutError:
                logger.debug("Network idle wait timed out; continuing with rendered DOM.")

        try:
            page.wait_for_function(
                "() => document.body && document.body.innerText && document.body.innerText.trim().length > 0",
                timeout=min(self.network_idle_timeout_ms or 2000, 3000),
            )
        except Exception:
            pass

        if wait_selector:
            try:
                page.wait_for_selector(wait_selector, timeout=min(self.navigation_timeout_ms, 10000))
            except PlaywrightTimeoutError:
                logger.debug("Wait selector %r not found before timeout.", wait_selector)

        if scroll_steps > 0:
            scroll_for_dynamic_content(page, scroll_steps=scroll_steps, scroll_pause_ms=scroll_pause_ms)

        if wait_after_load_ms > 0:
            page.wait_for_timeout(wait_after_load_ms)

    def _capture_snapshot(
        self,
        page: Page,
        requested_url: str,
        status_code: int | None,
        content_type: str,
        headers: dict[str, str],
        capture_screenshot: bool,
        start_time: float,
        pagination_page: int = 1,
    ) -> PageFetchResult:
        final_url = page.url or requested_url
        title = ""
        try:
            title = page.title()
        except Exception:
            pass
        html = page.content()

        block_reason = detect_access_block(
            status_code=status_code,
            requested_url=requested_url,
            final_url=final_url,
            title=title,
            html=html,
        )
        if block_reason:
            return PageFetchResult(
                requested_url=requested_url,
                final_url=final_url,
                status_code=status_code,
                content_type=content_type,
                title=title,
                html=html,
                blocked=True,
                block_reason=block_reason,
                load_time_ms=int((time.monotonic() - start_time) * 1000),
                pagination_page=pagination_page,
                headers=headers,
            )

        screenshot_bytes: bytes | None = None
        if capture_screenshot:
            try:
                screenshot_bytes = page.screenshot(full_page=True, type="png")
            except Exception as exc:
                logger.warning("Failed to capture full-page screenshot for %s: %s", final_url, exc)

        return PageFetchResult(
            requested_url=requested_url,
            final_url=final_url,
            status_code=status_code,
            content_type=content_type,
            title=title,
            html=html,
            screenshot_bytes=screenshot_bytes,
            blocked=False,
            load_time_ms=int((time.monotonic() - start_time) * 1000),
            pagination_page=pagination_page,
            headers=headers,
        )

    def fetch_page_sequence(
        self,
        url: str,
        capture_screenshot: bool = True,
        wait_selector: str | None = None,
        wait_after_load_ms: int = 500,
        scroll_steps: int = 3,
        scroll_pause_ms: int = 600,
        load_more_selector: str | None = None,
        next_selector: str | None = None,
        max_pagination_pages: int = 20,
    ) -> list[PageFetchResult]:
        """Load a URL in Chromium, wait for dynamic content, and optionally step JS pagination.

        Returns one PageFetchResult for normal pages (including Load-More expansion),
        or multiple PageFetchResults if next_selector drives a JS-only Next button.
        """
        ctx = self._ensure_context()
        self._pages_since_recycle += 1
        page = ctx.new_page()
        page.set_default_timeout(self.navigation_timeout_ms)
        start_time = time.monotonic()

        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=self.navigation_timeout_ms)
            status_code = response.status if response else None
            headers = {k.lower(): v for k, v in response.headers.items()} if response else {}
            content_type = headers.get("content-type", "")

            if not _is_html_content_type(content_type):
                return [
                    PageFetchResult(
                        requested_url=url,
                        final_url=page.url or url,
                        status_code=status_code,
                        content_type=content_type,
                        error=f"non_html_content_type:{content_type}",
                        load_time_ms=int((time.monotonic() - start_time) * 1000),
                        headers=headers,
                    )
                ]

            self._wait_for_dynamic_render(
                page,
                wait_selector=wait_selector,
                wait_after_load_ms=wait_after_load_ms,
                scroll_steps=scroll_steps,
                scroll_pause_ms=scroll_pause_ms,
            )

            # Check for access restrictions before interacting with page controls.
            initial_block = detect_access_block(
                status_code=status_code,
                requested_url=url,
                final_url=page.url or url,
                title=page.title() if page else "",
                html=page.content(),
            )
            if initial_block:
                return [
                    PageFetchResult(
                        requested_url=url,
                        final_url=page.url or url,
                        status_code=status_code,
                        content_type=content_type,
                        title=page.title(),
                        html=page.content(),
                        blocked=True,
                        block_reason=initial_block,
                        load_time_ms=int((time.monotonic() - start_time) * 1000),
                        headers=headers,
                    )
                ]

            if load_more_selector and max_pagination_pages > 1:
                def _verify_unblocked(live_page: Page) -> bool:
                    return (
                        detect_access_block(
                            status_code=200,
                            requested_url=url,
                            final_url=live_page.url or url,
                            title=live_page.title(),
                            html=live_page.content(),
                        )
                        is None
                    )

                clicks = click_load_more(
                    page,
                    load_more_selector=load_more_selector,
                    max_clicks=max_pagination_pages - 1,
                    wait_ms=max(wait_after_load_ms, 800),
                    on_after_click=_verify_unblocked,
                )
                if clicks > 0:
                    logger.info("Clicked Load More %d time(s) on %s", clicks, url)

            results: list[PageFetchResult] = [
                self._capture_snapshot(
                    page=page,
                    requested_url=url,
                    status_code=status_code,
                    content_type=content_type,
                    headers=headers,
                    capture_screenshot=capture_screenshot,
                    start_time=start_time,
                    pagination_page=1,
                )
            ]

            if results[0].blocked:
                return results

            # If next_selector points to an in-page JS button (no navigable href), step pages here.
            if next_selector and max_pagination_pages > 1 and has_js_next_button(page, next_selector):
                seen_hashes = {hashlib.sha256(results[0].html.encode("utf-8", errors="replace")).hexdigest()}
                for pg_num in range(2, max_pagination_pages + 1):
                    if not has_js_next_button(page, next_selector):
                        break
                    step_start = time.monotonic()
                    try:
                        page.locator(next_selector).first.click(timeout=5000)
                        self._wait_for_dynamic_render(
                            page,
                            wait_selector=wait_selector,
                            wait_after_load_ms=max(wait_after_load_ms, 500),
                            scroll_steps=0,
                            scroll_pause_ms=0,
                        )
                    except Exception as exc:
                        logger.debug("JS next-button pagination ended at page %d: %s", pg_num, exc)
                        break

                    snap = self._capture_snapshot(
                        page=page,
                        requested_url=url,
                        status_code=200,
                        content_type=content_type,
                        headers=headers,
                        capture_screenshot=capture_screenshot,
                        start_time=step_start,
                        pagination_page=pg_num,
                    )
                    if snap.blocked:
                        results.append(snap)
                        break
                    html_hash = hashlib.sha256(snap.html.encode("utf-8", errors="replace")).hexdigest()
                    if html_hash in seen_hashes:
                        break
                    seen_hashes.add(html_hash)
                    results.append(snap)

            return results

        except Exception as exc:
            logger.warning("Failed to load %s: %s", url, exc)
            return [
                PageFetchResult(
                    requested_url=url,
                    final_url=page.url or url,
                    status_code=None,
                    error=str(exc),
                    load_time_ms=int((time.monotonic() - start_time) * 1000),
                )
            ]
        finally:
            try:
                page.close()
            except Exception:
                pass

    def fetch_page(self, url: str, **kwargs: Any) -> PageFetchResult:
        """Convenience wrapper returning the first PageFetchResult."""
        return self.fetch_page_sequence(url, **kwargs)[0]
