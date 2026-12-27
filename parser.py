"""Turn raw county text into clean lead JSON with Gemini Flash.

Uses structured output (response_schema) so the model returns valid JSON with
exactly the fields we need. Records are sent in small batches to stay inside
the free-tier limits and to keep costs at zero.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

from google import genai
from google.genai import types

from scraper import RawRecord

logger = logging.getLogger(__name__)

LEAD_FIELDS = [
    "Filing_Date",
    "County",
    "Case_Number",
    "Owner_Name",
    "Property_Address",
    "Est_Debt_Value",
]

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "leads": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {field: {"type": "STRING"} for field in LEAD_FIELDS},
                "required": LEAD_FIELDS,
            },
        },
    },
    "required": ["leads"],
}

PROMPT_TEMPLATE = """You extract public-record probate lead data for Florida county clerk pages.
Return ONLY JSON matching the supplied schema.

Rules:
- One object per input item, in the same order as given.
- County: use the county hint exactly as given (Florida).
- Filing_Date: YYYY-MM-DD. Prefer the page text; use the date hint if unclear.
- Case_Number: use the case number hint when present.
- Owner_Name: the person or entity named as owner, decedent, or personal representative.
- Property_Address: full street address, city, state and ZIP when available.
- Est_Debt_Value: digits only, no currency symbol or commas, e.g. 12500. Include an estimate only when the page states a value; otherwise empty string.
- If a value is genuinely absent, use an empty string. Never invent facts.

Items:
{payload}"""


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else default


def _model():
    key = os.environ.get("GEMINI_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_KEY is not set")
    return genai.Client(api_key=key), os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


def _normalise(data: Any, batch: list[RawRecord]) -> list[dict[str, str]]:
    leads = data.get("leads", data) if isinstance(data, dict) else data
    if not isinstance(leads, list):
        raise ValueError("Gemini response was not a list of leads")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    out: list[dict[str, str]] = []
    for index, item in enumerate(leads[: len(batch)]):
        if not isinstance(item, dict):
            item = {}
        row = {field: str(item.get(field, "") or "").strip() for field in LEAD_FIELDS}
        record = batch[index]
        row["County"] = record.county or row["County"]
        row["Case_Number"] = row["Case_Number"] or record.case_number
        row["Filing_Date"] = row["Filing_Date"] or record.filing_date_text
        row["Source_URL"] = record.source_url
        row["Scraped_At"] = now
        if row["Case_Number"]:
            out.append(row)
    return out


def parse_batch(batch: list[RawRecord]) -> list[dict[str, str]]:
    """Parse one batch. Retries with backoff, then raises."""
    if not batch:
        return []

    max_chars = _env_int("MAX_TEXT_CHARS", 12000)
    payload = [
        {
            "county_hint": record.county,
            "case_number_hint": record.case_number,
            "filing_date_hint": record.filing_date_text,
            "source_url": record.source_url,
            "page_text": record.detail_text[:max_chars],
        }
        for record in batch
    ]

    client, model_name = _model()
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=RESPONSE_SCHEMA,
        temperature=0,
    )

    retries = _env_int("GEMINI_RETRIES", 3)
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=PROMPT_TEMPLATE.format(payload=json.dumps(payload)),
                config=config,
            )
            text = (response.text or "").strip()
            if text.startswith("```"):
                text = text.strip("```")
                if text.lower().startswith("json"):
                    text = text[4:].strip()
            return _normalise(json.loads(text), batch)
        except Exception as exc:
            last_error = exc
            logger.warning("Gemini attempt %d/%d failed: %s", attempt, retries, exc)
            if attempt < retries:
                time.sleep(2 ** attempt)

    raise RuntimeError(f"Gemini parsing failed after {retries} attempts") from last_error


def parse_records(records: list[RawRecord]) -> list[dict[str, str]]:
    """Parse all records in configured batch sizes, keeping each county in its own batch."""
    size = max(1, _env_int("GEMINI_BATCH_SIZE", 10))
    grouped: dict[str, list[RawRecord]] = {}
    for record in records:
        grouped.setdefault(record.county, []).append(record)

    parsed: list[dict[str, str]] = []
    for county, items in grouped.items():
        for start in range(0, len(items), size):
            try:
                parsed.extend(parse_batch(items[start : start + size]))
            except Exception as exc:
                logger.error("Parser failed for %s batch %d: %s", county, start // size + 1, exc)
                raise
    return parsed
