#!/usr/bin/env python3
"""
scrape.py
=========

Scrapes Huawei AppGallery app pages and builds a clean JSON database.

For every entry in `data/appgallery_data.json` (a list of {"id", "url"}
objects) this script visits the AppGallery page with a headless Chromium
browser (Playwright), waits for the dynamic content to render, and pulls
out:

    - name          the app's display name
    - icon          the app icon image URL
    - brief         a short description / summary
    - screenshots   3-8 unique screenshot image URLs
    - sourceUrl     the original AppGallery URL (echoed back)

Design notes
------------
AppGallery is a JS-rendered single page app, and its markup changes over
time. Instead of relying on a single brittle CSS selector, every field is
extracted with a small chain of strategies (structured data -> meta tags
-> DOM selectors), falling back to the next strategy if the previous one
comes up empty. This makes the scraper noticeably more resilient to minor
markup changes without needing to touch the code.

Usage
-----
    python scripts/scrape.py \
        --input data/appgallery_data.json \
        --output data/output.json \
        --errors logs/errors.json \
        --proxies proxies.json          # optional

Exit code is always 0 unless the input file itself cannot be read/parsed,
so a handful of failed apps never breaks the GitHub Actions workflow.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, TypedDict
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

# --------------------------------------------------------------------------- #
# Configuration constants
# --------------------------------------------------------------------------- #

MAX_ATTEMPTS = 3                 # retries per app, per requirements
MIN_SCREENSHOTS = 3
MAX_SCREENSHOTS = 8
NAV_TIMEOUT_MS = 45_000          # page.goto timeout
CONTENT_TIMEOUT_MS = 15_000      # wait-for-selector timeout
MAX_CONCURRENCY = 4              # parallel tabs (kept modest to avoid bans)
RETRY_BASE_DELAY_SECONDS = 3.0   # exponential backoff base

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("appgallery_scraper")


# --------------------------------------------------------------------------- #
# Typed data structures
# --------------------------------------------------------------------------- #

class AppEntry(TypedDict):
    """One row of the input file: data/appgallery_data.json."""
    id: str
    url: str


class AppRecord(TypedDict):
    """One row of the output file: data/output.json."""
    id: str
    name: str
    icon: str
    brief: str
    screenshots: list[str]
    sourceUrl: str


@dataclass
class ScrapeError:
    """A single failure, recorded for logs/errors.json."""
    id: str
    url: str
    attempts: int
    message: str
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "attempts": self.attempts,
            "message": self.message,
            "timestamp": self.timestamp,
        }


# --------------------------------------------------------------------------- #
# Input / output helpers
# --------------------------------------------------------------------------- #

def load_input_entries(path: Path) -> list[AppEntry]:
    """Load and validate the list of apps to scrape."""
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    if not isinstance(raw, list):
        raise ValueError(f"{path} must contain a JSON array")

    entries: list[AppEntry] = []
    for i, item in enumerate(raw):
        if "id" not in item or "url" not in item:
            logger.warning("Skipping malformed entry at index %d: %r", i, item)
            continue
        entries.append({"id": str(item["id"]), "url": str(item["url"])})
    return entries


def load_proxy_pool(path: Optional[Path]) -> list[dict[str, Any]]:
    """
    Load an optional proxy list.

    Expected shape (matches the free-proxy-list style export used by this
    project): a JSON array of objects each containing at least a "proxy"
    field such as "socks5://1.2.3.4:1080". Any object missing a usable
    "proxy" URL is skipped. If the file does not exist, an empty list is
    returned and the scraper simply runs without a proxy.
    """
    if path is None or not path.exists():
        logger.info("No proxies.json found - running without a proxy.")
        return []

    try:
        with path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read proxy file %s (%s) - ignoring.", path, exc)
        return []

    pool: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        proxy_url = item.get("proxy")
        if proxy_url:
            pool.append(item)

    logger.info("Loaded %d proxies from %s.", len(pool), path)
    return pool


def playwright_proxy_from_entry(entry: dict[str, Any]) -> dict[str, str]:
    """Convert one proxy-pool entry into Playwright's `proxy` launch option."""
    parsed = urlparse(entry["proxy"])
    server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    proxy_opt: dict[str, str] = {"server": server}
    if parsed.username:
        proxy_opt["username"] = parsed.username
    if parsed.password:
        proxy_opt["password"] = parsed.password
    return proxy_opt


# --------------------------------------------------------------------------- #
# Field extraction helpers (operate on rendered HTML via BeautifulSoup)
# --------------------------------------------------------------------------- #

def _text_or_none(node) -> Optional[str]:
    if node is None:
        return None
    text = node.get_text(strip=True) if hasattr(node, "get_text") else str(node)
    return text or None


