"""Build and validate events in the KinesisIQ schema.

Every pipeline turns source rows into events through `make_event`, so the
rules for ids, timestamps, consent and required fields live in one place.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, time, timezone
from typing import Any

from .config import EVENT_NAMESPACE, PUBLIC_CONSENT, TORONTO_TZ

REQUIRED = (
    "event_id", "source", "anon_id", "site_id", "event_time", "modality",
    "consent_method", "consent_scope", "privacy_token",
)
COLUMNS = (
    "event_id", "source", "anon_id", "site_id", "zone", "event_time", "modality",
    "text_input", "payload", "consent_method", "consent_scope", "privacy_token",
    "geo_json",
)


class EventError(ValueError):
    """Raised when an event breaks the schema contract."""


def event_id(source: str, key: str) -> str:
    """Deterministic UUID5: same source + source key -> same id on every run."""
    if not key:
        raise EventError(f"{source}: empty source key, cannot build a stable event_id")
    return str(uuid.uuid5(EVENT_NAMESPACE, f"{source}:{key}"))


def anon_token(*parts: str) -> str:
    """Privacy token from public fields. Never pass a person's name here."""
    raw = "|".join(p.strip().upper() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def toronto_to_utc(value: date | datetime | str) -> str:
    """Interpret a date/naive datetime as America/Toronto local time, return ISO UTC.

    A bare date (or a month/year period start) becomes local midnight, so
    2026-03-01 -> 2026-03-01T05:00:00Z.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value.strip())
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.combine(value, time.min)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TORONTO_TZ)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_event(
    *,
    source: str,
    source_key: str,
    anon_id: str,
    site_id: str,
    event_time: str,
    modality: str,
    zone: str | None = None,
    text_input: str | None = None,
    payload: dict[str, Any] | None = None,
    geo_json: dict[str, Any] | None = None,
    consent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a validated event dict. `event_time` must already be ISO UTC."""
    ev = {
        "event_id": event_id(source, source_key),
        "source": source,
        "anon_id": anon_id,
        "site_id": site_id,
        "zone": zone,
        "event_time": event_time,
        "modality": modality,
        "text_input": text_input,
        "payload": payload,
        "geo_json": geo_json,
        **(consent or PUBLIC_CONSENT),
    }
    validate_event(ev)
    return ev


def validate_event(ev: dict[str, Any]) -> None:
    missing = [c for c in REQUIRED if ev.get(c) in (None, "", [])]
    if missing:
        raise EventError(f"event {ev.get('event_id')} missing required {missing}")
    t = ev["event_time"]
    if not (isinstance(t, str) and t.endswith("Z")):
        raise EventError(f"event_time must be ISO UTC ending in Z, got {t!r}")
    datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ")
    if not isinstance(ev["consent_scope"], list):
        raise EventError("consent_scope must be a list")
    if ev.get("payload") is not None:
        for k in ev["payload"]:
            if not (k.isalpha() and k.islower()):
                raise EventError(f"payload field {k!r} must be one lowercase word")
    geo = ev.get("geo_json")
    if geo:
        has_lon, has_lat = geo.get("longitude") is not None, geo.get("latitude") is not None
        if has_lon != has_lat:
            raise EventError("geo_json coordinates must be stored as a pair or not at all")


def to_row(ev: dict[str, Any]) -> tuple:
    """Serialize an event dict into a DB row tuple in COLUMNS order."""
    def j(v):
        return None if v is None else json.dumps(v, ensure_ascii=False, sort_keys=True)
    return tuple(
        j(ev.get(c)) if c in ("payload", "geo_json", "consent_scope") else ev.get(c)
        for c in COLUMNS
    )
