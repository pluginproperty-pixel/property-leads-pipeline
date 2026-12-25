from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from google import geni
from google.genai import types

from scraper import RawRecord

logger = logging.getLogger(__name__)

LEAD_FIELDS = [
    'Filing_Date',
    'Case_Number',
    'Owner_Name',
    'Property_Address',
    'Est_Debt_Value',
]

RESPONSE_SCHEMA = {
    'type': 'OBJECT',
    'properties': {
        'leads': {
            'type': 'ARRAY',
            'items': {
                'type': 'OBJECT',
                'properties': {field: {'type': 'STRING'} for field in LEAD_FIELDS},
                'required': LEAD_FIELDS,
            },
        },
    },
    'required': ['leads'],
}

PROMPT_TEMPLATE = 'You extract public-record real-estate lead data for the USA.' + '\n' + 'Return ONLY JSON matching the supplied schema.' + '\n' + '\n' + 'Rules:' + '\n' + '- One object per input item, in the same order as given.' + '\n' + '- Filing_Date: YYYY-MM-DD. Prefer the page text; use the date hint if unclear.' + '\n' + '- Case_Number: use the case number hint when present.' + '\n' + '- Owner_Name: the person or entity named as owner or deceased.' + '\n' + '- Property_Address: full street address, city, state and ZIP when available.' + '\n' + '- Est_Debt_Value: digits only, no currency symbol or commas, e.g. 12500.' + '\n' + '- If a value is genuinely absent, use an empty string. Never invent facts.' + '\n' + '\n' + 'Items:' + '\n' + '{payload}';

_env_int = lambda name, default: int(os.getenv(name, str(default))) if os.getenv(name, '').strip().isdigit() else default


def _model():
    key = os.environ.get('GEMINI_KEY', '').strip()
    if not key:
        raise RuntimeError('GEMINI_KEY is not set')
    return genai.Client(api_key=key), os.getenv('GEMINI_MODEL', 'gemini-3.5-flash-lite')


def _normalise(data, batch):
    leads = data.get('leads', data) if isinstance(data, dict) else data
    if not isinstance(leads, list):
        raise ValueError('Gemini response was not a list of leads')

    out = []
    for index, item in enumerate(leads[:10]):
        if not isinstance(item, dict):
            item = {}
        row = {field: str(item.get(field, '') or '').strip() for field in LEAD_FIELDS}
        row['Source_URL'] = batch[index].source_url if index < len(batch) else ''
        out.append(row)
    return out


def parse_batch(batch):
    'Parse one batch. Retries with backoff, then raises.'
    if not batch:
        return []

    max_chars = 12000
    payload = [
        {
            'case_number_hint': record.case_number,
            'filing_date_hint': record.filing_date_text,
            'source_url': record.source_url,
            'page_text': record.detail_text[:max_chars],
        }
        for record in batch
    ]

    client, model_name = _model()
    config = types.GenerateContentConfig(
        response_mime_type='application/json',
        response_schema=RESPONSE_SCHEMA,
        temperature=0,
    )

    retries = 3
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=PROMPT_TEMPLATE.format(payload=json.dumps(payload)),
                config=config,
            )
            text = (response.text or '').strip()
            if text.startswith('```'):
                text = text.strip('```')
                if text.lower().startswith('json'):
                    text = text[4:].strip()
            return _normalise(json.loads(text), batch)
        except Exception as exc:
            last_error = exc
            print(f'Gemini attempt {attempt}/3 failed: {exc}')
            if attempt < retries:
                time.sleep(2 ** attempt)

    raise RuntimeError(f'Gemini parsing failed after 3 attempts') from last_error


def parse_records(records):
    'Parse all records in configured batch sizes.'
    size = 10
    parsed = []
    for start in range(0, len(records), size):
        parsed.extend(parse_batch(records[start : start + size]))
    return parsed
