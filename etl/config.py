"""Paths and constants shared by every pipeline."""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("KIQ_DATA_DIR", ROOT / "data"))
RAW_DIR = DATA_DIR / "raw"              # downloaded source files (git-ignored)
REFERENCE_DIR = DATA_DIR / "reference"  # boundaries + address index (git-ignored)
DB_PATH = Path(os.environ.get("KIQ_DB_PATH", DATA_DIR / "kinesis_events.sqlite"))

TORONTO_TZ = ZoneInfo("America/Toronto")

# Fixed namespace so event_id = uuid5(NAMESPACE, "<source>:<source key>") is
# identical on every machine and every run. Never change this value.
EVENT_NAMESPACE = uuid.UUID("6b1f3c2e-9a4d-5e8f-b7c1-2d3e4f5a6b7c")

# City open data consent defaults (from the pipeline report template).
PUBLIC_CONSENT = {
    "consent_method": "public_data",
    "consent_scope": ["analytics", "research"],
    "privacy_token": "public",
}

# CKAN portals.
TORONTO_CKAN = "https://ckan0.cf.opendata.inter.prod-toronto.ca"
ONTARIO_CKAN = "https://data.ontario.ca"

# site_id used when a row is in Toronto but cannot be placed in a ward.
UNRESOLVED_SITE = "toronto_unresolved"


def ward_site_id(ward_code: str) -> str:
    """Canonical site_id for a 25-ward-model ward, e.g. '7' -> 'ward_07'."""
    return f"ward_{int(ward_code):02d}"
