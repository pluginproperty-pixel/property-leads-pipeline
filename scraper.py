"""Scrape recent probate filings from Florida county clerk portals.

All 67 Florida counties are listed in counties.json. Each county uses one of
three adapters:
  - beca_case_type: Brevard's verified BECA CaseType search
  - civitek_ocrs: CiviTek Online Court Records Search (shared by 30 counties)
  - generic: heuristic date/case-type form filling for the remaining portals

Every county runs independently. A portal that demands login, hits a CAPTCHA,
times out, or has no date-filtered search is recorded as a status row rather
than stopping the rest of the run.
"""

from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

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

DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}")
CASE_RE = re.compile(r"\b[A-Z]{2}[- ]?\d{2,4}[- ]?[A-Z0-9-]{2,}\b|\b\d{4}[- ]?[A-Z]{2}[- ]?\d{3,}\b|\b(?:PR|PROBATE|25|26)-\d{3,}\b", re.I)
CASE_LABEL_RE = re.compile(r"case\s*(?:no|number|#)|docket|probate\s*#", re.I)
DATE_LABEL_RE = re.compile(r"filing\s*date|date\s*filed|file\s*date|filed|date", re.I)
BLOCK_RE = re.compile(
    r"just a moment|checking your browser|enable javascript and cookies|access denied|"
    r"cloudflare|turnstile|captcha|user name:|password:|log in|sign in|"
    r"register to search|registered user|please log in|session expired|"
    r"security verification|are you a robot",
    re.I,
)


@dataclass
class RawRecord:
    case_number: str
    filing_date: datetime | None
    filing_date_text: str
    source_url: str
    detail_text: str = ""
    county: str = ""


@dataclass
class CountyStatus:
    county: str
    adapter: str
    state: str
    candidates: int = 0
    detail: str = ""
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))


class PortalBlocked(Exception):
    """Portal requires login, CAPTCHA, or otherwise blocks anonymous access."""


