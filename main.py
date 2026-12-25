"""Nightly orchestration: scrape -> parse -> dedupe -> append.

Designed for GitHub Actions, but runs locally too as long as the environment
variables in .env.example are set.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timezone

import parser as lead_parser
import scraper
import sheets

logger = logging.getLogger("leads")


def _configure_logging() -> None:
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _require(*names: str) -> None:
    missing = [name for name in names if not os.environ.get(name, "").strip()]
    if missing:
        raise RuntimeError("Missing required environment variables: " + ", ".join(missing))


def run() -> None:
    _configure_logging()
    _require("PORTAL_URL", "GEMINI_KEY", "GCP_KEY", "SHEET_ID")

    logger.info("Pipeline start")
    raw = scraper.scrape()
    logger.info("Scraped %d candidate records", len(raw))
    if not raw:
        logger.info("No fresh records; nothing to do")
        return

    leads = lead_parser.parse_records(raw)
    logger.info("Parsed %d leads", len(leads))
    if not leads:
        return

    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    for lead in leads:
        lead.setdefault("Scraped_At", stamp)

    added = sheets.append_leads(leads)
    logger.info("Pipeline done: %d new leads written", added)


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        logger.exception("Pipeline failed: %s", exc)
        sys.exit(1)
