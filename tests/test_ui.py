"""Automated API and Playwright browser tests for the Web Scraper Studio UI."""

from __future__ import annotations

import io
import json
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

from scraper.ui import create_ui_server

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _SampleSiteHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/robots.txt":
            self._send(200, "text/plain", b"User-agent: *\nAllow: /\n")
            return
        if self.path == "/pixel.png":
            self._send(200, "image/png", _TINY_PNG)
            return
        if self.path == "/":
            html = """<!doctype html>
            <html>
              <head><title>UI Test Home</title></head>
              <body>
                <h1>Hydrated UI Target</h1>
                <p>Welcome to the test target page.</p>
                <a href="/sub">Sub Page</a>
                <img src="/pixel.png" alt="Pixel" />
                <table>
                  <thead><tr><th>Metric</th><th>Value</th></tr></thead>
                  <tbody><tr><td>Score</td><td>99</td></tr></tbody>
                </table>
              </body>
            </html>"""
            self._send(200, "text/html", html.encode("utf-8"))
            return
        if self.path == "/sub":
            html = """<!doctype html>
            <html><head><title>UI Sub Page</title></head>
            <body><h1>Sub Heading</h1><p>Second page details.</p></body></html>"""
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


def _start_target_site() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SampleSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_ui_api_endpoints_and_downloads(tmp_path: Path):
    target_server, target_port = _start_target_site()
    out_dir = tmp_path / "output"
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text(f"http://127.0.0.1:{target_port}/\n", encoding="utf-8")

    ui_server, _manager = create_ui_server(host="127.0.0.1", port=0, output_dir=out_dir, urls_file=urls_file)
    ui_port = ui_server.server_address[1]
    ui_thread = threading.Thread(target=ui_server.serve_forever, daemon=True)
    ui_thread.start()
    base_ui = f"http://127.0.0.1:{ui_port}"

    try:
        assert requests.get(f"{base_ui}/api/health", timeout=5).json() == {"ok": True}
        defaults = requests.get(f"{base_ui}/api/defaults", timeout=5).json()
        assert defaults["urls"] == [f"http://127.0.0.1:{target_port}/"]

        save_res = requests.post(
            f"{base_ui}/api/save-urls",
            json={"urls": f"127.0.0.1:{target_port}"},
            timeout=5,
        )
        assert save_res.status_code == 200
        assert save_res.json()["saved"] is True

        start_res = requests.post(
            f"{base_ui}/api/start",
            json={
                "urls": f"http://127.0.0.1:{target_port}/",
                "strategy": "deep",
                "max_pages": 5,
                "max_depth": 1,
                "delay_seconds": 0,
                "resume": False,
            },
            timeout=5,
        )
        assert start_res.status_code == 202

        deadline = time.monotonic() + 25
        status_payload = {}
        while time.monotonic() < deadline:
            status_payload = requests.get(f"{base_ui}/api/status", timeout=5).json()
            if not status_payload.get("running") and status_payload.get("phase") == "finished":
                break
            time.sleep(0.25)

        assert status_payload.get("phase") == "finished"
        assert status_payload.get("stats", {}).get("pages_scraped") == 2

        results = requests.get(f"{base_ui}/api/results", timeout=5).json()
        assert len(results["pages"]) == 2

        # Path traversal must be rejected
        assert requests.get(f"{base_ui}/api/files/../../etc/passwd", timeout=5).status_code == 404

        # Downloads
        assert requests.get(f"{base_ui}/api/download/results.csv", timeout=5).status_code == 200
        json_dl = requests.get(f"{base_ui}/api/download/results.json", timeout=5)
        assert json_dl.status_code == 200
        assert len(json.loads(json_dl.text)["pages"]) == 2

        zip_dl = requests.get(f"{base_ui}/api/download/all.zip", timeout=5)
        assert zip_dl.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_dl.content)) as zf:
            names = set(zf.namelist())
            assert "results.json" in names
            assert "results.csv" in names
            assert "summary.json" in names
    finally:
        ui_server.shutdown()
        ui_server.server_close()
        target_server.shutdown()
        target_server.server_close()


