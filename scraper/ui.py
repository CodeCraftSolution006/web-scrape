"""Local Web UI HTTP server and background scrape job manager."""

from __future__ import annotations

import argparse
import io
import json
import logging
import mimetypes
import re
import shutil
import threading
import webbrowser
import zipfile
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import requests

from scraper.config import ScraperConfig, load_urls, normalize_url, parse_url_tokens
from scraper.exporter import load_page_records
from scraper.main import run_scraper

logger = logging.getLogger("scraper.ui")

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ALLOWED_DOWNLOAD_FILES = {
    "results.json": ("application/json; charset=utf-8", "results.json"),
    "results.csv": ("text/csv; charset=utf-8", "results.csv"),
    "links.csv": ("text/csv; charset=utf-8", "links.csv"),
    "images.csv": ("text/csv; charset=utf-8", "images.csv"),
    "tables.csv": ("text/csv; charset=utf-8", "tables.csv"),
    "summary.json": ("application/json; charset=utf-8", "summary.json"),
}


class _RingBufferLogHandler(logging.Handler):
    """Captures log lines into a bounded thread-safe deque."""

    def __init__(self, target: deque[str], lock: threading.Lock) -> None:
        super().__init__()
        self._target = target
        self._lock = lock
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        with self._lock:
            self._target.append(msg)


def _coerce_urls(raw_urls: Any) -> list[str]:
    """Parse raw string or list of URLs, prepending https:// when scheme is omitted."""
    if isinstance(raw_urls, str):
        tokens = parse_url_tokens([raw_urls])
    elif isinstance(raw_urls, list):
        tokens = parse_url_tokens([str(item) for item in raw_urls])
    else:
        raise ValueError("URLs must be a string or list of strings.")

    normalized: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        candidate = token if "://" in token else f"https://{token}"
        clean = normalize_url(candidate)
        if clean not in seen:
            seen.add(clean)
            normalized.append(clean)
    return normalized