def _clean_image_url(url: str, base_url: str) -> str:
    """
    Resolve a possibly-relative image URL and, where possible, upgrade a
    thumbnail URL to its original-resolution counterpart. AppGallery's CDN
    (dbankcdn) commonly serves resized variants through path segments like
    `/icon144/`; we leave the path alone (resizing is CDN-side and swapping
    it isn't guaranteed to exist) but we do strip obvious query-string
    resize parameters, since those *are* safe to drop.
    """
    absolute = urljoin(base_url, url.strip())
    parsed = urlparse(absolute)
    # Strip known thumbnail/resize query parameters while keeping the path.
    if parsed.query:
        junk_params = {"quality", "imageView2", "imageMogr2", "thumbnail"}
        kept = [
            kv for kv in parsed.query.split("&")
            if kv.split("=")[0] not in junk_params
        ]
        absolute = absolute.split("?")[0] + (("?" + "&".join(kept)) if kept else "")
    return absolute


def extract_name(soup: BeautifulSoup) -> str:
    """Strategy chain: og:title -> <title> -> heading selectors."""
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        return og_title["content"].strip()

    if soup.title and soup.title.string:
        # AppGallery <title> tags are usually "App Name - AppGallery"
        return soup.title.string.split(" - ")[0].strip()

    for selector in ["h1[class*='title']", "h1[class*='name']", "h1"]:
        node = soup.select_one(selector)
        text = _text_or_none(node)
        if text:
            return text

    return "Unknown"


def extract_icon(soup: BeautifulSoup, base_url: str) -> str:
    """Strategy chain: og:image -> <link rel=icon> -> app-icon selectors."""
    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        return _clean_image_url(og_image["content"], base_url)

    for selector in [
        "img[class*='app-icon']",
        "img[class*='appIcon']",
        "img[class*='icon']",
        "div[class*='icon'] img",
    ]:
        node = soup.select_one(selector)
        if node and (src := node.get("src") or node.get("data-src")):
            return _clean_image_url(src, base_url)

    return ""


def extract_brief(soup: BeautifulSoup) -> str:
    """Strategy chain: og:description -> meta description -> intro/desc DOM node."""
    og_desc = soup.find("meta", property="og:description")
    if og_desc and og_desc.get("content"):
        return og_desc["content"].strip()

    meta_desc = soup.find("meta", attrs={"name": "description"})
    if meta_desc and meta_desc.get("content"):
        return meta_desc["content"].strip()

    for selector in [
        "[class*='brief']",
        "[class*='intro']",
        "[class*='desc'] p",
        "[class*='description']",
    ]:
        node = soup.select_one(selector)
        text = _text_or_none(node)
        if text:
            return text

    return ""


def extract_screenshots(soup: BeautifulSoup, base_url: str) -> list[str]:
    """
    Collect candidate screenshot images from the app's gallery/carousel,
    resolve them to absolute URLs, drop obvious non-screenshot images
    (icons, badges), de-duplicate while preserving order, then clamp the
    result to MIN_SCREENSHOTS..MAX_SCREENSHOTS.
    """
    candidates: list[str] = []

    gallery_selectors = [
        "[class*='screenshot'] img",
        "[class*='swiper-slide'] img",
        "[class*='gallery'] img",
        "[class*='preview'] img",
        "picture source",
    ]
    for selector in gallery_selectors:
        for node in soup.select(selector):
            src = (
                node.get("src")
                or node.get("data-src")
                or node.get("srcset", "").split(" ")[0]
            )
            if src:
                candidates.append(_clean_image_url(src, base_url))
        if candidates:
            # Stop at the first selector that actually yielded results,
            # to avoid mixing unrelated image sets from later selectors.
            break

    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for url in candidates:
        if url not in seen and "icon" not in url.lower():
            seen.add(url)
            unique.append(url)

    return unique[:MAX_SCREENSHOTS]


def parse_app_page(html: str, source_url: str, app_id: str) -> AppRecord:
    """Turn a rendered HTML document into a fully-populated AppRecord."""
    soup = BeautifulSoup(html, "html.parser")

    name = extract_name(soup)
    icon = extract_icon(soup, source_url)
    brief = extract_brief(soup)
    screenshots = extract_screenshots(soup, source_url)

    if len(screenshots) < MIN_SCREENSHOTS:
        raise ValueError(
            f"Only found {len(screenshots)} screenshot(s), "
            f"need at least {MIN_SCREENSHOTS}"
        )

    return {
        "id": app_id,
        "name": name,
        "icon": icon,
        "brief": brief,
        "screenshots": screenshots,
        "sourceUrl": source_url,
    }


# --------------------------------------------------------------------------- #
# Playwright page handling
# --------------------------------------------------------------------------- #

