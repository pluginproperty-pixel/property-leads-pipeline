"""Nightly multi-county orchestration: scrape -> parse -> dedupe -> append.

Designed for GitHub Actions, but runs locally too as long as the environment
variables in .env.example are set.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv

import parser as lead_parser
import scraper
import sheets
from scraper import CountyStatus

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
    load_dotenv()
    _configure_logging()
    _require("GEMINI_KEY", "GCP_KEY", "SHEET_ID")

    logger.info("Multi-county pipeline start")
    counties = scraper.load_counties()
    raw, statuses = scraper.scrape_all(counties)
    logger.info("Scraped %d candidate records", len(raw))

    by_county: dict[str, list[CountyStatus]] = {}
    for status in statuses:
        by_county.setdefault(status.county, []).append(status)

    leads: list[dict[str, str]] = []
    if raw:
        try:
            leads = lead_parser.parse_records(raw)
        except Exception as exc:
            logger.error("Gemini parsing failed: %s", exc)
            for status in statuses:
                if status.state == "ok":
                    status.state = "parse_error"
                    status.detail = f"Gemini: {str(exc)[:200]}"
        logger.info("Parsed %d leads", len(leads))

    written = sheets.append_leads(leads)
    sheets.write_status(statuses)

    counts: dict[str, int] = {}
    for status in statuses:
        counts[status.state] = counts.get(status.state, 0) + 1
    logger.info("Pipeline complete: %d counties, %d leads appended, states=%s", len(statuses), written, counts)


if __name__ == "__main__":
    run()