class UIJobManager:
    """Coordinates background scraper runs and reads saved outputs safely."""

    def __init__(
        self,
        output_dir: Path = Path("output"),
        urls_file: Path = Path("urls.txt"),
        github_api_base: str = "https://api.github.com",
    ) -> None:
        self.output_dir = output_dir
        self.urls_file = urls_file
        self.github_api_base = github_api_base.rstrip("/")
        self._lock = threading.Lock()
        self._running = False
        self._phase = "idle"
        self._current_url = ""
        self._stop_reason: str | None = None
        self._error: str | None = None
        self._stats: dict[str, int] = {}
        self._issues: list[dict[str, str]] = []
        self._queue_size = 0
        self._elapsed_seconds = 0.0
        self._logs: deque[str] = deque(maxlen=250)
        self._summary: dict[str, Any] | None = None
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def get_defaults(self) -> dict[str, Any]:
        seed_urls: list[str] = []
        if self.urls_file.exists():
            try:
                seed_urls = load_urls(urls_file=self.urls_file)
            except Exception:
                seed_urls = []

        state_path = self.output_dir / "state.json"
        has_saved_state = False
        saved_pages = 0
        saved_queue = 0
        if state_path.exists():
            try:
                raw_state = json.loads(state_path.read_text(encoding="utf-8"))
                saved_pages = int((raw_state.get("stats") or {}).get("pages_scraped", 0))
                saved_queue = len(raw_state.get("queue", []))
                has_saved_state = saved_pages > 0 or saved_queue > 0
            except Exception:
                pass

        return {
            "urls": seed_urls,
            "defaults": {
                "strategy": "deep",
                "max_pages": 100,
                "max_depth": 3,
                "allow_subdomains": False,
                "discover_sitemap": True,
                "pagination_mode": "auto",
                "next_selector": "",
                "load_more_selector": "",
                "max_pagination_pages": 20,
                "delay_seconds": 1.0,
                "respect_robots": True,
                "save_html": True,
                "save_screenshots": True,
                "deduplicate_content": True,
                "resume": False,
            },
            "saved_state": {
                "available": has_saved_state,
                "pages_scraped": saved_pages,
                "pending_queue": saved_queue,
            },
            "github_repo": "CodeCraftSolution006/web-scrape",
        }

    def save_urls(self, raw_urls: Any) -> list[str]:
        urls = _coerce_urls(raw_urls)
        if not urls:
            raise ValueError("Please enter at least one valid URL.")
        header = [
            "# Add one URL per line (http:// or https://).",
            "# Lines starting with # and blank lines are ignored.",
        ]
        self.urls_file.write_text("\n".join(header + urls) + "\n", encoding="utf-8")
        return urls

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "phase": self._phase,
                "current_url": self._current_url,
                "stop_reason": self._stop_reason,
                "error": self._error,
                "stats": dict(self._stats),
                "issues": list(self._issues),
                "queue_size": self._queue_size,
                "elapsed_seconds": self._elapsed_seconds,
                "logs": list(self._logs),
                "summary": self._summary,
            }

    def start(self, payload: dict[str, Any]) -> dict[str, Any]:
        urls = _coerce_urls(payload.get("urls", ""))
        if not urls:
            raise ValueError("Please enter at least one valid website URL (e.g. https://example.com).")

        strategy = str(payload.get("strategy", "deep"))
        if strategy not in ("deep", "single"):
            raise ValueError("Strategy must be 'deep' or 'single'.")

        pagination_mode = str(payload.get("pagination_mode", "auto"))
        if pagination_mode not in ("auto", "selector", "off"):
            raise ValueError("Pagination mode must be 'auto', 'selector', or 'off'.")

        max_pages = int(payload.get("max_pages", 100))
        max_depth = int(payload.get("max_depth", 3))
        max_pagination_pages = int(payload.get("max_pagination_pages", 20))
        delay_seconds = float(payload.get("delay_seconds", 1.0))
        if max_pages < 1:
            raise ValueError("Max pages must be at least 1.")
        if max_depth < 0:
            raise ValueError("Max depth cannot be negative.")
        if max_pagination_pages < 1:
            raise ValueError("Max pagination pages must be at least 1.")
        if delay_seconds < 0:
            raise ValueError("Delay seconds cannot be negative.")

        config = ScraperConfig(
            urls=urls,
            output_dir=self.output_dir,
            strategy=strategy,  # type: ignore[arg-type]
            max_pages=max_pages,
            max_depth=max_depth,
            allow_subdomains=bool(payload.get("allow_subdomains", False)),
            discover_sitemap=bool(payload.get("discover_sitemap", True)),
            pagination_mode=pagination_mode,  # type: ignore[arg-type]
            next_selector=str(payload.get("next_selector") or "").strip() or None,
            load_more_selector=str(payload.get("load_more_selector") or "").strip() or None,
            max_pagination_pages=max_pagination_pages,
            delay_seconds=delay_seconds,
            respect_robots=bool(payload.get("respect_robots", True)),
            save_html=bool(payload.get("save_html", True)),
            save_screenshots=bool(payload.get("save_screenshots", True)),
            deduplicate_content=bool(payload.get("deduplicate_content", True)),
            resume=bool(payload.get("resume", False)),
            checkpoint_interval=1,
            scroll_steps=int(payload.get("scroll_steps", 2)),
            scroll_pause_ms=int(payload.get("scroll_pause_ms", 250)),
            wait_after_load_ms=int(payload.get("wait_after_load_ms", 300)),
            network_idle_timeout_ms=int(payload.get("network_idle_timeout_ms", 3000)),
        )

        with self._lock:
            if self._running:
                raise RuntimeError("A scrape job is already running.")
            self._running = True
            self._phase = "starting"
            self._current_url = ""
            self._stop_reason = None
            self._error = None
            self._stats = {}
            self._issues = []
            self._queue_size = len(urls)
            self._elapsed_seconds = 0.0
            self._summary = None
            self._logs.clear()
            stop_event = threading.Event()
            self._stop_event = stop_event

        def _on_progress(snapshot: dict[str, Any]) -> None:
            with self._lock:
                self._phase = str(snapshot.get("phase", "running"))
                self._current_url = str(snapshot.get("current_url", ""))
                self._queue_size = int(snapshot.get("queue_size", 0))
                self._stats = dict(snapshot.get("stats", {}))
                if "issues" in snapshot:
                    self._issues = list(snapshot.get("issues", []))
                self._elapsed_seconds = float(snapshot.get("elapsed_seconds", 0.0))

        def _worker() -> None:
            root_scraper_logger = logging.getLogger("scraper")
            prev_level = root_scraper_logger.level
            if prev_level == logging.NOTSET or prev_level > logging.INFO:
                root_scraper_logger.setLevel(logging.INFO)
            handler = _RingBufferLogHandler(self._logs, self._lock)
            root_scraper_logger.addHandler(handler)
            try:
                summary = run_scraper(config, stop_event=stop_event, on_progress=_on_progress)
                with self._lock:
                    self._summary = summary
                    self._stop_reason = str(summary.get("stop_reason", "completed"))
                    self._stats = dict(summary.get("stats", {}))
                    self._issues = list(summary.get("issues", []))
                    self._queue_size = int(summary.get("pending_queue_count", 0))
                    self._elapsed_seconds = float(summary.get("elapsed_seconds", 0.0))
                    self._phase = "finished"
            except Exception as exc:
                logger.exception("Scraper job failed: %s", exc)
                with self._lock:
                    self._error = str(exc)
                    self._phase = "failed"
            finally:
                root_scraper_logger.removeHandler(handler)
                with self._lock:
                    self._running = False

        thread = threading.Thread(target=_worker, name="scraper-ui-worker", daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        return {"started": True, "urls": urls}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._running or self._stop_event is None:
                return {"running": False, "message": "No scrape is currently running."}
            self._stop_event.set()
            self._phase = "stopping"
            return {"running": True, "stopping": True}

    def get_results(self) -> dict[str, Any]:
        results_path = self.output_dir / "results.json"
        summary_path = self.output_dir / "summary.json"
        pages_jsonl_path = self.output_dir / "pages.jsonl"

        summary: dict[str, Any] | None = None
        if summary_path.exists():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except Exception:
                summary = None

        with self._lock:
            is_running = self._running

        if not is_running and results_path.exists():
            try:
                data = json.loads(results_path.read_text(encoding="utf-8"))
                issues = data.get("issues")
                if issues is None and summary:
                    issues = summary.get("issues", [])
                return {
                    "metadata": data.get("metadata", {}),
                    "domain_overview": data.get("domain_overview", []),
                    "pages": data.get("pages", []),
                    "issues": issues or [],
                    "summary": summary,
                    "running": False,
                }
            except Exception:
                pass

        pages = load_page_records(pages_jsonl_path)
        with self._lock:
            live_issues = list(self._issues)
        return {
            "metadata": {"total_pages": len(pages)},
            "pages": pages,
            "issues": live_issues or (summary.get("issues", []) if summary else []),
            "summary": summary,
            "running": is_running,
        }

    def resolve_output_file(self, rel_path: str) -> Path | None:
        cleaned = unquote(rel_path).lstrip("/\\")
        if not cleaned:
            return None
        base = self.output_dir.resolve()
        candidate = (base / cleaned).resolve()
        if not candidate.is_relative_to(base):
            return None
        if not candidate.is_file():
            return None
        return candidate

    def build_zip_bytes(self, subdir: Path | None = None) -> bytes:
        buf = io.BytesIO()
        base = (subdir or self.output_dir).resolve()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if base.exists():
                for path in sorted(base.rglob("*")):
                    if not path.is_file():
                        continue
                    if path.name in (".gitkeep",) or path.name.endswith(".tmp"):
                        continue
                    rel = path.relative_to(base).as_posix()
                    if subdir is None and rel.startswith("cloud_runs/"):
                        continue
                    zf.write(path, arcname=rel)
        return buf.getvalue()

    def _cloud_run_dir(self, run_id: int) -> Path:
        if run_id <= 0:
            raise ValueError("Invalid GitHub Actions run ID.")
        return self.output_dir / "cloud_runs" / str(run_id)

    def _read_cloud_run_payload(self, run_id: int, artifact_name: str = "") -> dict[str, Any]:
        run_dir = self._cloud_run_dir(run_id)
        if not run_dir.exists():
            raise FileNotFoundError(f"Cloud run {run_id} has not been imported yet.")

        results_path = run_dir / "results.json"
        summary_path = run_dir / "summary.json"
        pages_jsonl_path = run_dir / "pages.jsonl"

        summary: dict[str, Any] | None = None
        if summary_path.exists():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except Exception:
                summary = None

        metadata: dict[str, Any] = {}
        domain_overview: list[dict[str, Any]] = []
        issues: list[dict[str, str]] = []
        pages: list[dict[str, Any]] = []

        if results_path.exists():
            data = json.loads(results_path.read_text(encoding="utf-8"))
            metadata = data.get("metadata", {})
            domain_overview = data.get("domain_overview", [])
            issues = data.get("issues", [])
            pages = data.get("pages", [])
        elif pages_jsonl_path.exists():
            pages = load_page_records(pages_jsonl_path)

        if not issues and summary:
            issues = summary.get("issues", [])
        if not domain_overview and summary:
            domain_overview = summary.get("domain_overview", [])

        return {
            "run_id": run_id,
            "artifact_name": artifact_name or f"scrape-results-{run_id}",
            "file_prefix": f"cloud_runs/{run_id}/",
            "metadata": metadata,
            "domain_overview": domain_overview,
            "issues": issues,
            "pages": pages,
            "summary": summary,
        }

    def list_cached_cloud_runs(self) -> list[int]:
        cloud_root = self.output_dir / "cloud_runs"
        if not cloud_root.exists():
            return []
        ids: list[int] = []
        for child in cloud_root.iterdir():
            if child.is_dir() and child.name.isdigit():
                ids.append(int(child.name))
        return sorted(ids, reverse=True)

    def get_cached_cloud_run(self, run_id: int) -> dict[str, Any]:
        return self._read_cloud_run_payload(run_id)

    def import_cloud_run(self, repo: str, run_id: int, token: str) -> dict[str, Any]:
        """Download and safely extract a GitHub Actions scrape artifact for in-UI viewing."""
        clean_repo = repo.strip()
        if not _REPO_RE.match(clean_repo):
            raise ValueError("Repository must be in 'owner/repo' format.")
        if run_id <= 0:
            raise ValueError("Run ID must be a positive integer.")
        clean_token = token.strip()
        if not clean_token:
            raise ValueError("GitHub Personal Access Token is required to download Actions artifacts.")

        headers = {
            "Authorization": f"Bearer {clean_token}",
            "Accept": "application/vnd.github+json",
        }
        artifacts_url = f"{self.github_api_base}/repos/{clean_repo}/actions/runs/{run_id}/artifacts"
        resp = requests.get(artifacts_url, headers=headers, timeout=20)
        if resp.status_code == 401:
            raise ValueError("GitHub rejected the token (401 Unauthorized). Check that your token is valid.")
        if resp.status_code == 403:
            raise ValueError("GitHub denied artifact access (403 Forbidden). Ensure token has 'actions:read' or 'repo' scope.")
        if not resp.ok:
            raise RuntimeError(f"Failed to list artifacts for run {run_id} (HTTP {resp.status_code}).")

        artifacts = resp.json().get("artifacts", [])
        usable = [a for a in artifacts if not a.get("expired")]
        if not usable:
            raise FileNotFoundError(
                f"No downloadable artifacts found for run #{run_id}. Wait for the upload step to finish or check if the artifact expired."
            )

        chosen = next((a for a in usable if str(a.get("name", "")).startswith("scrape-results")), usable[0])
        artifact_id = chosen["id"]
        artifact_name = str(chosen.get("name") or f"scrape-results-{run_id}")

        zip_url = f"{self.github_api_base}/repos/{clean_repo}/actions/artifacts/{artifact_id}/zip"
        zip_resp = requests.get(zip_url, headers=headers, timeout=120, allow_redirects=True)
        if not zip_resp.ok:
            raise RuntimeError(f"Failed to download artifact '{artifact_name}' (HTTP {zip_resp.status_code}).")

        run_dir = self._cloud_run_dir(run_id)
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        run_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = run_dir.resolve()

        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                rel_name = member.filename.replace("\\", "/").lstrip("/")
                if not rel_name:
                    continue
                target = (resolved_root / rel_name).resolve()
                if not target.is_relative_to(resolved_root):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

        return self._read_cloud_run_payload(run_id, artifact_name=artifact_name)


def _make_handler(manager: UIJobManager) -> type[BaseHTTPRequestHandler]:
    class _UIRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass

        def _send_bytes(self, status: int, content_type: str, data: bytes, download_name: str | None = None) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                if download_name:
                    self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def do_GET(self) -> None:
            path = urlsplit(self.path).path

            if path in ("/", "/index.html"):
                index_file = _STATIC_DIR / "index.html"
                if not index_file.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "UI index.html not found"})
                    return
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", index_file.read_bytes())
                return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "api_version": 2, "cloud_import": True})
                return

            if path == "/api/defaults":
                self._send_json(HTTPStatus.OK, manager.get_defaults())
                return

            if path == "/api/status":
                self._send_json(HTTPStatus.OK, manager.get_status())
                return

            if path == "/api/results":
                self._send_json(HTTPStatus.OK, manager.get_results())
                return

            if path.startswith("/api/files/"):
                rel = path[len("/api/files/") :]
                target = manager.resolve_output_file(rel)
                if target is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
                    return
                ctype, _ = mimetypes.guess_type(str(target))
                if target.suffix.lower() == ".html":
                    ctype = "text/html; charset=utf-8"
                self._send_bytes(HTTPStatus.OK, ctype or "application/octet-stream", target.read_bytes())
                return

            if path.startswith("/api/download/"):
                kind = path[len("/api/download/") :]
                if kind == "all.zip":
                    zip_bytes = manager.build_zip_bytes()
                    self._send_bytes(HTTPStatus.OK, "application/zip", zip_bytes, download_name="scrape-results.zip")
                    return
                if kind in _ALLOWED_DOWNLOAD_FILES:
                    target = manager.resolve_output_file(kind)
                    if target is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"{kind} is not generated yet."})
                        return
                    ctype, fname = _ALLOWED_DOWNLOAD_FILES[kind]
                    self._send_bytes(HTTPStatus.OK, ctype, target.read_bytes(), download_name=fname)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown download type"})
                return

            if path == "/api/cloud/cached":
                self._send_json(HTTPStatus.OK, {"run_ids": manager.list_cached_cloud_runs()})
                return

            if path.startswith("/api/cloud/cached/"):
                raw_id = path[len("/api/cloud/cached/") :].strip("/")
                if not raw_id.isdigit():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid run ID"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, manager.get_cached_cloud_run(int(raw_id)))
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return

            if path.startswith("/api/cloud/download/"):
                parts = path[len("/api/cloud/download/") :].split("/", 1)
                if len(parts) != 2 or not parts[0].isdigit():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid cloud download path"})
                    return
                run_id = int(parts[0])
                kind = parts[1]
                run_dir = manager.output_dir / "cloud_runs" / str(run_id)
                if not run_dir.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Cloud run {run_id} is not loaded yet."})
                    return
                if kind == "all.zip":
                    zip_bytes = manager.build_zip_bytes(subdir=run_dir)
                    self._send_bytes(
                        HTTPStatus.OK,
                        "application/zip",
                        zip_bytes,
                        download_name=f"scrape-results-{run_id}.zip",
                    )
                    return
                if kind in _ALLOWED_DOWNLOAD_FILES:
                    target = manager.resolve_output_file(f"cloud_runs/{run_id}/{kind}")
                    if target is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"{kind} not found in run {run_id}."})
                        return
                    ctype, fname = _ALLOWED_DOWNLOAD_FILES[kind]
                    self._send_bytes(HTTPStatus.OK, ctype, target.read_bytes(), download_name=f"run-{run_id}-{fname}")
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown download type"})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path

            if path == "/api/start":
                try:
                    payload = self._read_json_body()
                    result = manager.start(payload)
                    self._send_json(HTTPStatus.ACCEPTED, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if path == "/api/stop":
                self._send_json(HTTPStatus.OK, manager.stop())
                return

            if path == "/api/save-urls":
                try:
                    payload = self._read_json_body()
                    saved = manager.save_urls(payload.get("urls", ""))
                    self._send_json(HTTPStatus.OK, {"saved": True, "urls": saved})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if path == "/api/cloud/import-run":
                try:
                    payload = self._read_json_body()
                    result = manager.import_cloud_run(
                        repo=str(payload.get("repo", "")),
                        run_id=int(payload.get("run_id", 0)),
                        token=str(payload.get("token", "")),
                    )
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return _UIRequestHandler


def create_ui_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    output_dir: Path = Path("output"),
    urls_file: Path = Path("urls.txt"),
    github_api_base: str = "https://api.github.com",
) -> tuple[ThreadingHTTPServer, UIJobManager]:
    """Create the Web UI ThreadingHTTPServer and job manager."""
    manager = UIJobManager(output_dir=output_dir, urls_file=urls_file, github_api_base=github_api_base)
    handler_cls = _make_handler(manager)
    server = ThreadingHTTPServer((host, port), handler_cls)
    return server, manager


