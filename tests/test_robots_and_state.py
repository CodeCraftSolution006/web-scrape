"""Unit tests for URL config, block detection, robots.txt, state resume, and export."""

from __future__ import annotations

import csv
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scraper.browser import detect_access_block
from scraper.config import is_same_domain, load_urls, normalize_url
from scraper.exporter import export_all
from scraper.robots import RobotsChecker, discover_sitemap_pages
from scraper.state import CrawlState, QueueItem


def test_url_normalization_and_domain_matching(tmp_path: Path):
    assert normalize_url("HTTPS://Example.COM:443#section") == "https://example.com/"
    assert normalize_url("http://example.com:80/a?x=1#top") == "http://example.com/a?x=1"

    assert is_same_domain("https://example.com/blog", {"example.com"}, allow_subdomains=False) is True
    assert is_same_domain("https://sub.example.com/blog", {"example.com"}, allow_subdomains=False) is False
    assert is_same_domain("https://sub.example.com/blog", {"example.com"}, allow_subdomains=True) is True

    urls_file = tmp_path / "urls.txt"
    urls_file.write_text("# comment\nhttps://example.com\nhttps://example.com/#dup\nhttps://example.org/a\n", encoding="utf-8")
    loaded = load_urls(urls_file=urls_file)
    assert loaded == ["https://example.com/", "https://example.org/a"]


def test_detect_access_block_distinguishes_gates_from_normal_pages():
    assert detect_access_block(403, "https://a.com", "https://a.com", "Forbidden", "<html>Forbidden</html>") == "http_403_forbidden"
    assert detect_access_block(429, "https://a.com", "https://a.com", "Too Many Requests", "") == "http_429_rate_limited"
    assert (
        detect_access_block(
            200,
            "https://a.com",
            "https://a.com",
            "Just a moment...",
            "<html><body><div id='challenge-running'>Checking your browser</div></body></html>",
        )
        is not None
    )
    assert (
        detect_access_block(
            200,
            "https://a.com/article",
            "https://a.com/article",
            "How CAPTCHAs Work",
            "<html><body><article>" + ("This educational article explains CAPTCHA design. " * 60) + "</article></body></html>",
        )
        is None
    )
    assert (
        detect_access_block(
            200,
            "https://a.com/dashboard",
            "https://a.com/login",
            "Sign in",
            '<html><body><form><input type="password" name="pw"></form></body></html>',
        )
        == "login_wall_redirect"
    )


def test_robots_checker_respects_disallow_and_crawl_delay():
    class _RobotsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body = b"User-agent: *\nDisallow: /private/\nCrawl-delay: 2\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RobotsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        checker = RobotsChecker(user_agent="TestBot/1.0")
        assert checker.is_allowed(f"http://127.0.0.1:{port}/public") is True
        allowed, reason = checker.check_url(f"http://127.0.0.1:{port}/private/secret")
        assert allowed is False
        assert f"http://127.0.0.1:{port}/robots.txt" in reason
        assert checker.get_crawl_delay(f"http://127.0.0.1:{port}/public") == 2.0
    finally:
        server.shutdown()
        server.server_close()


def test_discover_sitemap_pages_finds_same_domain_urls():
    class _SitemapHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            port_local = self.server.server_address[1]
            if self.path == "/robots.txt":
                body = f"User-agent: *\nAllow: /\nSitemap: http://127.0.0.1:{port_local}/sitemap.xml\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/sitemap.xml":
                xml = f"""<?xml version="1.0" encoding="UTF-8"?>
                <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
                  <url><loc>http://127.0.0.1:{port_local}/hidden-in-sitemap</loc></url>
                  <url><loc>https://other-domain.invalid/skip-me</loc></url>
                </urlset>""".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.end_headers()
                self.wfile.write(xml)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SitemapHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        checker = RobotsChecker(user_agent="TestBot/1.0")
        urls = discover_sitemap_pages(
            seed_url=f"http://127.0.0.1:{port}/",
            allowed_hosts={"127.0.0.1"},
            user_agent="TestBot/1.0",
            robots_checker=checker,
        )
        assert urls == [f"http://127.0.0.1:{port}/hidden-in-sitemap"]
    finally:
        server.shutdown()
        server.server_close()


def test_state_resume_reconciles_and_exports(tmp_path: Path):
    out = tmp_path / "output"
    state = CrawlState.load_or_init(out, ["https://example.com/"], resume=False, session_id="s1")
    item = state.pop_next()
    assert item is not None

    state.enqueue(QueueItem(url="https://example.com/page2", depth=1, source_url="https://example.com/"))
    state.append_page_record(
        {
            "url": "https://example.com/",
            "final_url": "https://example.com/",
            "status_code": 200,
            "title": "Home",
            "meta": {"description": "Desc", "author": "Author"},
            "language": "en",
            "canonical_url": "https://example.com/",
            "depth": 0,
            "source_url": "seed",
            "is_pagination": False,
            "pagination_page": 1,
            "word_count": 3,
            "headings": [{"level": "h1", "text": "Home"}],
            "links": [{"url": "https://example.com/page2", "text": "Page 2", "rel": [], "is_internal": True, "is_nofollow": False}],
            "internal_links": ["https://example.com/page2"],
            "external_links": [],
            "images": [{"src": "https://example.com/a.png", "alt": "A", "title": "", "width": "", "height": "", "loading": ""}],
            "tables": [{"index": 0, "caption": "", "headers": ["Col"], "rows": [["Val"]], "row_count": 1}],
            "text": "Hello world home",
            "content_hash": "abc123",
            "html_file": "html/0001.html",
            "screenshot_file": "screenshots/0001.png",
            "scraped_at": "2026-01-01T00:00:00+00:00",
        }
    )
    state.mark_visited("https://example.com/", "ok")
    state.add_issue("https://example.com/private", "skipped_robots", "disallowed by https://example.com/robots.txt")
    state.save()

    resumed = CrawlState.load_or_init(out, ["https://example.com/"], resume=True, session_id="s1")
    assert resumed.stats["pages_scraped"] == 1
    assert [q.url for q in resumed.queue] == ["https://example.com/page2"]

    summary = export_all(out, resumed, strategy="deep", stop_reason="max_pages_reached", elapsed_seconds=1.2)
    assert summary["total_exported_records"] == 1
    assert (out / "results.json").exists()
    assert (out / "results.csv").exists()
    assert (out / "links.csv").exists()
    assert (out / "images.csv").exists()
    assert (out / "tables.csv").exists()
    assert (out / "summary.md").exists()

    results_data = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert len(results_data["pages"]) == 1
    assert results_data["metadata"]["stop_reason"] == "max_pages_reached"
    assert len(results_data["issues"]) == 1
    assert "robots.txt" in results_data["issues"][0]["reason"]
    summary_md = (out / "summary.md").read_text(encoding="utf-8")
    assert "Skipped / Blocked / Errored URLs" in summary_md
    assert "https://example.com/private" in summary_md
    with (out / "results.csv").open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
        assert len(rows) == 1
        assert rows[0]["title"] == "Home"
