"""CLI entry point and crawl orchestration loop."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from scraper.browser import BrowserManager
from scraper.config import (
    DEFAULT_USER_AGENT,
    ScraperConfig,
    is_same_domain,
    load_urls,
    matches_url_filters,
    normalize_url,
)
from scraper.exporter import export_all, save_page_assets
from scraper.extractor import extract_page_data
from scraper.pagination import discover_pagination_links
from scraper.robots import RobotsChecker, discover_sitemap_pages
from scraper.state import CrawlState, QueueItem

logger = logging.getLogger("scraper")

_BINARY_EXTENSIONS = {
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".7z",
    ".rar",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".mp3",
    ".mp4",
    ".wav",
    ".avi",
    ".mov",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".exe",
    ".dmg",
    ".iso",
    ".apk",
}


def _has_binary_extension(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return any(path.endswith(ext) for ext in _BINARY_EXTENSIONS)


def _meta_forbids_follow(meta_robots: str) -> bool:
    tokens = {tok.strip().lower() for tok in meta_robots.replace(";", ",").split(",") if tok.strip()}
    return "nofollow" in tokens or "none" in tokens


def _should_stop(stop_flag: dict[str, bool], stop_event: threading.Event | None) -> bool:
    return bool(stop_flag["stop"] or (stop_event is not None and stop_event.is_set()))


def _sleep_respecting_signal(
    seconds: float,
    stop_flag: dict[str, bool],
    stop_event: threading.Event | None = None,
) -> bool:
    """Sleep up to `seconds`, returning False early if interrupted."""
    if seconds <= 0:
        return not _should_stop(stop_flag, stop_event)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if _should_stop(stop_flag, stop_event):
            return False
        remaining = end - time.monotonic()
        time.sleep(min(0.25, max(0.0, remaining)))
    return not _should_stop(stop_flag, stop_event)


def run_scraper(
    config: ScraperConfig,
    stop_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute the Playwright crawl and export results to output_dir."""
    if not config.urls:
        raise ValueError("No valid target URLs provided.")
    if config.max_pages <= 0:
        raise ValueError("max_pages must be positive.")

    run_start = time.monotonic()
    stop_flag = {"stop": False}

    def _emit_progress(current_url: str = "", phase: str = "running") -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                {
                    "phase": phase,
                    "current_url": current_url,
                    "queue_size": len(state.queue),
                    "stats": dict(state.stats),
                    "issues": list(state.issues),
                    "elapsed_seconds": round(time.monotonic() - run_start, 2),
                }
            )
        except Exception:
            pass

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.warning("Received signal %s; saving progress and shutting down gracefully...", signum)
        stop_flag["stop"] = True

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
    try:
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)
    except ValueError:
        # Running inside a non-main thread (e.g. test harness).
        pass

    state = CrawlState.load_or_init(
        output_dir=config.output_dir,
        seed_urls=config.urls,
        resume=config.resume,
        session_id=config.session_id,
    )

    allowed_hosts: set[str] = set()
    for seed in state.seed_urls:
        host = (urlsplit(seed).hostname or "").lower()
        if host:
            allowed_hosts.add(host)

    robots_checker = RobotsChecker(user_agent=config.user_agent) if config.respect_robots else None

    if config.strategy == "deep" and config.discover_sitemap and state.stats["pages_scraped"] == 0:
        seen_origins: set[str] = set()
        sitemap_budget = min(max(config.max_pages * 3, 50), 2000)
        for seed in state.seed_urls:
            parsed_seed = urlsplit(seed)
            origin_key = f"{parsed_seed.scheme}://{parsed_seed.netloc}"
            if origin_key in seen_origins:
                continue
            seen_origins.add(origin_key)
            if robots_checker is not None and not robots_checker.is_allowed(seed):
                continue
            sm_urls = discover_sitemap_pages(
                seed_url=seed,
                allowed_hosts=allowed_hosts,
                user_agent=config.user_agent,
                allow_subdomains=config.allow_subdomains,
                robots_checker=robots_checker,
                max_urls=sitemap_budget,
            )
            added = 0
            for sm_url in sm_urls:
                if _has_binary_extension(sm_url):
                    continue
                if not matches_url_filters(sm_url, config.include_patterns, config.exclude_patterns):
                    continue
                if robots_checker is not None and not robots_checker.is_allowed(sm_url):
                    continue
                if state.enqueue(QueueItem(url=sm_url, depth=1, source_url=f"{origin_key}/sitemap.xml")):
                    added += 1
            if added:
                logger.info("Discovered %d domain page(s) from sitemap for %s", added, origin_key)

    last_request_by_host: dict[str, float] = {}
    stop_reason = "queue_exhausted"
    processed_since_checkpoint = 0

    try:
        _emit_progress(phase="starting")
        with BrowserManager(
            user_agent=config.user_agent,
            headless=config.headless,
            navigation_timeout_ms=config.navigation_timeout_ms,
            network_idle_timeout_ms=config.network_idle_timeout_ms,
        ) as browser:
            while state.queue:
                if _should_stop(stop_flag, stop_event):
                    stop_reason = "user_stopped" if (stop_event is not None and stop_event.is_set()) else "signal_interrupted"
                    break
                if state.stats["pages_scraped"] >= config.max_pages:
                    stop_reason = "max_pages_reached"
                    break
                elapsed_minutes = (time.monotonic() - run_start) / 60.0
                if elapsed_minutes >= config.max_runtime_minutes:
                    stop_reason = "max_runtime_reached"
                    break

                item = state.pop_next()
                if item is None:
                    break
                if item.url in state.visited_urls:
                    continue

                if _has_binary_extension(item.url):
                    state.mark_visited(item.url, "non_html")
                    state.stats["pages_non_html"] += 1
                    continue

                if not matches_url_filters(item.url, config.include_patterns, config.exclude_patterns):
                    state.mark_visited(item.url, "filtered_out")
                    continue

                robots_delay: float | None = None
                if robots_checker is not None:
                    allowed, robots_reason = robots_checker.check_url(item.url)
                    if not allowed:
                        logger.warning("Skipping %s (%s)", item.url, robots_reason)
                        state.mark_visited(item.url, "skipped_robots")
                        state.stats["pages_skipped_robots"] += 1
                        state.add_issue(item.url, "skipped_robots", robots_reason)
                        _emit_progress(current_url=item.url, phase="running")
                        continue
                    robots_delay = robots_checker.get_crawl_delay(item.url)

                host = (urlsplit(item.url).hostname or "").lower()
                effective_delay = max(config.delay_seconds, robots_delay or 0.0)
                if host in last_request_by_host and effective_delay > 0:
                    elapsed_since_last = time.monotonic() - last_request_by_host[host]
                    wait_needed = effective_delay - elapsed_since_last
                    if wait_needed > 0:
                        if not _sleep_respecting_signal(wait_needed, stop_flag, stop_event):
                            state.enqueue(item, prioritize=True)
                            stop_reason = "user_stopped" if (stop_event is not None and stop_event.is_set()) else "signal_interrupted"
                            break

                _emit_progress(current_url=item.url, phase="scraping")
                logger.info(
                    "[%d/%d] Scraping %s (depth=%d, queue=%d)",
                    state.stats["pages_scraped"] + 1,
                    config.max_pages,
                    item.url,
                    item.depth,
                    len(state.queue),
                )

                results = browser.fetch_page_sequence(
                    url=item.url,
                    capture_screenshot=config.save_screenshots,
                    wait_selector=config.wait_selector,
                    wait_after_load_ms=config.wait_after_load_ms,
                    scroll_steps=config.scroll_steps,
                    scroll_pause_ms=config.scroll_pause_ms,
                    load_more_selector=config.load_more_selector,
                    next_selector=config.next_selector if config.pagination_mode != "off" else None,
                    max_pagination_pages=max(1, config.max_pagination_pages - item.pagination_depth + 1),
                )
                last_request_by_host[host] = time.monotonic()

                for res in results:
                    if state.stats["pages_scraped"] >= config.max_pages:
                        stop_reason = "max_pages_reached"
                        break

                    if res.blocked:
                        reason = res.block_reason or "access_blocked"
                        issue_url = item.url if res.pagination_page == 1 else f"{item.url}#page-{res.pagination_page}"
                        logger.warning("Access restricted at %s (%s); respecting restriction.", res.final_url, reason)
                        if res.pagination_page == 1:
                            state.mark_visited(item.url, "blocked")
                        state.stats["pages_blocked"] += 1
                        state.add_issue(issue_url, "blocked", reason)
                        break

                    if res.error:
                        issue_url = item.url if res.pagination_page == 1 else f"{item.url}#page-{res.pagination_page}"
                        if res.error.startswith("non_html_content_type:"):
                            if res.pagination_page == 1:
                                state.mark_visited(item.url, "non_html")
                            state.stats["pages_non_html"] += 1
                            state.add_issue(issue_url, "non_html", res.error)
                        else:
                            logger.warning("Error scraping %s: %s", issue_url, res.error)
                            if res.pagination_page == 1:
                                state.mark_visited(item.url, "error")
                            state.stats["pages_errored"] += 1
                            state.add_issue(issue_url, "error", res.error)
                        break

                    try:
                        normalized_final = normalize_url(res.final_url)
                    except ValueError:
                        normalized_final = item.url

                    final_host = (urlsplit(normalized_final).hostname or "").lower()
                    if item.depth == 0 and final_host and final_host not in allowed_hosts:
                        allowed_hosts.add(final_host)
                    elif item.depth > 0 and not is_same_domain(
                        normalized_final, allowed_hosts, allow_subdomains=config.allow_subdomains
                    ):
                        logger.info("Skipping off-domain redirect from %s -> %s", item.url, normalized_final)
                        state.mark_visited(item.url, "off_domain_redirect")
                        break

                    if res.pagination_page == 1 and normalized_final != item.url and normalized_final in state.visited_urls:
                        state.mark_visited(item.url, "skipped_duplicate_content")
                        state.stats["pages_skipped_duplicate"] += 1
                        break

                    effective_pag_page = item.pagination_depth + (res.pagination_page - 1)
                    record = extract_page_data(
                        html=res.html,
                        url=normalized_final if res.pagination_page > 1 and normalized_final != item.url else item.url,
                        final_url=normalized_final,
                        allowed_hosts=allowed_hosts,
                        allow_subdomains=config.allow_subdomains,
                        status_code=res.status_code,
                        content_type=res.content_type,
                        title_override=res.title,
                        depth=item.depth,
                        source_url=item.source_url,
                        is_pagination=item.is_pagination or res.pagination_page > 1,
                        pagination_page=effective_pag_page,
                    )

                    if config.deduplicate_content and record["content_hash"] in state.content_hashes:
                        logger.info("Skipping duplicate content at %s", item.url)
                        state.mark_visited(item.url, "skipped_duplicate_content")
                        if res.pagination_page == 1:
                            state.mark_visited(normalized_final, "skipped_duplicate_content")
                        state.stats["pages_skipped_duplicate"] += 1
                        continue

                    rec_idx = state.next_record_index()
                    html_rel, shot_rel = save_page_assets(
                        output_dir=config.output_dir,
                        index=rec_idx,
                        url=record["url"],
                        pagination_page=effective_pag_page,
                        html=res.html,
                        screenshot_bytes=res.screenshot_bytes,
                        save_html=config.save_html,
                        save_screenshots=config.save_screenshots,
                    )
                    record["html_file"] = html_rel
                    record["screenshot_file"] = shot_rel

                    state.append_page_record(record)
                    state.mark_visited(item.url, "ok")
                    if res.pagination_page == 1:
                        state.mark_visited(normalized_final, "ok")

                    if (
                        res.pagination_page == 1
                        and config.pagination_mode != "off"
                        and item.pagination_depth < config.max_pagination_pages
                    ):
                        pag_urls = discover_pagination_links(
                            res.html,
                            current_url=normalized_final,
                            allowed_hosts=allowed_hosts,
                            mode=config.pagination_mode,
                            next_selector=config.next_selector,
                            allow_subdomains=config.allow_subdomains,
                        )
                        for p_url in reversed(pag_urls):
                            if _has_binary_extension(p_url):
                                continue
                            if not matches_url_filters(p_url, config.include_patterns, config.exclude_patterns):
                                continue
                            state.enqueue(
                                QueueItem(
                                    url=p_url,
                                    depth=item.depth,
                                    source_url=normalized_final,
                                    is_pagination=True,
                                    pagination_depth=item.pagination_depth + 1,
                                ),
                                prioritize=True,
                            )

                    if config.strategy == "deep" and item.depth < config.max_depth:
                        meta_robots = (record.get("meta") or {}).get("robots", "")
                        if not (config.respect_robots and _meta_forbids_follow(meta_robots)):
                            for link in record.get("links", []):
                                if not link.get("is_internal"):
                                    continue
                                if config.respect_robots and link.get("is_nofollow"):
                                    continue
                                target_url = link["url"]
                                if _has_binary_extension(target_url):
                                    continue
                                if not matches_url_filters(
                                    target_url, config.include_patterns, config.exclude_patterns
                                ):
                                    continue
                                state.enqueue(
                                    QueueItem(
                                        url=target_url,
                                        depth=item.depth + 1,
                                        source_url=normalized_final,
                                    )
                                )

                processed_since_checkpoint += 1
                if processed_since_checkpoint >= max(1, config.checkpoint_interval):
                    state.save()
                    processed_since_checkpoint = 0

                _emit_progress(current_url=item.url, phase="running")

                if stop_reason != "queue_exhausted":
                    break

            else:
                stop_reason = "queue_exhausted"

    finally:
        try:
            signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, prev_sigterm)
        except ValueError:
            pass

        state.save()
        elapsed = time.monotonic() - run_start
        summary = export_all(
            output_dir=config.output_dir,
            state=state,
            strategy=config.strategy,
            stop_reason=stop_reason,
            elapsed_seconds=elapsed,
        )
        _emit_progress(phase="finished")

    logger.info(
        "Run finished (%s): %d pages scraped, %d pending in queue, %.1fs elapsed.",
        stop_reason,
        state.stats["pages_scraped"],
        len(state.queue),
        summary["elapsed_seconds"],
    )
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Automated Playwright Chromium web scraper for GitHub Actions and local runs."
    )
    parser.add_argument("--urls", nargs="*", default=None, help="Target URLs (space or comma separated).")
    parser.add_argument("--urls-file", type=Path, default=Path("urls.txt"), help="File containing seed URLs.")
    parser.add_argument("--output-dir", type=Path, default=Path("output"), help="Directory for outputs and state.")
    parser.add_argument("--strategy", choices=["deep", "single"], default="deep", help="Crawl strategy.")
    parser.add_argument("--max-pages", type=int, default=100, help="Maximum total pages to scrape.")
    parser.add_argument("--max-depth", type=int, default=3, help="Maximum crawl depth for deep mode.")
    parser.add_argument("--allow-subdomains", action="store_true", help="Include subdomains of seed hosts.")
    parser.add_argument("--no-sitemap", action="store_true", help="Disable automatic sitemap.xml page discovery.")
    parser.add_argument(
        "--pagination-mode",
        choices=["auto", "selector", "off"],
        default="auto",
        help="Pagination discovery mode.",
    )
    parser.add_argument("--next-selector", default=None, help="CSS selector for Next Page link/button.")
    parser.add_argument("--load-more-selector", default=None, help="CSS selector for Load More button.")
    parser.add_argument("--max-pagination-pages", type=int, default=20, help="Max pagination steps per URL.")
    parser.add_argument("--scroll-steps", type=int, default=3, help="Scroll steps to trigger lazy loading.")
    parser.add_argument("--scroll-pause-ms", type=int, default=600, help="Pause between scroll steps (ms).")
    parser.add_argument("--wait-selector", default=None, help="Optional CSS selector to wait for after load.")
    parser.add_argument("--wait-after-load-ms", type=int, default=500, help="Extra settle wait after load (ms).")
    parser.add_argument("--nav-timeout-ms", type=int, default=30000, help="Page navigation timeout (ms).")
    parser.add_argument("--delay", type=float, default=1.0, help="Polite delay between requests per domain (s).")
    parser.add_argument("--no-robots", action="store_true", help="Do not enforce robots.txt rules.")
    parser.add_argument("--no-html", action="store_true", help="Do not save raw rendered HTML files.")
    parser.add_argument("--no-screenshots", action="store_true", help="Do not save PNG screenshots.")
    parser.add_argument("--no-deduplicate-content", action="store_true", help="Allow duplicate content records.")
    parser.add_argument("--no-resume", action="store_true", help="Start a fresh crawl, ignoring prior state.")
    parser.add_argument("--session-id", default="default", help="Session identifier recorded in state.")
    parser.add_argument("--checkpoint-interval", type=int, default=5, help="Save state every N pages.")
    parser.add_argument("--max-runtime-minutes", type=float, default=340.0, help="Graceful time limit in minutes.")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="Custom User-Agent header.")
    parser.add_argument("--headed", action="store_true", help="Launch Chromium in non-headless mode.")
    parser.add_argument("--include-pattern", action="append", default=[], help="Regex URL allow filter.")
    parser.add_argument("--exclude-pattern", action="append", default=[], help="Regex URL exclude filter.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    urls = load_urls(cli_urls=args.urls, urls_file=args.urls_file)
    if not urls:
        logger.error("No valid URLs provided via --urls or %s.", args.urls_file)
        return 1

    config = ScraperConfig(
        urls=urls,
        output_dir=args.output_dir,
        strategy=args.strategy,
        max_pages=args.max_pages,
        max_depth=args.max_depth,
        allow_subdomains=args.allow_subdomains,
        discover_sitemap=not args.no_sitemap,
        pagination_mode=args.pagination_mode,
        next_selector=args.next_selector or None,
        load_more_selector=args.load_more_selector or None,
        max_pagination_pages=args.max_pagination_pages,
        scroll_steps=args.scroll_steps,
        scroll_pause_ms=args.scroll_pause_ms,
        wait_selector=args.wait_selector or None,
        wait_after_load_ms=args.wait_after_load_ms,
        navigation_timeout_ms=args.nav_timeout_ms,
        delay_seconds=args.delay,
        respect_robots=not args.no_robots,
        save_html=not args.no_html,
        save_screenshots=not args.no_screenshots,
        deduplicate_content=not args.no_deduplicate_content,
        resume=not args.no_resume,
        session_id=args.session_id,
        checkpoint_interval=args.checkpoint_interval,
        max_runtime_minutes=args.max_runtime_minutes,
        user_agent=args.user_agent,
        headless=not args.headed,
        include_patterns=args.include_pattern,
        exclude_patterns=args.exclude_pattern,
    )

    run_scraper(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