class PortalUnreachable(Exception):
    """Portal did not respond (connection refused, timeout, or DNS failure)."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        logger.warning("Invalid %s, using %d", name, default)
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "y"}


def _parse_date(text: str) -> datetime | None:
    """Best-effort date parse; returns UTC midnight or None."""
    cleaned = " ".join(text.split())
    cleaned = re.sub(r"\s+\d{1,2}:\d{2}(:\d{2})?\s*(AM|PM)?", "", cleaned, flags=re.I)
    cleaned = " ".join(cleaned.replace(",", ", ").split())
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    # Some portals include a date inside a longer cell.
    m = DATE_RE.search(text)
    if m:
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(m.group(0), fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _node_text(node, selector: str) -> str:
    found = node.select_one(selector)
    return found.get_text(" ", strip=True) if found else ""


def load_counties(path: str | Path | None = None) -> list[dict]:
    """Load the 67-county registry, applying optional include/exclude filters."""
    path = Path(path) if path else Path(__file__).with_name("counties.json")
    counties = json.loads(path.read_text(encoding="utf-8"))

    include = {name.strip().casefold() for name in os.getenv("COUNTIES", "").split(",") if name.strip()}
    exclude = {name.strip().casefold() for name in os.getenv("EXCLUDE_COUNTIES", "").split(",") if name.strip()}
    allow_restricted = _env_bool("ALLOW_RESTRICTED_COUNTIES", True)
    limit = _env_int("COUNTY_LIMIT", 0)

    selected = []
    for county in counties:
        name = county["name"]
        key = name.casefold()
        if include and key not in include:
            continue
        if key in exclude:
            continue
        if not allow_restricted and county.get("commercial_restriction"):
            continue
        selected.append(county)
        if limit and len(selected) >= limit:
            break
    logger.info("Selected %d of %d Florida counties", len(selected), len(counties))
    return selected


def _window() -> tuple[datetime, str, str]:
    """Return (cutoff, start_date, end_date) in MM/DD/YYYY for the configured window."""
    hours = min(_env_int("WINDOW_HOURS", 168), 24 * 30)
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(hours=hours)
    return start_dt, start_dt.strftime("%m/%d/%Y"), end_dt.strftime("%m/%d/%Y")


def _check_blocked(page) -> None:
    """Raise PortalBlocked when the page is a login, CAPTCHA, or agreement gate."""
    try:
        text = page.locator("body").inner_text(timeout=5000)
    except Exception:
        return
    sample = text[:3000]
    if re.search(r"just a moment|checking your browser|enable javascript and cookies|turnstile|are you a robot", sample, re.I):
        raise PortalBlocked("Bot challenge / Cloudflare")
    if re.search(r"\buser name\s*:|\bpassword\s*:", sample, re.I) and not re.search(r"filing date|case number", sample, re.I):
        raise PortalBlocked("Login required")
    if re.search(r"access denied|not authorized", sample, re.I):
        raise PortalBlocked("Access denied")


def _accept_gates(page, timeout_ms: int) -> None:
    """Click anonymous/public access and disclaimer buttons when present."""
    clickables = [
        'input[value*="Public" i]',
        'button:has-text("Public")',
        'a:has-text("Public Access")',
        'input[value*="Anonymous" i]',
        'button:has-text("Anonymous")',
        'input[name="RadioChk"][value="Yes"]',
        'input[value*="I Agree" i]',
        'input[value*="Agree" i]',
        'button:has-text("I Agree")',
        'button:has-text("Accept")',
        'input[value*="Accept" i]',
    ]
    clicks = 0
    for selector in clickables:
        if clicks >= 3:
            break
        loc = page.locator(selector)
        if loc.count():
            try:
                loc.first.click(timeout=2000)
                page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 8000))
                clicks += 1
            except Exception:
                continue


def _fill_probate_form(page, start_date: str, end_date: str, timeout_ms: int) -> bool:
    """Best-effort date + probate case-type search form filler. Returns True if submitted."""
    date_inputs = page.locator(
        'input[type="date"], input[type="text"][name*="date" i], input[type="text"][id*="date" i], '
        'input[name*="start" i], input[name*="begin" i], input[name*="from" i], '
        'input[name*="end" i], input[name*="to" i], input[placeholder*="date" i]'
    )
    filled_dates = 0
    for i in range(min(date_inputs.count(), 8)):
        inp = date_inputs.nth(i)
        try:
            attrs = " ".join(
                str(inp.get_attribute(a) or "") for a in ("name", "id", "placeholder", "aria-label")
            )
            if "to" in attrs.lower() or "end" in attrs.lower() or "through" in attrs.lower():
                value = end_date
            else:
                value = start_date
            inp.fill(value, timeout=1500)
            filled_dates += 1
        except Exception:
            continue

    selects = page.locator("select")
    for i in range(min(selects.count(), 10)):
        sel = selects.nth(i)
        try:
            options = sel.locator("option").all_text_contents()
            for opt in options:
                if "probate" in opt.strip().casefold():
                    try:
                        sel.select_option(label=opt.strip(), timeout=1500)
                    except Exception:
                        sel.select_option(value=opt.strip(), timeout=1500)
                    break
        except Exception:
            continue

    # Radio buttons for case type / access level.
    radios = page.locator('input[type="radio"]')
    for i in range(min(radios.count(), 12)):
        rad = radios.nth(i)
        try:
            attrs = " ".join(str(rad.get_attribute(a) or "") for a in ("name", "id", "value", "aria-label"))
            if re.search(r"probate|public|anonymous|no login|without login", attrs, re.I):
                rad.check(timeout=1000)
        except Exception:
            continue

    submits = page.locator(
        'input[type="submit"], button[type="submit"], input[value*="Search" i], '
        'button:has-text("Search"), button:has-text("Submit"), a:has-text("Search")'
    )
    for i in range(min(submits.count(), 10)):
        btn = submits.nth(i)
        try:
            if not btn.is_visible():
                continue
            label = " ".join(str(btn.get_attribute(a) or "") for a in ("value", "id", "name")) + btn.inner_text()
            if re.search(r"register|login|sign in|password", label, re.I):
                continue
            btn.click(timeout=3000)
            page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 12000))
            return True
        except Exception:
            continue
    return filled_dates > 0


def _extract_rows(html: str, page_url: str, county_name: str, cutoff: datetime,
                  max_records: int, include_unknown: bool) -> list[RawRecord]:
    """Pull date-filtered probate-looking rows out of any results table."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[RawRecord] = []
    seen: set[str] = set()

    for row in soup.select("table tr, [role='row']"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        joined = " | ".join(cells)
        date_text = next((c for c in cells if DATE_RE.search(c)), "")
        case_no = next(
            (
                c for c in cells
                if c != date_text
                and not DATE_RE.search(c)
                and re.search(r"\d", c)
                and (CASE_RE.search(c) or (len(c) >= 6 and re.search(r"[A-Za-z-]", c)))
            ),
            "",
        )
        if not case_no:
            # Some portals print "Case Number: 2024-PR-123" inside one cell.
            m = re.search(r"(?:case|docket)\s*(?:no\.?|number|#)?\s*[:#]?\s*([A-Z0-9][A-Z0-9 -/]{3,30})", joined, re.I)
            if m:
                case_no = m.group(1).strip()
        if not case_no or not re.search(r"\d", case_no):
            continue
        # Skip header/footer noise.
        if case_no.casefold() in seen or len(case_no) > 60:
            continue

        filed = _parse_date(date_text)
        if filed is None:
            if not include_unknown:
                continue
        elif filed < cutoff:
            continue

        href = ""
        for link in row.find_all("a", href=True):
            candidate_href = link["href"].strip()
            if candidate_href and not candidate_href.lower().startswith(("javascript:", "mailto:", "#")):
                href = urljoin(page_url, candidate_href)
                break

        seen.add(case_no.casefold())
        candidates.append(RawRecord(
            case_number=case_no,
            filing_date=filed,
            filing_date_text=date_text,
            source_url=href,
            county=county_name,
        ))
        if len(candidates) >= max_records:
            break
    return candidates


def _scrape_beca_case_type(page, county: dict, timeout_ms: int, max_records: int,
                           include_unknown: bool, cutoff: datetime) -> list[RawRecord]:
    """Brevard BECA flow: accept disclaimer -> CaseType search -> parse result rows."""
    case_type = os.getenv("BECA_CASE_TYPE", "PROBATE").strip() or "PROBATE"
    start_date = os.getenv("BECA_START_DATE", "").strip()
    end_date = os.getenv("BECA_END_DATE", "").strip()
    if start_date and end_date:
        parsed_start = _parse_date(start_date)
        if parsed_start:
            cutoff = parsed_start
    else:
        _, start_date, end_date = _window()

    splash = county.get("splash_url") or "https://vmatrix1.brevardclerk.us/beca/beca_splash.cfm"
    portal = county["search_url"]
    page.goto(splash, wait_until="domcontentloaded", timeout=timeout_ms)
    if page.locator('input[name="RadioChk"][value="Yes"]').count():
        page.locator('input[name="RadioChk"][value="Yes"]').check()
    for sel in ['input[type="submit"]', 'button[type="submit"]', 'input[value*="Accept"]', 'input[value*="Submit"]']:
        loc = page.locator(sel)
        if loc.count():
            loc.first.click()
            break
    page.wait_for_load_state("domcontentloaded")

    page.goto(portal, wait_until="domcontentloaded", timeout=timeout_ms)
    if page.locator('select[name="case_type"]').count():
        try:
            page.select_option('select[name="case_type"]', label=case_type)
        except Exception:
            page.select_option('select[name="case_type"]', value=case_type)
    for name, value in (("begin_date", start_date), ("end_date", end_date)):
        if page.locator(f'input[name="{name}"]').count():
            page.fill(f'input[name="{name}"]', value)
    page.locator('input[type="submit"], button[type="submit"]').first.click()
    page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 20000))

    text = page.locator("body").inner_text(timeout=timeout_ms)
    m = re.search(r"(\d+)\s+records returned", text)
    if m:
        logger.info("Brevard BECA reported %s records returned (%s to %s)", m.group(1), start_date, end_date)

    rows = _extract_rows(page.content(), page.url, county["name"], cutoff, max_records, include_unknown)
    if not rows:
        # Fall back to the original positional parser for BECA's 2-column table.
        soup = BeautifulSoup(page.content(), "html.parser")
        for row in soup.select("table tr"):
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cells) < 2 or not DATE_RE.search(cells[0]):
                continue
            filed = _parse_date(cells[0])
            if filed and filed < cutoff:
                continue
            if filed is None and not include_unknown:
                continue
            link = row.find("a", href=True)
            rows.append(RawRecord(
                case_number=cells[1],
                filing_date=filed,
                filing_date_text=cells[0],
                source_url=urljoin(page.url, link["href"]) if link else "",
                county=county["name"],
            ))
            if len(rows) >= max_records:
                break
    return rows


