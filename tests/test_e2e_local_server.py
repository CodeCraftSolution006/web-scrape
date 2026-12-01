"""End-to-end Playwright Chromium tests against a local multi-page test server."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scraper.config import ScraperConfig
from scraper.main import run_scraper

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _TestSiteHandler(BaseHTTPRequestHandler):
    requested_paths: list[str] = []

    def do_GET(self):
        self.__class__.requested_paths.append(self.path)

        if self.path == "/robots.txt":
            self._send(200, "text/plain", b"User-agent: *\nDisallow: /secret/\n")
            return

        if self.path == "/pixel.png":
            self._send(200, "image/png", _TINY_PNG)
            return

        if self.path == "/secret/hidden":
            self._send(200, "text/html", b"<html><body>Secret that must never be fetched</body></html>")
            return

        if self.path == "/":
            html = """<!doctype html>
            <html lang="en">
              <head><title>Home Hub</title></head>
              <body>
                <h1>Welcome Home</h1>
                <div id="dynamic">Loading...</div>
                <script>
                  setTimeout(() => {
                    document.getElementById("dynamic").textContent = "Hydrated JS Content";
                  }, 50);
                </script>
                <nav>
                  <a href="/about">About</a>
                  <a href="/duplicate-about">Duplicate About</a>
                  <a href="/items?page=1">Items</a>
                  <a href="/secret/hidden">Secret</a>
                  <a href="/captcha-gate">Captcha Gate</a>
                  <a href="https://external.invalid/out">External</a>
                </nav>
                <img src="/pixel.png" alt="Tiny Pixel" />
                <table>
                  <thead><tr><th>Item</th><th>Qty</th></tr></thead>
                  <tbody><tr><td>Widget</td><td>5</td></tr></tbody>
                </table>
              </body>
            </html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        if self.path in ("/about", "/duplicate-about"):
            html = """<!doctype html>
            <html><head><title>About Us</title></head>
            <body><h1>About Our Company</h1><p>Independent verification page.</p></body></html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        if self.path == "/items?page=1":
            html = """<!doctype html>
            <html><head><title>Items Page 1</title></head>
            <body>
              <h1>Items - Page 1</h1>
              <p>Alpha Item</p>
              <a rel="next" href="/items?page=2">Next</a>
            </body></html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        if self.path == "/items?page=2":
            html = """<!doctype html>
            <html><head><title>Items Page 2</title></head>
            <body>
              <h1>Items - Page 2</h1>
              <p>Beta Item</p>
            </body></html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        if self.path == "/captcha-gate":
            html = """<!doctype html>
            <html><head><title>Just a moment...</title></head>
            <body>
              <div class="cf-turnstile">Verify you are human</div>
            </body></html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        if self.path == "/load-more":
            html = """<!doctype html>
            <html><head><title>Load More List</title></head>
            <body>
              <h1>Dynamic Feed</h1>
              <ul id="feed"><li>Post 1</li></ul>
              <button id="more-btn" onclick="loadMore()">Load More</button>
              <script>
                let count = 1;
                function loadMore() {
                  count += 1;
                  const li = document.createElement("li");
                  li.textContent = "Post " + count;
                  document.getElementById("feed").appendChild(li);
                  if (count >= 3) {
                    document.getElementById("more-btn").remove();
                  }
                }
              </script>
            </body></html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        if self.path == "/js-paged":
            html = """<!doctype html>
            <html><head><title>JS Paged Table</title></head>
            <body>
              <h1>JS Table</h1>
              <div id="page-body">Row Set 1</div>
              <button id="js-next" onclick="nextPage()">Next Page</button>
              <script>
                let pg = 1;
                function nextPage() {
                  pg += 1;
                  document.getElementById("page-body").textContent = "Row Set " + pg;
                  if (pg >= 3) {
                    document.getElementById("js-next").disabled = true;
                  }
                }
              </script>
            </body></html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return

        self._send(404, "text/plain", b"Not Found")

    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def _start_server() -> tuple[ThreadingHTTPServer, int]:
    _TestSiteHandler.requested_paths = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TestSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_e2e_deep_crawl_resume_robots_captcha_and_exports(tmp_path: Path):
    server, port = _start_server()
    base = f"http://127.0.0.1:{port}"
    out = tmp_path / "out"
    try:
        # Phase 1: Stop early at max_pages=2 so we test state saving & resuming.
        cfg_part1 = ScraperConfig(
            urls=[f"{base}/"],
            output_dir=out,
            strategy="deep",
            max_pages=2,
            max_depth=2,
            delay_seconds=0.0,
            scroll_steps=1,
            scroll_pause_ms=50,
            wait_after_load_ms=150,
            network_idle_timeout_ms=1500,
            checkpoint_interval=1,
            resume=False,
        )
        summary1 = run_scraper(cfg_part1)
        assert summary1["stop_reason"] == "max_pages_reached"
        assert summary1["stats"]["pages_scraped"] == 2
        assert summary1["pending_queue_count"] > 0

        # Phase 2: Resume to completion.
        cfg_part2 = ScraperConfig(
            urls=[f"{base}/"],
            output_dir=out,
            strategy="deep",
            max_pages=20,
            max_depth=2,
            delay_seconds=0.0,
            scroll_steps=1,
            scroll_pause_ms=50,
            wait_after_load_ms=150,
            network_idle_timeout_ms=1500,
            checkpoint_interval=1,
            resume=True,
        )
        summary2 = run_scraper(cfg_part2)

        assert summary2["completed"] is True
        assert summary2["stop_reason"] == "queue_exhausted"
        assert summary2["stats"]["pages_scraped"] == 4  # /, /about, /items?page=1, /items?page=2
        assert summary2["stats"]["pages_skipped_robots"] >= 1
        assert summary2["stats"]["pages_blocked"] >= 1
        assert summary2["stats"]["pages_skipped_duplicate"] >= 1
        assert "/secret/hidden" not in _TestSiteHandler.requested_paths

        results = json.loads((out / "results.json").read_text(encoding="utf-8"))
        pages = results["pages"]
        assert len(pages) == 4
        by_url = {p["url"]: p for p in pages}
        assert "Hydrated JS Content" in by_url[f"{base}/"]["text"]
        assert len(by_url[f"{base}/"]["tables"]) == 1
        assert (out / by_url[f"{base}/"]["html_file"]).exists()
        assert (out / by_url[f"{base}/"]["screenshot_file"]).exists()
        assert f"{base}/items?page=2" in by_url
    finally:
        server.shutdown()
        server.server_close()


