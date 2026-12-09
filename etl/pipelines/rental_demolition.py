"""Demolition and Replacement of Rental Housing Units -> events (Big Picture context; Pods 3 and 4).

Source: Toronto Open Data, package `demolition-and-replacement-of-rental-housing-units`,
        resource "Rental Demolition and Replacement" (CSV).
Grain:  one event per rental demolition file (RH File Number), dated by City Council approval.

Pod 1 uses it to set the LTB orders whose PDF gives demolition, conversion or major-repair
grounds (N13, "renoviction") beside the City's own demolition approvals, by ward. The file has
a ward but no coordinates (Pod 3 noted the same), so events have a ward and no neighbourhood.
"""
from __future__ import annotations

import csv
from collections import Counter

from ..ckan import toronto
from ..config import UNRESOLVED_SITE, ward_site_id
from ..events import anon_token, make_event, toronto_to_utc

SOURCE = "rental_demolition"
MODALITY = "rental_demolition"
PACKAGE = "demolition-and-replacement-of-rental-housing-units"
RESOURCE_PATTERN = r"^Rental Demolition and Replacement$"
OWNER = "pod3,pod4"


def extract(refresh: bool = False):
    c = toronto()
    return c.download(c.find_resource(PACKAGE, RESOURCE_PATTERN), refresh=refresh)


def _int(v):
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return None


def transform(rows):
    stats = Counter()
    events = []
    seen = set()
    # A file can appear twice (an amended approval, or an exact copy). Its homes are counted
    # once, at the FIRST Council approval, so units are never double counted.
    rows = sorted(rows, key=lambda r: (r.get("City Council Approval Date") or "9999"))
    for r in rows:
        stats["rows_read"] += 1
        file_no = (r.get("RH File Number") or "").strip()
        date = (r.get("City Council Approval Date") or "")[:10]
        if not file_no or not date or not date[:4].isdigit():
            stats["dropped_no_file_or_date"] += 1
            continue
        if file_no in seen:
            stats["dropped_repeat_file_kept_first_approval"] += 1
            continue
        seen.add(file_no)
        ward = _int(r.get("(Post 2018) Ward"))
        site = ward_site_id(str(ward)) if ward and 1 <= ward <= 25 else UNRESOLVED_SITE
        events.append(make_event(
            source=SOURCE, source_key=file_no, anon_id=anon_token("rhfile", file_no), site_id=site, zone=None,
            event_time=toronto_to_utc(date), modality=MODALITY, text_input=(r.get("Type") or "").strip() or None,
            payload={"demolished": _int(r.get("Total Rental Homes for Demolition")),
                     "affordable": _int(r.get("Affordable Rental Homes for Demolition")),
                     "replaced": _int(r.get("Total Rental Homes Replaced")), "ownerpod": OWNER},
            geo_json={"ward_label": site if site != UNRESOLVED_SITE else None,
                      "ward_code": f"{ward:02d}" if ward else None, "resolution": "ward_field"}))
    stats["events_built"] = len(events)
    return events, dict(stats)


def run(con, refresh: bool = False, limit: int | None = None) -> dict:
    from ..db import remove_stale, upsert_events
    path = extract(refresh)
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if limit:
        rows = rows[:limit]
    events, stats = transform(rows)
    stats.update(upsert_events(con, events))
    if not limit:
        stats["removed_stale"] = remove_stale(con, SOURCE, (e["event_id"] for e in events))
    stats["file"] = path.name
    return stats