def _scrape_civitek_ocrs(page, county: dict, timeout_ms: int, max_records: int,
                         include_unknown: bool, cutoff: datetime) -> list[RawRecord]:
    """CiviTek OCRS: Public (anonymous) -> disclaimer -> date/probate search -> rows.

    Retries once on network errors, then reports PortalUnreachable so the county
    is not mislabelled as 'no_rows' when the portal is blocked at the IP level.
    """
    _, start_date, end_date = _window()
    last_error = ""
    for attempt in range(2):
        try:
            page.goto(county["search_url"], wait_until="domcontentloaded", timeout=timeout_ms)
            _accept_gates(page, timeout_ms)
            _check_blocked(page)
            submitted = _fill_probate_form(page, start_date, end_date, timeout_ms)
            if not submitted:
                # Forms not found this attempt; retry once.
                if attempt == 0:
                    page.wait_for_timeout(3000)
                    continue
                raise PortalBlocked("No date-filtered search form found")
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 12000))
            except PlaywrightTimeoutError:
                pass
            _check_blocked(page)
            return _extract_rows(page.content(), page.url, county["name"], cutoff, max_records, include_unknown)
        except PortalBlocked:
            raise
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            if attempt == 0:
                logger.warning("CivTek %s attempt 1 failed: %s", county["name"], last_error)
                page.wait_for_timeout(5000)
                continue
            logger.warning("CivTek %s failed after retry: %s", county["name"], last_error)
            raise PortalUnreachable(last_error) from exc
    raise PortalUnreachable(last_error or "Portal did not respond")


