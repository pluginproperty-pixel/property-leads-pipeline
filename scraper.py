"""Scrape recent county real-estate filings.

Every county publishes records in a different shape, so the target portal and
its CSS selectors come from environment variables (see .env.example). This
module opens the listing page with Playwright, keeps rows filed inside the
window (default: last 48 hours), then visits each detail page and returns its
text for the parser.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

# Add a format here if your county prints dates differently.
DATE_FORMATS = (
    "%m/%d/%Y",
    "%m/%d/%y",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d/%m/%Y",
)


@dataclass
class RawRecord:
    case_number: str
    filing_date: datetime | None
    filing_date_text: str
    source_url: str
    detail_text: str = ""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        logger.warning("Invalid %s, using %d", name, default)
        return default


def _parse_date(text: str) -> datetime | None:
    """Best-effort date parse; returns UTC midnight or None."""
    cleaned = " ".join(text.split())
    cleaned = re.sub(r"s+d{1,2}:d{2}(:d{2})?s*(AM|PM)?", "", cleaned, flags=re.I)
    cleaned = " ".join(cleaned.replace(",", ", ").split())
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _node_text(node, selector: str) -> str:
    found = node.select_one(selector)
    return found.get_text(" ", strip=True) if found else ""


def _scrape_beca_case_type(page, portal: str, timeout_ms: int, max_records: int, include_unknown: bool, cutoff: datetime) -> list[RawRecord]:
    """Brevard BECA flow: accept disclaimer -> CaseType search -> parse result rows."""
    case_type = os.getenv("BECA_CASE_TYPE", "PROBATE").strip() or "PROBATE"
    start_date = os.getenv("BECA_START_DATE", "").strip()
    end_date = os.getenv("BECA_END_DATE", "").strip()
    explicit_dates = bool(start_date and end_date)
    if not explicit_dates:
        # Default: last WINDOW_HOURS ending "today" UTC, clamped to 30-day BECA limit.
        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(hours=min(_env_int("WINDOW_HOURS", 48), 24 * 30))
        start_date = start_dt.strftime("%m/%d/%Y")
        end_date = end_dt.strftime("%m/%d/%Y")
    else:
        # When the operator gave exact dates, trust that window instead of NOW()-48h.
        parsed_start = _parse_date(start_date)
        if parsed_start:
            cutoff = parsed_start

    splash = os.getenv("BECA_SPLASH_URL", "https://vmatrix1.brevardclerk.us/beca/beca_splash.cfm").strip()
    page.goto(splash, wait_until="domcontentloaded", timeout=timeout_ms)
    if page.locator('input[name="RadioChk"][value="Yes"]').count():
        page.locator('input[name="RadioChk"][value="Yes"]').check()
    for sel in ['input[type="submit"]', 'button[type="submit"]', 'input[value*="Accept"]', 'input[value*="Submit"]']:
        loc = page.locator(sel)
        if loc.count():
            loc.first.click()
            break
    page.wait_for_load_state("domcontentled")

    page.goto(portal, wait_until="domcontentloaded", timeout=timeout_ms)
    # Case type field name on BECA CaseType_Search.cfm
    if page.locator('select[name="case_type"]').count():
        try:
            page.select_option('select[name="case_type"]', label=case_type)
        except Exception:
            page.select_option('select[name="case_type"]', value=case_type)
    for name, value in (("begin_date", start_date), ("end_date", end_date)):
        if page.locator(f'input[name="{name}"]').count():
            page.fill(f'input[name="{name}"]', value)
    page.locator('input[type="submit"], button[type="submit"]').first.click()
    page.wait_for_load_state("networkidle", timeout=timeout_ms)

    text = page.locator("body").inner_text(timeout=timeout_ms)
    m = re.search(r"(d+)s+records returned", text)
    if m:
        logger.info("BECA reported %s records returned (%s to %s, %s)", m.group(1), start_date, end_date, case_type)

    soup = BeautifulSoup(page.content(), "html.parser")
    candidates: list[RawRecord] = []
    for row in soup.select("table tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        date_text, case_no = cells[0], cells[1]
        if not re.search(r"d{1,2}/d{1,2}/d{2,4}", date_text):
            continue
        filed = _parse_date(date_text)
        if filed is None:
            if not include_unknown:
                continue
        elif filed < cutoff:
            continue
        href = ""
        link = row.find("a", href=True)
        if link:
            href = urljoin(page.url, link["href"])
        candidates.append(RawRecord(case_number=case_no, filing_date=filed, filing_date_text=date_text, source_url=href))
        if len(candidates) >= max_records:
            break
    return candidates


def scrape() -> list[RawRecord]:
    """Return fresh raw records. Raises on missing config or fatal browser errors."""
    portal = os.environ.get("PORTAL_URL", "").strip()
    if not portal:
        raise RuntimeError("PORTAL_URL is not set")

    row_selector = os.getenv("RECORD_ROW_SELECTOR", "tr")
    case_selector = os.getenv("CASE_NUMBER_SELECTOR", "td:nth-child(1)")
    date_selector = os.getenv("DATE_SELECTOR", "td:nth-child(2)")
    link_selector = os.getenv("DETAIL_LINK_SELECTOR", "a")

    window_hours = _env_int("WINDOW_HOURS", 48)
    max_records = _env_int("MAX_RECORDS", 100)
    delay_ms = _env_int("REQUEST_DELAY_MS", 200)
    timeout_ms = _env_int("REQUEST_TIMEOUT_MS", 30000)
    include_unknown = os.getenv("INCLUDE_UNKNOWN_DATES", "false").strip().lower() in {
        "1", "true", "yes", "y",
    }
    user_agent = os.getenv("USER_AGENT", "CountyLeadBot/1.0 (public-records research)")
    mode = os.getenv("PORTAL_MODE", "list").strip().lower()

    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    candidates: list[RawRecord] = []

    with sync_playwright() as pw:
        channel = os.getenv("PLAYWRIGHT_CHANNEL", "").strip() or None
        try:
            browser = pw.chromium.launch(channel=channel, headless=True) if channel else pw.chromium.launch(headless=True)
        except Exception:
            # Fallback for environments where bundled Chromium is blocked but Edge is installed.
            browser = pw.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(user_agent=user_agent)
        try:
            if mode == "beca_case_type" or "brevardclerk.us/beca/CaseType_Search.cfm" in portal:
                candidates = _scrape_beca_case_type(page, portal, timeout_ms, max_records, include_unknown, cutoff)
                logger.info("Found %d BECA candidate rows (window=%sh)", len(candidates), window_hours)
            else:
                page.goto(portal, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_selector(row_selector, timeout=timeout_ms)
                except PlaywrightTimeoutError:
                    logger.warning("No rows matched %r on the listing page", row_selector)

                soup = BeautifulSoup(page.content(), "html.parser")
                for row in soup.select(row_selector):
                    case_no = _node_text(row, case_selector)
                    date_text = _node_text(row, date_selector)
                    filed = _parse_date(date_text)

                    if filed is None:
                        if not include_unknown:
                            continue
                    elif filed < cutoff:
                        continue

                    link = row.select_one(link_selector)
                    href = ""
                    if link and link.has_attr("href"):
                        href = urljoin(portal, link["href"])

                    candidates.append(
                        RawRecord(
                            case_number=case_no or "(unknown)",
                            filing_date=filed,
                            filing_date_text=date_text,
                            source_url=href,
                        )
                    )
                    if len(candidates) >= max_records:
                        break

                logger.info("Found %d candidate rows filed since %s", len(candidates), cutoff.date())

            for record in candidates:
                if not record.source_url:
                    record.detail_text = record.case_number
                    continue
                try:
                    page.goto(record.source_url, wait_until="domcontentloaded", timeout=timeout_ms)
                    record.detail_text = page.locator("body").inner_text(timeout=timeout_ms)
                except PlaywrightTimeoutError:
                    logger.warning("Timed out reading %s", record.source_url)
                    record.detail_text = record.case_number
                if delay_ms:
                    page.wait_for_timeout(delay_ms)
        finally:
            browser.close()

    return candidates


if __name__ == "__main__":
    import json

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    for item in scrape():
        print(json.dumps({
            "case_number": item.case_number,
            "filing_date": item.filing_date_text,
            "url": item.source_url,
        }))