async def fetch_rendered_html(page: Page, url: str) -> str:
    """Navigate to `url` and wait for the app-detail content to render."""
    await page.goto(url, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")

    # Wait for network activity to settle so lazy-loaded screenshots exist.
    try:
        await page.wait_for_load_state("networkidle", timeout=CONTENT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        # Not fatal - some pages keep long-poll connections open forever.
        pass

    # Best-effort wait for something that looks like the detail content.
    for selector in ["h1", "[class*='screenshot']", "[class*='gallery']"]:
        try:
            await page.wait_for_selector(selector, timeout=5_000)
            break
        except PlaywrightTimeoutError:
            continue

    # A little extra settle time for lazy-loaded / animated carousels.
    await page.wait_for_timeout(1_500)

    return await page.content()


async def scrape_single_app(
    context: BrowserContext,
    entry: AppEntry,
    semaphore: asyncio.Semaphore,
) -> tuple[Optional[AppRecord], Optional[ScrapeError]]:
    """
    Scrape one app with up to MAX_ATTEMPTS retries. Never raises - any
    failure after the final attempt is converted into a ScrapeError so the
    caller can continue with the rest of the batch.
    """
    app_id, url = entry["id"], entry["url"]
    last_error: Optional[Exception] = None

    async with semaphore:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            page: Optional[Page] = None
            try:
                page = await context.new_page()
                html = await fetch_rendered_html(page, url)
                record = parse_app_page(html, url, app_id)
                logger.info("OK   [%s] '%s' (%d screenshots)",
                            app_id, record["name"], len(record["screenshots"]))
                return record, None

            except Exception as exc:  # noqa: BLE001 - we want to catch everything here
                last_error = exc
                logger.warning(
                    "FAIL [%s] attempt %d/%d: %s",
                    app_id, attempt, MAX_ATTEMPTS, exc,
                )
                if attempt < MAX_ATTEMPTS:
                    # Exponential backoff with a little jitter before retrying.
                    delay = RETRY_BASE_DELAY_SECONDS * attempt + random.uniform(0, 1)
                    await asyncio.sleep(delay)

            finally:
                if page is not None:
                    await page.close()

    error = ScrapeError(
        id=app_id,
        url=url,
        attempts=MAX_ATTEMPTS,
        message=f"{type(last_error).__name__}: {last_error}",
    )
    return None, error


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

async def run(
    input_path: Path,
    output_path: Path,
    errors_path: Path,
    proxies_path: Optional[Path],
) -> int:
    entries = load_input_entries(input_path)
    if not entries:
        logger.error("No valid entries found in %s - nothing to do.", input_path)
        output_path.write_text("[]", encoding="utf-8")
        errors_path.write_text("[]", encoding="utf-8")
        return 0

    proxy_pool = load_proxy_pool(proxies_path)
    launch_proxy = (
        playwright_proxy_from_entry(random.choice(proxy_pool)) if proxy_pool else None
    )
    if launch_proxy:
        logger.info("Using proxy server: %s", launch_proxy["server"])

    records: list[AppRecord] = []
    errors: list[ScrapeError] = []
    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

    async with async_playwright() as playwright:
        browser = await launch_browser(playwright, launch_proxy)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 900},
            locale="en-US",
        )

        try:
            tasks = [
                scrape_single_app(context, entry, semaphore) for entry in entries
            ]
            results = await asyncio.gather(*tasks)
        finally:
            await context.close()
            await browser.close()

    for record, error in results:
        if record is not None:
            records.append(record)
        if error is not None:
            errors.append(error)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    errors_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)

    with errors_path.open("w", encoding="utf-8") as f:
        json.dump([e.to_dict() for e in errors], f, indent=2, ensure_ascii=False)

    logger.info(
        "Done. %d succeeded, %d failed out of %d total.",
        len(records), len(errors), len(entries),
    )
    return 0


async def launch_browser(
    playwright: Playwright, proxy: Optional[dict[str, str]]
) -> Browser:
    """Launch headless Chromium, optionally routed through a proxy."""
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if proxy:
        launch_kwargs["proxy"] = proxy

    try:
        return await playwright.chromium.launch(**launch_kwargs)
    except Exception as exc:
        if proxy:
            logger.warning(
                "Failed to launch Chromium with proxy (%s). "
                "Retrying without a proxy.", exc,
            )
            launch_kwargs.pop("proxy", None)
            return await playwright.chromium.launch(**launch_kwargs)
        raise


# --------------------------------------------------------------------------- #
# CLI entry point
# --------------------------------------------------------------------------- #

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape Huawei AppGallery pages.")
    parser.add_argument(
        "--input", type=Path, default=Path("data/appgallery_data.json"),
        help="Path to the input list of {id, url} entries.",
    )
    parser.add_argument(
        "--output", type=Path, default=Path("data/output.json"),
        help="Path to write the resulting JSON database.",
    )
    parser.add_argument(
        "--errors", type=Path, default=Path("logs/errors.json"),
        help="Path to write the list of failed apps.",
    )
    parser.add_argument(
        "--proxies", type=Path, default=Path("proxies.json"),
        help="Optional path to a proxy pool JSON file (skipped if missing).",
    )
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    try:
        exit_code = asyncio.run(
            run(args.input, args.output, args.errors, args.proxies)
        )
    except Exception:
        logger.error("Fatal error while running the scraper:\n%s", traceback.format_exc())
        sys.exit(1)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