def _scrape_generic(page, county: dict, timeout_ms: int, max_records: int,
                    include_unknown: bool, cutoff: datetime) -> list[RawRecord]:
    """Heuristic search for portals with their own UI layout."""
    _, start_date, end_date = _window()
    page.goto(county["search_url"], wait_until="domcontentloaded", timeout=timeout_ms)
    _accept_gates(page, timeout_ms)
    _check_blocked(page)

    rows = _extract_rows(page.content(), page.url, county["name"], cutoff, max_records, include_unknown)
    if rows:
        return rows

    submitted = _fill_probate_form(page, start_date, end_date, timeout_ms)
    if not submitted:
        raise PortalBlocked("No date-filtered search form found")
    try:
        page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 12000))
    except PlaywrightTimeoutError:
        pass
    _check_blocked(page)
    return _extract_rows(page.content(), page.url, county["name"], cutoff, max_records, include_unknown)


def _scrape_one(county: dict) -> tuple[list[RawRecord], CountyStatus]:
    adapter = county.get("adapter", "generic")
    timeout_ms = _env_int("REQUEST_TIMEOUT_MS", 20000)
    max_records = _env_int("MAX_RECORDS", 100)
    delay_ms = _env_int("REQUEST_DELAY_MS", 100)
    include_unknown = _env_bool("INCLUDE_UNKNOWN_DATES", False)
    user_agent = os.getenv("USER_AGENT", "CountyLeadBot/1.0 (public-records research)")
    cutoff, _, _ = _window()

    records: list[RawRecord] = []
    status = CountyStatus(county=county["name"], adapter=adapter, state="ok")
    try:
        with sync_playwright() as pw:
            channel = os.getenv("PLAYWRIGHT_CHANNEL", "").strip() or None
            try:
                browser = pw.chromium.launch(channel=channel, headless=True) if channel else pw.chromium.launch(headless=True)
            except Exception:
                browser = pw.chromium.launch(channel="msedge", headless=True)
            try:
                page = browser.new_page(user_agent=user_agent)
                if adapter == "beca_case_type":
                    records = _scrape_beca_case_type(page, county, timeout_ms, max_records, include_unknown, cutoff)
                elif adapter == "civitek_ocrs":
                    records = _scrape_civitek_ocrs(page, county, timeout_ms, max_records, include_unknown, cutoff)
                else:
                    records = _scrape_generic(page, county, timeout_ms, max_records, include_unknown, cutoff)

                for record in records:
                    if not record.source_url:
                        record.detail_text = f"County: {record.county}\nCase: {record.case_number}\nFiled: {record.filing_date_text}"
                        continue
                    try:
                        page.goto(record.source_url, wait_until="domcontentloaded", timeout=timeout_ms)
                        record.detail_text = page.locator("body").inner_text(timeout=timeout_ms)
                    except Exception:
                        record.detail_text = f"County: {record.county}\nCase: {record.case_number}\nFiled: {record.filing_date_text}"
                    if delay_ms:
                        page.wait_for_timeout(delay_ms)
            finally:
                browser.close()
    except PortalBlocked as exc:
        status.state = "blocked"
        status.detail = str(exc)
        logger.warning("%s blocked: %s", county["name"], exc)
        return [], status
    except PortalUnreachable as exc:
        status.state = "unreachable"
        status.detail = str(exc)
        logger.warning("%s unreachable: %s", county["name"], exc)
        return [], status
    except Exception as exc:
        status.state = "error"
        status.detail = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning("%s failed: %s", county["name"], status.detail)
        return [], status

    status.candidates = len(records)
    if not records:
        status.state = "no_rows"
        status.detail = "No rows in the configured filing window"
    else:
        status.detail = f"{len(records)} row(s) in last {_env_int('WINDOW_HOURS', 168)}h"
    logger.info("%s: %s (%s)", county["name"], status.state, status.detail)
    return records, status


