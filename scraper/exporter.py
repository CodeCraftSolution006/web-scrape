"""Export scraped records to JSON, CSV, HTML, screenshots, and run summaries."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scraper.state import CrawlState


def _slugify_url(url: str) -> str:
    parsed = urlsplit(url)
    raw = f"{parsed.netloc}{parsed.path}".strip("/") or "page"
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", raw).strip("_").lower()
    return (slug[:60] or "page")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def save_page_assets(
    output_dir: Path,
    index: int,
    url: str,
    pagination_page: int,
    html: str,
    screenshot_bytes: bytes | None,
    save_html: bool = True,
    save_screenshots: bool = True,
) -> tuple[str, str]:
    """Save raw rendered HTML and full-page screenshot, returning relative POSIX paths."""
    short_hash = hashlib.sha1(f"{url}#p{pagination_page}".encode("utf-8")).hexdigest()[:8]
    stem = f"{index:04d}_{_slugify_url(url)}_p{pagination_page}_{short_hash}"

    html_rel = ""
    if save_html and html:
        html_dir = output_dir / "html"
        html_dir.mkdir(parents=True, exist_ok=True)
        html_path = html_dir / f"{stem}.html"
        html_path.write_text(html, encoding="utf-8")
        html_rel = f"html/{stem}.html"

    screenshot_rel = ""
    if save_screenshots and screenshot_bytes:
        shot_dir = output_dir / "screenshots"
        shot_dir.mkdir(parents=True, exist_ok=True)
        shot_path = shot_dir / f"{stem}.png"
        shot_path.write_bytes(screenshot_bytes)
        screenshot_rel = f"screenshots/{stem}.png"

    return html_rel, screenshot_rel


def load_page_records(pages_jsonl_path: Path) -> list[dict[str, Any]]:
    """Load deduplicated page records from pages.jsonl."""
    if not pages_jsonl_path.exists():
        return []
    records: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()
    with pages_jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = (str(rec.get("url", "")), int(rec.get("pagination_page", 1)))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            records.append(rec)
    return records


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    os.replace(tmp_path, path)


def _export_results_csv(output_dir: Path, records: list[dict[str, Any]]) -> None:
    fieldnames = [
        "url",
        "final_url",
        "status_code",
        "title",
        "description",
        "author",
        "language",
        "canonical_url",
        "depth",
        "source_url",
        "is_pagination",
        "pagination_page",
        "word_count",
        "headings_count",
        "links_count",
        "internal_links_count",
        "external_links_count",
        "images_count",
        "tables_count",
        "text_preview",
        "text",
        "html_file",
        "screenshot_file",
        "scraped_at",
        "content_hash",
    ]
    rows: list[dict[str, Any]] = []
    for rec in records:
        meta = rec.get("meta") or {}
        text = rec.get("text", "") or ""
        rows.append(
            {
                "url": rec.get("url", ""),
                "final_url": rec.get("final_url", ""),
                "status_code": rec.get("status_code", ""),
                "title": rec.get("title", ""),
                "description": meta.get("description", ""),
                "author": meta.get("author", ""),
                "language": rec.get("language", ""),
                "canonical_url": rec.get("canonical_url", ""),
                "depth": rec.get("depth", 0),
                "source_url": rec.get("source_url", ""),
                "is_pagination": rec.get("is_pagination", False),
                "pagination_page": rec.get("pagination_page", 1),
                "word_count": rec.get("word_count", 0),
                "headings_count": len(rec.get("headings", [])),
                "links_count": len(rec.get("links", [])),
                "internal_links_count": len(rec.get("internal_links", [])),
                "external_links_count": len(rec.get("external_links", [])),
                "images_count": len(rec.get("images", [])),
                "tables_count": len(rec.get("tables", [])),
                "text_preview": text[:500].replace("\n", " "),
                "text": text,
                "html_file": rec.get("html_file", ""),
                "screenshot_file": rec.get("screenshot_file", ""),
                "scraped_at": rec.get("scraped_at", ""),
                "content_hash": rec.get("content_hash", ""),
            }
        )
    _write_csv(output_dir / "results.csv", fieldnames, rows)


def _export_links_csv(output_dir: Path, records: list[dict[str, Any]]) -> None:
    fieldnames = ["source_page_url", "link_url", "anchor_text", "rel", "is_internal", "is_nofollow"]
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for rec in records:
        src = rec.get("final_url") or rec.get("url", "")
        for link in rec.get("links", []):
            lurl = link.get("url", "")
            key = (src, lurl)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "source_page_url": src,
                    "link_url": lurl,
                    "anchor_text": link.get("text", ""),
                    "rel": " ".join(link.get("rel", [])),
                    "is_internal": link.get("is_internal", False),
                    "is_nofollow": link.get("is_nofollow", False),
                }
            )
    _write_csv(output_dir / "links.csv", fieldnames, rows)


def _export_images_csv(output_dir: Path, records: list[dict[str, Any]]) -> None:
    fieldnames = ["source_page_url", "image_url", "alt", "title", "width", "height", "loading"]
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for rec in records:
        src = rec.get("final_url") or rec.get("url", "")
        for img in rec.get("images", []):
            img_url = img.get("src", "")
            key = (src, img_url)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "source_page_url": src,
                    "image_url": img_url,
                    "alt": img.get("alt", ""),
                    "title": img.get("title", ""),
                    "width": img.get("width", ""),
                    "height": img.get("height", ""),
                    "loading": img.get("loading", ""),
                }
            )
    _write_csv(output_dir / "images.csv", fieldnames, rows)


def _export_tables_csv(output_dir: Path, records: list[dict[str, Any]]) -> None:
    fieldnames = ["source_page_url", "table_index", "caption", "row_index", "headers", "row_json", "row_text"]
    rows: list[dict[str, Any]] = []
    for rec in records:
        src = rec.get("final_url") or rec.get("url", "")
        for tbl in rec.get("tables", []):
            headers = tbl.get("headers", [])
            headers_json = json.dumps(headers, ensure_ascii=False)
            for row_idx, row_cells in enumerate(tbl.get("rows", [])):
                rows.append(
                    {
                        "source_page_url": src,
                        "table_index": tbl.get("index", 0),
                        "caption": tbl.get("caption", ""),
                        "row_index": row_idx,
                        "headers": headers_json,
                        "row_json": json.dumps(row_cells, ensure_ascii=False),
                        "row_text": " | ".join(row_cells),
                    }
                )
    _write_csv(output_dir / "tables.csv", fieldnames, rows)


def _build_summary_markdown(summary: dict[str, Any]) -> str:
    stats = summary.get("stats", {})
    lines = [
        "## Web Scraper Run Summary",
        "",
        f"- **Strategy:** `{summary.get('strategy')}`",
        f"- **Session ID:** `{summary.get('session_id')}`",
        f"- **Stop Reason:** `{summary.get('stop_reason')}`",
        f"- **Completed Queue:** `{summary.get('completed')}`",
        f"- **Pages Scraped:** {stats.get('pages_scraped', 0)}",
        f"- **Pending Queue:** {summary.get('pending_queue_count', 0)}",
        f"- **Skipped (Robots):** {stats.get('pages_skipped_robots', 0)}",
        f"- **Skipped (Duplicate Content):** {stats.get('pages_skipped_duplicate', 0)}",
        f"- **Blocked (Anti-bot/Access):** {stats.get('pages_blocked', 0)}",
        f"- **Errors:** {stats.get('pages_errored', 0)}",
        f"- **Total Links Extracted:** {stats.get('total_links', 0)}",
        f"- **Total Images Extracted:** {stats.get('total_images', 0)}",
        f"- **Total Tables Extracted:** {stats.get('total_tables', 0)}",
        f"- **Elapsed Seconds:** {summary.get('elapsed_seconds', 0.0):.2f}",
        "",
    ]

    issues = summary.get("issues") or []
    if issues:
        lines.append("### Skipped / Blocked / Errored URLs")
        lines.append("")
        lines.append("| Status | URL | Reason |")
        lines.append("| --- | --- | --- |")
        for issue in issues[:50]:
            status = str(issue.get("status", "")).replace("|", "\\|")
            url = str(issue.get("url", "")).replace("|", "\\|")
            reason = str(issue.get("reason", "")).replace("|", "\\|")
            lines.append(f"| `{status}` | {url} | {reason} |")
        if len(issues) > 50:
            lines.append(f"\n_...and {len(issues) - 50} more entries in `summary.json`._")
        lines.append("")

    return "\n".join(lines)


def _build_domain_overview(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_host: dict[str, dict[str, Any]] = {}
    for rec in records:
        url = rec.get("final_url") or rec.get("url") or ""
        host = (urlsplit(url).hostname or "unknown").lower()
        entry = by_host.setdefault(
            host,
            {
                "domain": host,
                "pages_count": 0,
                "total_words": 0,
                "total_tables": 0,
                "total_lists": 0,
                "total_definition_lists": 0,
                "_internal_links": set(),
                "_external_links": set(),
                "_images": set(),
            },
        )
        entry["pages_count"] += 1
        entry["total_words"] += int(rec.get("word_count", 0))
        entry["total_tables"] += len(rec.get("tables", []))
        entry["total_lists"] += len(rec.get("lists", []))
        entry["total_definition_lists"] += len(rec.get("definition_lists", []))
        for link in rec.get("internal_links", []):
            entry["_internal_links"].add(link)
        for link in rec.get("external_links", []):
            entry["_external_links"].add(link)
        for img in rec.get("images", []):
            src = img.get("src")
            if src:
                entry["_images"].add(src)

    overview: list[dict[str, Any]] = []
    for host in sorted(by_host):
        item = by_host[host]
        overview.append(
            {
                "domain": item["domain"],
                "pages_count": item["pages_count"],
                "total_words": item["total_words"],
                "total_tables": item["total_tables"],
                "total_lists": item["total_lists"],
                "total_definition_lists": item["total_definition_lists"],
                "unique_internal_links": len(item["_internal_links"]),
                "unique_external_links": len(item["_external_links"]),
                "unique_images": len(item["_images"]),
            }
        )
    return overview


def export_all(
    output_dir: Path,
    state: CrawlState,
    strategy: str,
    stop_reason: str,
    elapsed_seconds: float,
) -> dict[str, Any]:
    """Export JSON, CSVs, summary JSON, and summary Markdown from current state."""
    records = load_page_records(state.pages_jsonl_path)
    generated_at = datetime.now(timezone.utc).isoformat()
    domain_overview = _build_domain_overview(records)

    results_payload = {
        "metadata": {
            "generated_at": generated_at,
            "session_id": state.session_id,
            "strategy": strategy,
            "stop_reason": stop_reason,
            "seed_urls": state.seed_urls,
            "total_pages": len(records),
            "stats": state.stats,
        },
        "domain_overview": domain_overview,
        "issues": state.issues,
        "pages": records,
    }
    _atomic_write_text(
        output_dir / "results.json",
        json.dumps(results_payload, indent=2, ensure_ascii=False),
    )

    _export_results_csv(output_dir, records)
    _export_links_csv(output_dir, records)
    _export_images_csv(output_dir, records)
    _export_tables_csv(output_dir, records)

    summary = {
        "generated_at": generated_at,
        "session_id": state.session_id,
        "strategy": strategy,
        "seed_urls": state.seed_urls,
        "stop_reason": stop_reason,
        "completed": len(state.queue) == 0 and stop_reason == "queue_exhausted",
        "pending_queue_count": len(state.queue),
        "total_exported_records": len(records),
        "elapsed_seconds": round(elapsed_seconds, 2),
        "domain_overview": domain_overview,
        "stats": state.stats,
        "issues": state.issues,
    }
    _atomic_write_text(
        output_dir / "summary.json",
        json.dumps(summary, indent=2, ensure_ascii=False),
    )
    _atomic_write_text(output_dir / "summary.md", _build_summary_markdown(summary))
    return summary