def test_ui_browser_interaction_end_to_end(tmp_path: Path):
    target_server, target_port = _start_target_site()
    out_dir = tmp_path / "output"
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text("", encoding="utf-8")

    ui_server, _manager = create_ui_server(host="127.0.0.1", port=0, output_dir=out_dir, urls_file=urls_file)
    ui_port = ui_server.server_address[1]
    ui_thread = threading.Thread(target=ui_server.serve_forever, daemon=True)
    ui_thread.start()
    base_ui = f"http://127.0.0.1:{ui_port}"

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

            page.goto(base_ui, wait_until="domcontentloaded")
            page.fill("#urlsInput", f"http://127.0.0.1:{target_port}/")
            page.fill("#delaySeconds", "0")
            page.click("#startBtn")

            page.wait_for_function(
                "() => document.getElementById('statusText').textContent === 'Completed'",
                timeout=30000,
            )
            page.wait_for_selector("#resultsExplorer:not(.hidden)", timeout=10000)

            assert "Hydrated UI Target" in page.inner_text("#detailContent")

            # Switch to Tables subtab and verify table renders
            page.click('[data-detail-tab="tables"]')
            assert "Score" in page.inner_text("#detailContent")

            # Switch to Screenshot subtab and verify PNG loads
            page.click('[data-detail-tab="screenshot"]')
            page.wait_for_selector("#detailContent img", timeout=5000)
            nat_width = page.evaluate("() => document.querySelector('#detailContent img').naturalWidth")
            assert nat_width > 0

            # Switch to HTML snapshot subtab and verify sandboxed iframe
            page.click('[data-detail-tab="html"]')
            assert page.locator("iframe.html-preview[sandbox='']").count() == 1

            # Verify domain-wide view tabs render all domain tables, links, images, and summary
            page.click('[data-results-view="all-tables"]')
            assert "Score" in page.inner_text("#domainViewContainer")
            page.click('[data-results-view="all-links"]')
            assert f"http://127.0.0.1:{target_port}/sub" in page.inner_text("#domainViewContainer")
            page.click('[data-results-view="all-images"]')
            assert "Pixel" in page.inner_text("#domainViewContainer")
            page.click('[data-results-view="domain-summary"]')
            assert "127.0.0.1" in page.inner_text("#domainViewContainer")

            assert errors == [], f"Unexpected browser console/page errors: {errors}"
            browser.close()
    finally:
        ui_server.shutdown()
        ui_server.server_close()
        target_server.shutdown()
        target_server.server_close()


def test_docs_cloud_ui_loads_without_js_errors():
    docs_path = Path(__file__).resolve().parent.parent / "docs" / "index.html"
    assert docs_path.exists()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(docs_path.as_uri(), wait_until="domcontentloaded")
        assert "GitHub Cloud Web Scraper" in page.inner_text("h1")
        assert errors == []
        browser.close()


def test_ui_displays_clear_warning_when_robots_disallows_site(tmp_path: Path):
    class _DisallowAllHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"User-agent: *\nDisallow: /\n")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>Disallowed</body></html>")

        def log_message(self, format, *args):
            return

    target_server = ThreadingHTTPServer(("127.0.0.1", 0), _DisallowAllHandler)
    target_port = target_server.server_address[1]
    threading.Thread(target=target_server.serve_forever, daemon=True).start()

    out_dir = tmp_path / "output"
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text("", encoding="utf-8")
    ui_server, _ = create_ui_server(host="127.0.0.1", port=0, output_dir=out_dir, urls_file=urls_file)
    ui_port = ui_server.server_address[1]
    threading.Thread(target=ui_server.serve_forever, daemon=True).start()

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(f"http://127.0.0.1:{ui_port}", wait_until="domcontentloaded")
            page.fill("#urlsInput", f"http://127.0.0.1:{target_port}/profile/")
            page.fill("#delaySeconds", "0")
            page.click("#startBtn")

            page.wait_for_function(
                "() => document.getElementById('statusText').textContent === 'Completed (0 pages)'",
                timeout=20000,
            )
            page.wait_for_selector("#issuesPanel:not(.hidden)", timeout=5000)
            issues_text = page.inner_text("#issuesPanel")
            assert "robots.txt" in issues_text
            assert f"http://127.0.0.1:{target_port}/profile/" in issues_text
            assert "0 pages were extracted" in page.inner_text("#resultsEmpty")
            browser.close()
    finally:
        ui_server.shutdown()
        ui_server.server_close()
        target_server.shutdown()
        target_server.server_close()