def scrape_all(counties: list[dict] | None = None) -> tuple[list[RawRecord], list[CountyStatus]]:
    """Run all configured counties in parallel, isolating errors per county."""
    counties = counties if counties is not None else load_counties()
    workers = max(1, _env_int("COUNTY_WORKERS", 4))
    all_records: list[RawRecord] = []
    statuses: list[CountyStatus] = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_scrape_one, county): county["name"] for county in counties}
        for future in as_completed(futures):
            records, status = future.result()
            all_records.extend(records)
            statuses.append(status)

    statuses.sort(key=lambda s: s.county.casefold())
    logger.info("Scraped %d candidate rows across %d counties", len(all_records), len(statuses))
    return all_records, statuses


def scrape() -> list[RawRecord]:
    """Backwards-compatible single-call entry point."""
    return scrape_all()[0]


if __name__ == "__main__":
    import sys

    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    if len(sys.argv) > 1:
        chosen = {name.strip().casefold() for name in sys.argv[1:]}
        subset = [c for c in load_counties() if c["name"].casefold() in chosen]
    else:
        subset = load_counties()
    rows, report = scrape_all(subset)
    for status in report:
        print(f"{status.county:15} {status.state:8} {status.candidates:3}  {status.detail}")
    for item in rows:
        print(json.dumps({
            "county": item.county,
            "case_number": item.case_number,
            "filing_date": item.filing_date_text,
            "url": item.source_url,
        }))
