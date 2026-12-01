"""Comprehensive HTML extraction engine ('extract everything' strategy)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from scraper.config import is_same_domain, normalize_url

_NON_VISIBLE_TAGS = ("script", "style", "noscript", "template", "svg")


def _clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _parse_soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def _extract_meta(soup: BeautifulSoup, base_url: str) -> dict[str, Any]:
    og: dict[str, str] = {}
    twitter: dict[str, str] = {}
    other: dict[str, str] = {}
    description = ""
    keywords = ""
    author = ""
    robots = ""

    for tag in soup.find_all("meta"):
        if not isinstance(tag, Tag):
            continue
        content = _clean_whitespace(str(tag.get("content") or ""))
        if not content:
            continue
        name = str(tag.get("name") or "").strip().lower()
        prop = str(tag.get("property") or "").strip().lower()
        key = prop or name
        if not key:
            continue

        if key == "description":
            description = content
        elif key == "keywords":
            keywords = content
        elif key == "author":
            author = content
        elif key == "robots":
            robots = content
        elif key.startswith("og:"):
            og[key[3:]] = content
        elif key.startswith("twitter:"):
            twitter[key[8:]] = content
        else:
            other[key] = content

    canonical_url = ""
    canonical_tag = soup.find(
        "link",
        rel=lambda v: v and "canonical" in [x.lower() for x in (v if isinstance(v, list) else str(v).split())],
    )
    if isinstance(canonical_tag, Tag) and canonical_tag.get("href"):
        canonical_url = urljoin(base_url, str(canonical_tag["href"]).strip())

    html_tag = soup.find("html")
    language = ""
    if isinstance(html_tag, Tag) and html_tag.get("lang"):
        language = str(html_tag["lang"]).strip()

    return {
        "description": description,
        "keywords": keywords,
        "author": author,
        "robots": robots,
        "canonical_url": canonical_url,
        "language": language,
        "og": og,
        "twitter": twitter,
        "other": other,
    }


def _extract_structured_data(soup: BeautifulSoup) -> list[Any]:
    items: list[Any] = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            items.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return items


def _extract_headings(soup: BeautifulSoup) -> list[dict[str, str]]:
    headings: list[dict[str, str]] = []
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        txt = _clean_whitespace(tag.get_text(" ", strip=True))
        if txt:
            headings.append({"level": tag.name.lower(), "text": txt})
    return headings


def _extract_paragraphs(soup: BeautifulSoup) -> list[str]:
    paragraphs: list[str] = []
    for p in soup.find_all("p"):
        txt = _clean_whitespace(p.get_text(" ", strip=True))
        if txt:
            paragraphs.append(txt)
    return paragraphs


def _extract_links(
    soup: BeautifulSoup,
    base_url: str,
    allowed_hosts: set[str],
    allow_subdomains: bool,
) -> list[dict[str, Any]]:
    by_url: dict[str, dict[str, Any]] = {}
    for anchor in soup.find_all("a", href=True):
        raw_href = str(anchor.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        resolved = urljoin(base_url, raw_href)
        try:
            norm = normalize_url(resolved)
        except ValueError:
            continue

        rel_attr = anchor.get("rel") or []
        rel_tokens = [str(x).lower() for x in (rel_attr if isinstance(rel_attr, list) else str(rel_attr).split())]
        anchor_text = _clean_whitespace(anchor.get_text(" ", strip=True)) or _clean_whitespace(str(anchor.get("aria-label") or ""))
        is_internal = is_same_domain(norm, allowed_hosts, allow_subdomains=allow_subdomains)
        is_nofollow = "nofollow" in rel_tokens

        if norm not in by_url:
            by_url[norm] = {
                "url": norm,
                "text": anchor_text,
                "rel": rel_tokens,
                "is_internal": is_internal,
                "is_nofollow": is_nofollow,
            }
        elif not by_url[norm]["text"] and anchor_text:
            by_url[norm]["text"] = anchor_text

    return list(by_url.values())


def _pick_image_src(img: Tag) -> str:
    for attr in ("src", "data-src", "data-lazy-src", "data-original"):
        val = str(img.get(attr) or "").strip()
        if val and not val.startswith("data:image/svg+xml"):
            return val
    srcset = str(img.get("srcset") or img.get("data-srcset") or "").strip()
    if srcset:
        first_candidate = srcset.split(",")[0].strip().split()[0]
        if first_candidate:
            return first_candidate
    return ""


def _extract_images(soup: BeautifulSoup, base_url: str) -> list[dict[str, str]]:
    images: list[dict[str, str]] = []
    seen: set[str] = set()
    for img in soup.find_all("img"):
        raw_src = _pick_image_src(img)
        if not raw_src:
            continue
        resolved = raw_src if raw_src.startswith("data:") else urljoin(base_url, raw_src)
        if resolved in seen:
            continue
        seen.add(resolved)
        images.append(
            {
                "src": resolved,
                "alt": _clean_whitespace(str(img.get("alt") or "")),
                "title": _clean_whitespace(str(img.get("title") or "")),
                "width": str(img.get("width") or "").strip(),
                "height": str(img.get("height") or "").strip(),
                "loading": str(img.get("loading") or "").strip(),
            }
        )
    return images


def _extract_tables(soup: BeautifulSoup) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for idx, table in enumerate(soup.find_all("table")):
        caption_tag = table.find("caption")
        caption = _clean_whitespace(caption_tag.get_text(" ", strip=True)) if caption_tag else ""

        headers: list[str] = []
        thead = table.find("thead")
        if thead:
            header_rows = thead.find_all("tr")
            if header_rows:
                headers = [_clean_whitespace(cell.get_text(" ", strip=True)) for cell in header_rows[-1].find_all(["th", "td"])]

        rows: list[list[str]] = []
        all_rows = table.find_all("tr")
        for row_pos, tr in enumerate(all_rows):
            if thead and tr.find_parent("thead") is thead:
                continue
            cells = tr.find_all(["th", "td"])
            if not cells:
                continue
            values = [_clean_whitespace(cell.get_text(" ", strip=True)) for cell in cells]
            if not headers and row_pos == 0 and all(cell.name == "th" for cell in cells):
                headers = values
                continue
            if any(values):
                rows.append(values)

        if headers or rows:
            tables.append(
                {
                    "index": idx,
                    "caption": caption,
                    "headers": headers,
                    "rows": rows,
                    "row_count": len(rows),
                }
            )
    return tables


def _extract_lists(soup: BeautifulSoup) -> list[dict[str, Any]]:
    lists: list[dict[str, Any]] = []
    for tag in soup.find_all(["ul", "ol"]):
        if tag.find_parent(["nav", "header", "footer"]):
            continue
        items = [_clean_whitespace(li.get_text(" ", strip=True)) for li in tag.find_all("li", recursive=False)]
        items = [it for it in items if it]
        if items:
            lists.append({"type": tag.name.lower(), "items": items[:100], "item_count": len(items)})
        if len(lists) >= 50:
            break
    return lists


def _extract_definition_lists(soup: BeautifulSoup) -> list[dict[str, str]]:
    pairs: list[dict[str, str]] = []
    for dl in soup.find_all("dl"):
        current_term = ""
        for child in dl.find_all(["dt", "dd"], recursive=False):
            text = _clean_whitespace(child.get_text(" ", strip=True))
            if not text:
                continue
            if child.name == "dt":
                current_term = text
            elif child.name == "dd":
                pairs.append({"term": current_term or "Item", "definition": text})
    return pairs[:200]


def _extract_media(soup: BeautifulSoup, base_url: str) -> list[dict[str, str]]:
    media: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for tag in soup.find_all(["video", "audio", "iframe"]):
        raw_src = str(tag.get("src") or "").strip()
        if not raw_src:
            src_tag = tag.find("source", src=True)
            if isinstance(src_tag, Tag):
                raw_src = str(src_tag.get("src") or "").strip()
        if not raw_src or raw_src.startswith("javascript:"):
            continue
        resolved = urljoin(base_url, raw_src)
        key = (tag.name.lower(), resolved)
        if key in seen:
            continue
        seen.add(key)
        media.append(
            {
                "tag": tag.name.lower(),
                "src": resolved,
                "title": _clean_whitespace(str(tag.get("title") or tag.get("aria-label") or "")),
            }
        )
    return media[:100]


def _extract_visible_text(soup: BeautifulSoup) -> str:
    for tag in soup.find_all(_NON_VISIBLE_TAGS):
        tag.decompose()
    raw_lines = soup.get_text("\n").splitlines()
    lines = [_clean_whitespace(line) for line in raw_lines]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def compute_content_hash(title: str, text: str) -> str:
    """Compute a deterministic SHA-256 fingerprint for deduplicating records."""
    payload = f"{_clean_whitespace(title)}\n{text}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()


def extract_page_data(
    html: str,
    url: str,
    final_url: str,
    allowed_hosts: set[str],
    allow_subdomains: bool = False,
    status_code: int | None = None,
    content_type: str = "",
    title_override: str = "",
    depth: int = 0,
    source_url: str = "",
    is_pagination: bool = False,
    pagination_page: int = 1,
) -> dict[str, Any]:
    """Extract text, headings, links, images, tables, metadata, and structured data."""
    soup = _parse_soup(html)

    title_tag = soup.find("title")
    title = _clean_whitespace(title_tag.get_text(" ", strip=True)) if title_tag else ""
    if not title and title_override:
        title = _clean_whitespace(title_override)

    meta = _extract_meta(soup, final_url)
    structured_data = _extract_structured_data(soup)
    headings = _extract_headings(soup)
    paragraphs = _extract_paragraphs(soup)
    links = _extract_links(soup, final_url, allowed_hosts=allowed_hosts, allow_subdomains=allow_subdomains)
    images = _extract_images(soup, final_url)
    tables = _extract_tables(soup)
    lists = _extract_lists(soup)
    definition_lists = _extract_definition_lists(soup)
    media = _extract_media(soup, final_url)
    text = _extract_visible_text(soup)

    internal_links = [item["url"] for item in links if item["is_internal"]]
    external_links = [item["url"] for item in links if not item["is_internal"]]
    h1_list = [h["text"] for h in headings if h["level"] == "h1"]

    return {
        "url": url,
        "final_url": final_url,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "status_code": status_code,
        "content_type": content_type,
        "depth": depth,
        "source_url": source_url,
        "is_pagination": is_pagination,
        "pagination_page": pagination_page,
        "title": title,
        "language": meta["language"],
        "canonical_url": meta["canonical_url"],
        "meta": {
            "description": meta["description"],
            "keywords": meta["keywords"],
            "author": meta["author"],
            "robots": meta["robots"],
            "og": meta["og"],
            "twitter": meta["twitter"],
            "other": meta["other"],
        },
        "structured_data": structured_data,
        "headings": headings,
        "h1": h1_list,
        "paragraphs": paragraphs,
        "text": text,
        "word_count": len(text.split()) if text else 0,
        "char_count": len(text),
        "links": links,
        "internal_links": internal_links,
        "external_links": external_links,
        "images": images,
        "tables": tables,
        "lists": lists,
        "definition_lists": definition_lists,
        "media": media,
        "content_hash": compute_content_hash(title, text),
        "html_file": "",
        "screenshot_file": "",
    }
