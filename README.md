# GitHub Actions Automated Web Scraper

An automated, URL-based web scraping system built with **Python**, **Playwright (headless Chromium)**, and **GitHub Actions**.

It accepts one or multiple target URLs, waits for JavaScript-rendered and dynamically loaded content, follows pagination, discovers internal pages within the allowed domain (**Deep Website Scraping + Extract Everything**), avoids duplicate URLs and records, saves checkpoints for resuming interrupted runs, and exports **JSON**, **CSV**, **HTML**, and **PNG screenshots** as downloadable GitHub Actions Artifacts.

> **Responsible Scraping Notice:** This scraper respects `robots.txt` policies, `Crawl-delay`, `nofollow` directives, rate limits, and access restrictions. When a site presents a CAPTCHA, anti-bot challenge, login wall, or HTTP `401`/`403`/`429` block, the scraper logs the restriction and stops accessing that resource rather than attempting to bypass it.

---

## Project Structure

```text
github-web-scraper/
├── .github/
│   └── workflows/
│       └── scraper.yml        # GitHub Actions workflow (6-hour limit, cache/resume, artifacts)
├── scraper/
│   ├── __init__.py
│   ├── browser.py             # Headless Chromium lifecycle & anti-bot/block detection
│   ├── config.py              # CLI config, URL normalization, domain filters
│   ├── exporter.py            # JSON, CSV, HTML, PNG screenshots & summary exports
│   ├── extractor.py           # Extract everything (text, headings, links, images, tables, meta)
│   ├── main.py                # CLI runner & resumable crawl orchestrator
│   ├── pagination.py          # Auto/selector pagination, scroll lazy-load, Load More clicks
│   ├── robots.py              # robots.txt and Crawl-delay compliance checker
│   ├── state.py               # Persistent queue, visited URLs, content hashes & checkpoints
│   ├── ui.py                  # Zero-dependency Web UI server & background job API
│   └── static/
│       └── index.html         # Web Scraper Studio UI (local runner + GitHub Cloud tab)
├── docs/
│   └── index.html             # Standalone GitHub Pages cloud launcher UI
├── tests/                     # Unit, API, and Playwright end-to-end tests
├── output/                    # Generated outputs (uploaded as GitHub Artifacts)
├── app.py                     # One-command Web UI launcher (`python app.py`)
├── Start Scraper UI.bat       # Windows double-click Web UI launcher
├── urls.txt                   # Default seed URLs (one URL per line)
├── requirements.txt           # Python dependencies
└── README.md
```

---

## Extraction Strategy

The default configuration uses **Deep Website Scraping (`--strategy deep`) + Extract Everything**:

- **Deep website discovery:** Starts from each URL in `urls.txt` (or `--urls`), extracts all page data, and automatically discovers and visits internal links within the seed domain up to `--max-depth` and `--max-pages`.
- **Single-page + pagination mode (`--strategy single`):** Scrapes only the target URLs and configured pagination pages without broad internal link crawling.
- **Comprehensive extraction per page:**
  - Full cleaned visible text, word count, character count, paragraphs
  - Headings (`h1`–`h6`)
  - Metadata (`title`, `description`, `keywords`, `author`, `canonical`, `lang`, `robots`, OpenGraph `og:*`, Twitter tags) and JSON-LD structured data
  - Internal & external links (resolved and deduplicated)
  - Images (`src`, lazy `data-src`/`srcset`, `alt`, `title`, dimensions)
  - Tables (headers, caption, and rows)
  - Raw rendered `.html` snapshots and full-page `.png` screenshots

---

## User-Friendly Web Interface (Recommended for Non-Technical Users)

### Option 1: Local Web Dashboard (`Web Scraper Studio`)

Launch the graphical browser interface with one command (or double-click `Start Scraper UI.bat` on Windows):

```bash
pip install -r requirements.txt
playwright install chromium
python app.py
```

This opens **Web Scraper Studio** in your browser (`http://127.0.0.1:8080`), where anyone can:
- Paste one or multiple URLs without editing config files
- Choose **Deep Website Scrape** or **Target Pages + Pagination Only**
- Watch live progress, pause/stop gracefully, and resume later
- Search and inspect extracted **text**, **tables**, **links**, **images**, **screenshots**, and **HTML snapshots**
- Download individual CSV/JSON files or **Download All (ZIP)** in one click
- Trigger cloud runs on **GitHub Actions** from the **Run on GitHub Cloud** tab

