"""Load the demo seed relative to a single UTC calendar date."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path


DATE_OFFSET = re.compile(r"\{D([+-]\d+)\}")


def _resolve_dates(value, anchor_date: date):
    if isinstance(value, dict):
        return {key: _resolve_dates(item, anchor_date) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_dates(item, anchor_date) for item in value]
    if isinstance(value, str):
        return DATE_OFFSET.sub(
            lambda match: (anchor_date + timedelta(days=int(match[1]))).isoformat(),
            value,
        )
    return value


def load_relative_json(path: Path, anchor_date: date) -> dict:
    """Resolve date offsets in data, timestamps, and question text."""
    return _resolve_dates(json.loads(path.read_text(encoding="utf-8")), anchor_date)


def load_seed(anchor_date: date | None = None) -> dict:
    """Anchor a new seed to today in UTC, or replay a specified date."""
    if anchor_date is None:
        anchor_date = datetime.now(UTC).date()
    seed = load_relative_json(Path(__file__).with_name("ledger.json"), anchor_date)
    seed["anchor_date"] = anchor_date.isoformat()
    return seed