def serve_ui(
    host: str = "127.0.0.1",
    port: int = 8080,
    output_dir: Path = Path("output"),
    urls_file: Path = Path("urls.txt"),
    open_browser: bool = True,
) -> None:
    """Start the local Web UI and block until interrupted."""
    try:
        server, _ = create_ui_server(host=host, port=port, output_dir=output_dir, urls_file=urls_file)
    except OSError as exc:
        print(
            f"Could not bind http://{host}:{port} ({exc}).\n"
            f"Another Web Scraper Studio server is likely already running on port {port}.\n"
            f"Close the older terminal window first, or run: python app.py --port {port + 1}"
        )
        raise SystemExit(1)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"Web Scraper UI running at {url} (Press Ctrl+C to quit)")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Web Scraper UI...")
    finally:
        server.shutdown()
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch the user-friendly Web Scraper Studio UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080).")
    parser.add_argument("--output-dir", type=Path, default=Path("output"), help="Output directory.")
    parser.add_argument("--urls-file", type=Path, default=Path("urls.txt"), help="Default URLs file.")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the web browser.")
    args = parser.parse_args(argv)

    serve_ui(
        host=args.host,
        port=args.port,
        output_dir=args.output_dir,
        urls_file=args.urls_file,
        open_browser=not args.no_browser,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