### Option 2: GitHub Pages Cloud UI (`docs/index.html`)

In your GitHub repository under **Settings -> Pages**, set **Source** to **Deploy from a branch** (`main`, `/docs` folder). GitHub will host `docs/index.html` as a public web interface where users can trigger and monitor cloud scrapes on GitHub Actions from any browser.

---

## Running on GitHub Actions

1. Push this repository to GitHub.
2. Add your target URLs to `urls.txt` (one per line) **or** pass them manually when triggering the workflow.
3. Open your repository on GitHub -> **Actions** -> **Automated Web Scraper** -> **Run workflow**.
4. Configure optional inputs (`urls`, `strategy`, `max_pages`, `max_depth`, `pagination_mode`, `next_selector`, `load_more_selector`, `delay_seconds`, `respect_robots`, `resume`, `session_id`, `max_runtime_minutes`).
5. When the job completes (or stops gracefully before the 6-hour limit), download the **`scrape-results-<run_id>`** artifact from the workflow run page.

### Output Files in Artifact (`output/`)

| File / Folder | Description |
| --- | --- |
| `results.json` | Complete structured JSON payload with all pages, metadata, text, links, images, tables |
| `results.csv` | One row per scraped page with counts, metadata, preview, and full text |
| `links.csv` | Flattened table of all extracted links (`is_internal`, `is_nofollow`, anchor text) |
| `images.csv` | Flattened table of all extracted images (`src`, `alt`, `title`, dimensions) |
| `tables.csv` | Flattened table of all extracted HTML table rows |
| `html/` | Raw rendered HTML snapshots per scraped page |
| `screenshots/` | Full-page PNG screenshots per scraped page |
| `summary.json` & `summary.md` | Crawl totals, stop reason, and blocked/skipped/error breakdown |
| `state.json` & `pages.jsonl` | Checkpoint state enabling seamless resume across runs |

### Resuming Long Crawls (Up to 6 Hours Per Job)

GitHub Actions allows up to **360 minutes (6 hours)** per job. By default, the workflow sets `--max-runtime-minutes 340` so the scraper finishes gracefully with 20 minutes left to flush state and upload artifacts.

To continue an interrupted or time-limited crawl:
- **Automatic cache resume:** Trigger **Run workflow** with `resume: true` and the same `session_id` (default: `default`).
- **Resume from a specific run's artifact:** Enter the previous run's numeric ID in `resume_from_run_id` when triggering **Run workflow**.

---

## Running Locally

```bash
pip install -r requirements.txt
playwright install chromium

# Deep crawl using urls.txt
python -m scraper.main --urls-file urls.txt --max-pages 50 --max-depth 2

# Scrape specific URLs with custom selectors
python -m scraper.main \
  --urls https://example.com \
  --strategy deep \
  --max-pages 100 \
  --pagination-mode auto \
  --delay 1.0
```

### Key CLI Flags

- `--urls`: One or more URLs (overrides `urls.txt`).
- `--strategy {deep,single}`: Deep internal crawl (`deep`) or target + pagination only (`single`).
- `--max-pages`: Maximum pages to scrape before stopping (resumable).
- `--max-depth`: Maximum internal link depth from seed URLs.
- `--allow-subdomains`: Include subdomains of seed hosts.
- `--pagination-mode {auto,selector,off}`: Automatic next/page-link detection, explicit selector only, or off.
- `--next-selector`: CSS selector for Next Page links or JS Next buttons.
- `--load-more-selector`: CSS selector for in-page "Load More" buttons.
- `--max-pagination-pages`: Maximum pagination pages per starting URL.
- `--delay`: Minimum polite delay in seconds between requests per domain.
- `--no-robots`: Disable `robots.txt` checking (enabled by default).
- `--no-html` / `--no-screenshots`: Skip saving raw HTML or PNG files.
- `--no-resume`: Ignore saved state and start a clean run.
- `--max-runtime-minutes`: Graceful shutdown deadline in minutes.

---

## Running Tests

```bash
pip install pytest
pytest -v
```
