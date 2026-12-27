"""Append new leads to Google Sheets, deduplicated by County + Case_Number.

Authentication uses a GCP service account. Paste the service-account JSON into
the GCP_KEY environment variable, or point GOOGLE_APPLICATION_CREDENTIALS at
the downloaded JSON file for local runs.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError, WorksheetNotFound

from scraper import CountyStatus

logger = logging.getLogger(__name__)

HEADERS = [
    "Filing_Date",
    "County",
    "Case_Number",
    "Owner_Name",
    "Property_Address",
    "Est_Debt_Value",
    "Source_URL",
    "Scraped_At",
]

STATUS_HEADERS = [
    "Checked_At",
    "County",
    "Adapter",
    "State",
    "Candidates",
    "Detail",
]

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def _client() -> gspread.Client:
    raw_key = os.environ.get("GCP_KEY", "").strip()
    if raw_key.startswith("@"):
        # Local convenience: GCP_KEY=@path/to/service-account.json
        raw_key = Path(raw_key[1:].strip()).read_text(encoding="utf-8").strip()
    if raw_key:
        info = json.loads(raw_key)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if not path:
            raise RuntimeError("Set GCP_KEY or GOOGLE_APPLICATION_CREDENTIALS")
        creds = Credentials.from_service_account_file(path, scopes=SCOPES)
    return gspread.authorize(creds)


def _spreadsheet(client: gspread.Client):
    sheet_id = os.environ.get("SHEET_ID", "").strip()
    if not sheet_id:
        raise RuntimeError("SHEET_ID is not set")
    return client.open_by_key(sheet_id)


def _worksheet(client: gspread.Client):
    spreadsheet = _spreadsheet(client)
    name = os.getenv("SHEET_NAME", "Leads")
    try:
        return spreadsheet.worksheet(name)
    except WorksheetNotFound:
        logger.info("Creating worksheet %s", name)
        return spreadsheet.add_worksheet(title=name, rows=1000, cols=len(HEADERS))


def ensure_schema(worksheet) -> None:
    """Add the County column to the original single-county sheet if missing."""
    header = worksheet.row_values(1)
    if header and "County" in header:
        return
    if not header:
        worksheet.append_row(HEADERS, value_input_option="USER_ENTERED")
        return

    logger.info("Migrating sheet to multi-county schema (adding County column)")
    worksheet.insert_cols([2])
    worksheet.update(range_name="B1", values=[["County"]])
    existing = worksheet.get_all_values()
    backfill: list[list[str]] = []
    for row in existing[1:]:
        source_url = row[6] if len(row) > 6 else ""
        backfill.append(["Brevard" if "brevardclerk.us" in source_url.lower() else ""])
    if backfill:
        worksheet.update(range_name=f"B2:B{len(backfill) + 1}", values=backfill)


def append_leads(leads: list[dict[str, str]]) -> int:
    """Append only leads whose (County, Case_Number) pair is not already in the sheet.

    Returns the number of rows actually written.
    """
    if not leads:
        return 0

    worksheet = _worksheet(_client())
    ensure_schema(worksheet)

    header = worksheet.row_values(1)
    logger.debug("Sheet header: %s", header)
    col = {name: i for i, name in enumerate(header)}

    known: set[tuple[str, str]] = set()
    for row in worksheet.get_all_values()[1:]:
        case = (row[col["Case_Number"]].strip().casefold() if "Case_Number" in col and len(row) > col["Case_Number"] else "")
        county = (row[col["County"]].strip().casefold() if "County" in col and len(row) > col["County"] else "")
        if case:
            known.add((county, case))

    new_rows: list[list[str]] = []
    for lead in leads:
        case = str(lead.get("Case_Number", "") or "").strip()
        county = str(lead.get("County", "") or "").strip()
        key = (county.casefold(), case.casefold())
        if not case or key in known:
            continue
        known.add(key)
        new_rows.append([str(lead.get(name, "") or "") for name in HEADERS])

    if not new_rows:
        logger.info("No new leads; every (County, Case_Number) already exists")
        return 0

    try:
        worksheet.append_rows(new_rows, value_input_option="USER_ENTERED")
    except APIError as exc:
        logger.error("Google Sheets append failed: %s", exc)
        raise

    logger.info("Appended %d new leads", len(new_rows))
    return len(new_rows)


def write_status(statuses: list[CountyStatus]) -> None:
    """Publish a fresh per-county health snapshot on the County_Status tab."""
    if not statuses:
        return
    spreadsheet = _spreadsheet(_client())
    name = os.getenv("STATUS_SHEET_NAME", "County_Status")
    try:
        worksheet = spreadsheet.worksheet(name)
    except WorksheetNotFound:
        # Only create if we have write permission; otherwise just log.
        try:
            worksheet = spreadsheet.add_worksheet(title=name, rows=100, cols=len(STATUS_HEADERS))
        except APIError:
            logger.warning("No permission to create %s tab; skipping status write", name)
            return
    worksheet.clear()
    worksheet.update(range_name="A1", values=[STATUS_HEADERS])
    rows = [
        [s.checked_at, s.county, s.adapter, s.state, s.candidates, s.detail[:400]]
        for s in statuses
    ]
    try:
        worksheet.append_rows(rows, value_input_option="USER_ENTERED")
    except APIError:
        logger.warning("No permission to write status rows; skipping status write")
    logger.info("Wrote %d county status rows to %s", len(rows), name)
