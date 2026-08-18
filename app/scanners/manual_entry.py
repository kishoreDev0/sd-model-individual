"""MANUAL_ENTRY source.

The honest substitute for an API that does not exist. A human observes a real
offer (a bank sign-up bonus, a posted staking APY, a specific Upwork job) and
records it here — either by editing ``data/manual_offers.yaml`` or through the
admin endpoint, which appends to the same file.

Validation is deliberately strict. Every record must state where it was seen,
when, and by whom. A record missing any of that is rejected, not defaulted.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

DEFAULT_STORE = Path(__file__).resolve().parent.parent.parent / "data" / "manual_offers.yaml"

REQUIRED_COMMON = ("id", "title", "jurisdiction", "person", "observed_at", "observed_by", "source_url")


class ManualEntryError(ValueError):
    pass


def store_path() -> Path:
    return Path(os.environ.get("MANUAL_OFFERS_PATH", DEFAULT_STORE))


def _parse_dt(value: Any, field: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ManualEntryError(f"{field} is not an ISO-8601 timestamp: {value!r}") from exc
    else:
        raise ManualEntryError(f"{field} is required and must be an ISO-8601 timestamp")
    if dt.tzinfo is None:
        raise ManualEntryError(
            f"{field} must include a timezone offset (e.g. '+05:30') so the "
            f"observation window is unambiguous"
        )
    return dt


def _dec(value: Any, field: str, *, required: bool = True) -> Decimal | None:
    if value is None:
        if required:
            raise ManualEntryError(f"{field} is required")
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ManualEntryError(f"{field} is not a number: {value!r}") from exc


def validate_common(record: dict) -> dict:
    missing = [k for k in REQUIRED_COMMON if not record.get(k)]
    if missing:
        raise ManualEntryError(
            f"manual entry is missing required field(s): {', '.join(missing)}. "
            f"Unverifiable records are rejected rather than defaulted."
        )
    observed_at = _parse_dt(record["observed_at"], "observed_at")
    if observed_at > datetime.now(timezone.utc):
        raise ManualEntryError("observed_at is in the future; that is not an observation")
    url = str(record["source_url"])
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ManualEntryError(
            "source_url must be the URL where the offer was actually seen "
            "(a screenshot path is not acceptable provenance on its own)"
        )
    confidence = record.get("confidence")
    if confidence is None:
        raise ManualEntryError(
            "confidence is required — state how sure you are that this offer is real "
            "and available to you (0..1). It is never guessed for you."
        )
    conf = float(confidence)
    if not 0.0 <= conf <= 1.0:
        raise ManualEntryError("confidence must be between 0 and 1")
    out = dict(record)
    out["observed_at"] = observed_at
    out["confidence"] = conf
    if record.get("expires_at"):
        out["expires_at"] = _parse_dt(record["expires_at"], "expires_at")
    return out


def load_records(section: str, path: str | Path | None = None) -> list[dict]:
    """Read one section of the manual store. Missing file -> empty list."""
    p = Path(path) if path else store_path()
    if not p.exists():
        return []
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    records = raw.get(section) or []
    if not isinstance(records, list):
        raise ManualEntryError(f"{p}: section {section!r} must be a list")
    return records


def append_record(section: str, record: dict, path: str | Path | None = None) -> dict:
    """Append a validated record. Used by the admin endpoint and the CLI."""
    p = Path(path) if path else store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else None
    raw = raw or {"version": 1}
    record = dict(record)
    record.setdefault("id", f"{section}-{uuid.uuid4().hex[:12]}")
    validate_common(record)  # raises before anything is written
    existing = raw.setdefault(section, [])
    if any(r.get("id") == record["id"] for r in existing):
        raise ManualEntryError(f"a record with id {record['id']!r} already exists")
    # Serialise datetimes back to ISO strings so the file stays hand-editable.
    serialisable = {
        k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in record.items()
    }
    existing.append(serialisable)
    p.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return serialisable
