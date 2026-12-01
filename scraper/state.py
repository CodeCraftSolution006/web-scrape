"""Persistent crawl frontier, deduplication sets, and checkpoint resume state."""

from __future__ import annotations

import json
import os
import shutil
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class QueueItem:
    """A pending URL in the crawl frontier."""

    url: str
    depth: int = 0
    source_url: str = ""
    is_pagination: bool = False
    pagination_depth: int = 1


def _default_stats() -> dict[str, int]:
    return {
        "pages_scraped": 0,
        "pages_blocked": 0,
        "pages_errored": 0,
        "pages_skipped_robots": 0,
        "pages_skipped_duplicate": 0,
        "pages_non_html": 0,
        "total_links": 0,
        "total_images": 0,
        "total_tables": 0,
    }


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, path)


class CrawlState:
    """Tracks frontier queue, visited URLs, content hashes, and exported records."""

    def __init__(
        self,
        output_dir: Path,
        session_id: str = "default",
    ) -> None:
        self.output_dir = output_dir
        self.session_id = session_id
        self.state_path = output_dir / "state.json"
        self.pages_jsonl_path = output_dir / "pages.jsonl"

        self.started_at: str = datetime.now(timezone.utc).isoformat()
        self.updated_at: str = self.started_at
        self.seed_urls: list[str] = []
        self.queue: deque[QueueItem] = deque()
        self.queued_urls: set[str] = set()
        self.visited_urls: dict[str, str] = {}
        self.content_hashes: set[str] = set()
        self.issues: list[dict[str, str]] = []
        self.stats: dict[str, int] = _default_stats()
        self.record_counter: int = 0

    @classmethod
    def load_or_init(
        cls,
        output_dir: Path,
        seed_urls: list[str],
        resume: bool = True,
        session_id: str = "default",
    ) -> "CrawlState":
        """Load saved crawl state when resuming, or start a clean run."""
        output_dir.mkdir(parents=True, exist_ok=True)
        state = cls(output_dir=output_dir, session_id=session_id)

        if not resume:
            state._reset_output_artifacts()
            state.seed_urls = list(seed_urls)
            for url in seed_urls:
                state.enqueue(QueueItem(url=url, depth=0, source_url="seed"))
            return state

        if state.state_path.exists():
            raw = json.loads(state.state_path.read_text(encoding="utf-8"))
            state.started_at = raw.get("started_at", state.started_at)
            state.updated_at = raw.get("updated_at", state.updated_at)
            state.session_id = raw.get("session_id", session_id)
            state.seed_urls = list(raw.get("seed_urls", []))
            state.visited_urls = dict(raw.get("visited_urls", {}))
            state.content_hashes = set(raw.get("content_hashes", []))
            state.issues = list(raw.get("issues", []))
            loaded_stats = _default_stats()
            loaded_stats.update(raw.get("stats", {}))
            state.stats = loaded_stats
            state.record_counter = int(raw.get("record_counter", state.stats.get("pages_scraped", 0)))

            for item_dict in raw.get("queue", []):
                item = QueueItem(**item_dict)
                if item.url not in state.visited_urls and item.url not in state.queued_urls:
                    state.queue.append(item)
                    state.queued_urls.add(item.url)

        state._reconcile_pages_jsonl()

        for url in seed_urls:
            if url not in state.seed_urls:
                state.seed_urls.append(url)
            if url not in state.visited_urls and url not in state.queued_urls:
                state.enqueue(QueueItem(url=url, depth=0, source_url="seed"))

        return state

    def _reset_output_artifacts(self) -> None:
        for filename in (
            "state.json",
            "pages.jsonl",
            "results.json",
            "results.csv",
            "links.csv",
            "images.csv",
            "tables.csv",
            "summary.json",
            "summary.md",
        ):
            target = self.output_dir / filename
            if target.exists():
                target.unlink()
        for folder in ("html", "screenshots"):
            target_dir = self.output_dir / folder
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)

    def _reconcile_pages_jsonl(self) -> None:
        """Ensure records written to pages.jsonl before an unexpected stop aren't re-queued."""
        if not self.pages_jsonl_path.exists():
            return
        reconciled_count = 0
        recorded_urls: set[str] = set()
        with self.pages_jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                reconciled_count += 1
                url = rec.get("url")
                final_url = rec.get("final_url")
                chash = rec.get("content_hash")
                if url:
                    self.visited_urls.setdefault(url, "ok")
                    recorded_urls.add(url)
                if final_url:
                    self.visited_urls.setdefault(final_url, "ok")
                    recorded_urls.add(final_url)
                if chash:
                    self.content_hashes.add(chash)

        if recorded_urls and self.queue:
            filtered = deque(item for item in self.queue if item.url not in recorded_urls)
            self.queue = filtered
            self.queued_urls = {item.url for item in self.queue}

        if reconciled_count > self.record_counter:
            self.record_counter = reconciled_count
        if reconciled_count > self.stats.get("pages_scraped", 0):
            self.stats["pages_scraped"] = reconciled_count

    def enqueue(self, item: QueueItem, prioritize: bool = False) -> bool:
        """Add item to queue if not already visited or queued."""
        if item.url in self.visited_urls or item.url in self.queued_urls:
            return False
        if prioritize:
            self.queue.appendleft(item)
        else:
            self.queue.append(item)
        self.queued_urls.add(item.url)
        return True

    def pop_next(self) -> QueueItem | None:
        """Pop the next pending QueueItem, or None if queue is empty."""
        if not self.queue:
            return None
        item = self.queue.popleft()
        self.queued_urls.discard(item.url)
        return item

    def mark_visited(self, url: str, status: str) -> None:
        self.visited_urls[url] = status

    def add_issue(self, url: str, status: str, reason: str) -> None:
        self.issues.append({"url": url, "status": status, "reason": reason})

    def append_page_record(self, record: dict[str, Any]) -> None:
        """Append one extracted page record to pages.jsonl and update metrics."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        with self.pages_jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

        chash = record.get("content_hash")
        if chash:
            self.content_hashes.add(chash)

        self.stats["pages_scraped"] += 1
        self.stats["total_links"] += len(record.get("links", []))
        self.stats["total_images"] += len(record.get("images", []))
        self.stats["total_tables"] += len(record.get("tables", []))

    def next_record_index(self) -> int:
        self.record_counter += 1
        return self.record_counter

    def save(self) -> None:
        """Persist state atomically to state.json."""
        self.updated_at = datetime.now(timezone.utc).isoformat()
        payload = {
            "session_id": self.session_id,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "seed_urls": self.seed_urls,
            "queue": [asdict(item) for item in self.queue],
            "visited_urls": self.visited_urls,
            "content_hashes": sorted(self.content_hashes),
            "issues": self.issues,
            "stats": self.stats,
            "record_counter": self.record_counter,
        }
        _atomic_write_json(self.state_path, payload)