def test_e2e_load_more_and_js_next_pagination(tmp_path: Path):
    server, port = _start_server()
    base = f"http://127.0.0.1:{port}"
    try:
        # Test in-page Load More clicking
        out_more = tmp_path / "out_more"
        cfg_more = ScraperConfig(
            urls=[f"{base}/load-more"],
            output_dir=out_more,
            strategy="single",
            max_pages=5,
            load_more_selector="#more-btn",
            max_pagination_pages=5,
            delay_seconds=0.0,
            scroll_steps=0,
            wait_after_load_ms=100,
            network_idle_timeout_ms=1000,
            save_screenshots=False,
            resume=False,
        )
        run_scraper(cfg_more)
        res_more = json.loads((out_more / "results.json").read_text(encoding="utf-8"))
        assert len(res_more["pages"]) == 1
        text_more = res_more["pages"][0]["text"]
        assert "Post 1" in text_more and "Post 2" in text_more and "Post 3" in text_more

        # Test JS button Next pagination
        out_js = tmp_path / "out_js"
        cfg_js = ScraperConfig(
            urls=[f"{base}/js-paged"],
            output_dir=out_js,
            strategy="single",
            max_pages=5,
            pagination_mode="selector",
            next_selector="#js-next",
            max_pagination_pages=5,
            delay_seconds=0.0,
            scroll_steps=0,
            wait_after_load_ms=100,
            network_idle_timeout_ms=1000,
            save_screenshots=False,
            resume=False,
        )
        run_scraper(cfg_js)
        res_js = json.loads((out_js / "results.json").read_text(encoding="utf-8"))
        assert len(res_js["pages"]) == 3
        texts = [p["text"] for p in res_js["pages"]]
        assert any("Row Set 1" in t for t in texts)
        assert any("Row Set 2" in t for t in texts)
        assert any("Row Set 3" in t for t in texts)
    finally:
        server.shutdown()
        server.server_close()
