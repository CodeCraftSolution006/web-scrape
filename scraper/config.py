"""Configuration, URL normalization, and domain-scope helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 "
    "GitHubWebScraper/1.0"
)

StrategyType = Literal["deep", "single"]
PaginationModeType = Literal["auto", "selector", "off"]


@dataclass
class ScraperConfig:
    """Runtime settings for a scraping run."""

    urls: list[str]
    output_dir: Path = Path("output")
    strategy: StrategyType = "deep"
    max_pages: int = 100
    max_depth: int = 3
    allow_subdomains: bool = False
    discover_sitemap: bool = True
    pagination_mode: PaginationModeType = "auto"
    next_selector: str | None = None
    load_more_selector: str | None = None
    max_pagination_pages: int = 20
    scroll_steps: int = 3
    scroll_pause_ms: int = 600
    wait_selector: str | None = None
    wait_after_load_ms: int = 500
    navigation_timeout_ms: int = 30000
    network_idle_timeout_ms: int = 5000
    delay_seconds: float = 1.0
    respect_robots: bool = True
    save_html: bool = True
    save_screenshots: bool = True
    deduplicate_content: bool = True
    resume: bool = True
    session_id: str = "default"
    checkpoint_interval: int = 5
    max_runtime_minutes: float = 340.0
    user_agent: str = DEFAULT_USER_AGENT
    headless: bool = True
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)


def normalize_url(url: str) -> str:
    """Return a canonical HTTP(S) URL without fragments or default ports."""
    raw = url.strip()
    if not raw:
        raise ValueError("URL cannot be empty")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"URL missing host: {url!r}")

    host = parsed.hostname.lower()
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"

    path = parsed.path or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


def is_valid_http_url(url: str) -> bool:
    """Return True if url is a syntactically valid http/https URL."""
    try:
        normalize_url(url)
        return True
    except ValueError:
        return False


def get_origin(url: str) -> str:
    """Return scheme://netloc for a URL."""
    parsed = urlsplit(normalize_url(url))
    return f"{parsed.scheme}://{parsed.netloc}"


def is_same_domain(
    candidate_url: str,
    allowed_hosts: set[str],
    allow_subdomains: bool = False,
) -> bool:
    """Check whether candidate_url belongs to one of allowed_hosts."""
    try:
        host = (urlsplit(normalize_url(candidate_url)).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in allowed_hosts:
        return True
    if allow_subdomains:
        return any(host == base or host.endswith(f".{base}") for base in allowed_hosts)
    return False


def matches_url_filters(
    url: str,
    include_patterns: list[str],
    exclude_patterns: list[str],
) -> bool:
    """Evaluate optional include/exclude regular expressions against a URL."""
    if include_patterns and not any(re.search(pat, url) for pat in include_patterns):
        return False
    if exclude_patterns and any(re.search(pat, url) for pat in exclude_patterns):
        return False
    return True


def parse_url_tokens(raw_values: list[str]) -> list[str]:
    """Split CLI URL arguments on whitespace/commas and normalize cleanly."""
    tokens: list[str] = []
    for item in raw_values:
        for part in re.split(r"[\s,]+", item.strip()):
            if part and not part.startswith("#"):
                tokens.append(part)
    return tokens


def load_urls(
    cli_urls: list[str] | None = None,
    urls_file: Path | None = None,
) -> list[str]:
    """Load, validate, normalize, and deduplicate seed URLs.

    If cli_urls yields any URLs, those take precedence over urls_file.
    """
    candidates: list[str] = []
    if cli_urls:
        candidates = parse_url_tokens(cli_urls)

    if not candidates and urls_file is not None and urls_file.exists():
        lines = urls_file.read_text(encoding="utf-8").splitlines()
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            candidates.extend(parse_url_tokens([stripped]))

    normalized: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        clean = normalize_url(raw)
        if clean not in seen:
            seen.add(clean)
            normalized.append(clean)
    return normalized
