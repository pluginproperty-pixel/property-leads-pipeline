from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError, WorksheetNotFound

logger = logging.getLogger(__name__)

HEADERS = [
    'Filing_Date',
    'Case_Number',
    'Owner_Name',
    'Property_Address',
    'Est_Debt_Value',
    'Source_URL',
    'Scraped_At',
]

SCOPES = [
    'https://www.googleapis.com/auth/spreadsheets',
    'https://www.googleapis.com/auth/drive',
]


def _client() -> gspread.Client:
    raw_key = os.environ.get('GCP_KEY', '').strip()
    if raw_key.startswith('@'):
        raw_key = Path(raw_key[1:].strip()).read_text(encoding='utf-8').strip()
    if raw_key:
        info = json.loads(raw_key)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        path = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS', '').strip()
        if not path:
            raise RuntimeError('Set GCP_KEY or GOOGLE_APPLICATION_CREDENTIALS')
        creds = Credentials.from_service_account_file(path, scopes=SCOPES)
    return gspread.authorize(creds)


def _worksheet(client: gspread.Client):
    sheet_id = os.environ.get('SHEET_ID', '').strip()
    if not sheet_id:
        raise RuntimeError('SHEET_ID is not set')
    spreadsheet = client.open_by_key(sheet_id)
    name = os.getenv('SHEET_NAME', 'Leads')
    try:
        return spreadsheet.worksheet(name)
    except WorksheetNotFound:
        logger.info('Creating worksheet %s', name)
        return spreadsheet.add_worksheet(title=name, rows=1000, cols=len(HEADERS))


def append_leads(leads: list[dict[str, str]]) -> int:
    'Append only leads whose Case_Number is not already in the sheet.'
    if not leads:
        return 0

    worksheet = _worksheet(_client())

    header = worksheet.row_values(1)
    if not header:
        worksheet.append_row(HEADERS, value_input_option='USER_ENTERED')
        header = HEADERS
    logger.debug('Sheet header: %s', header)

    known: set[str] = set()
    for row in worksheet.get_all_values()[1:]:
        if len(row) > 1 and row[1].strip():
            known.add(row[1].strip().casefold())

    new_rows: list[list[str]] = []
    for lead in leads:
        case = str(lead.get('Case_Number', '') or '').strip()
        if not case or case.casefold() in known:
            continue
        known.add(case.casefold())
        new_rows.append([str(lead.get(name, '') or '') for name in HEADERS])

    if not new_rows:
        logger.info('No new leads; every case number already exists')
        return 0

    try:
        worksheet.append_rows(new_rows, value_input_option='USER_ENTERED')
    except APIError as exc:
        logger.error('Google Sheets append failed: %s', exc)
        raise

    logger.info('Appended %d new leads', len(new_rows))
    return len(new_rows)
