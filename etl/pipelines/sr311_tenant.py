"""311 Service Requests (tenant-relevant types) -> events (Big Picture context; owned by Pod 4).

Source: Toronto Open Data, package `311-service-requests-customer-initiated`,
        resource "311 Service Requests 2026" (ZIP with one CSV).
Grain:  one event per service request of a tenant-relevant type:
        Property Standards and Maintenance Violations, Adequate Heat, Air Conditioning in a
        Rental Unit, Excessive Heat in a Rental Building Shared Space, Multi-Tenant Houses
        Licensing and Violations.

The file has no request id. The stable key is the request's own fields (creation time to the
second, type, ward, postal prefix, intersection) plus an occurrence number for identical
rows, so a re-run of the same file gives the same ids. If the City re-orders exact duplicate
rows the ids of those duplicates swap, which changes nothing a measure reads.

Place: the file gives the ward ("Beaches-East York (19)") and a 3-character postal prefix,
never an address, so events have a ward but no neighbourhood and no coordinates. Who made
the request is not recorded (Pod 4 found the same), so "tenant-initiated" is not claimed.
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from collections import Counter

from ..ckan import toronto
from ..config import UNRESOLVED_SITE, ward_site_id
from ..events import anon_token, make_event, toronto_to_utc

SOURCE = "sr311_tenant"
MODALITY = "service_request"
PACKAGE = "311-service-requests-customer-initiated"
RESOURCE_PATTERN = r"^311 Service Requests 2026$"
OWNER = "pod4"
TYPES = {
    "Property Standards and Maintenance Violations": "propertystandards",
    "Adequate Heat": "heat",
    "Air Conditioning in a Rental Unit": "cooling",
    "Excessive Heat in a Rental Building Shared Space": "cooling",
    "Multi-Tenant Houses Licensing and Violations": "multitenant",
}


def extract(refresh: bool = False):
    c = toronto()
    return c.download(c.find_resource(PACKAGE, RESOURCE_PATTERN), refresh=refresh)


def read_rows(path):
    z = zipfile.ZipFile(path)
    name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
    with z.open(name) as fh:
        yield from csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig", errors="replace"))


def transform(rows):
    stats = Counter()
    seen = Counter()
    events = []
    for r in rows:
        stats["rows_read"] += 1
        kind = TYPES.get((r.get("Service Request Type") or "").strip())
        if not kind:
            continue
        stats[f"type_{kind}"] += 1
        created = (r.get("Creation Date") or "")[:19]
        m = re.search(r"\((\d{1,2})\)\s*$", r.get("Ward") or "")
        site = ward_site_id(m.group(1)) if m else UNRESOLVED_SITE
        if not m:
            stats["no_ward"] += 1
        fsa = (r.get("First 3 Chars of Postal Code") or "").strip().upper() or None
        base = "|".join([created, kind, r.get("Service Request Type", ""), site, fsa or "",
                         r.get("Intersection Street 1", ""), r.get("Intersection Street 2", "")])
        seen[base] += 1
        events.append(make_event(
            source=SOURCE, source_key=f"{base}|{seen[base]}", anon_id=anon_token("sr311", base, str(seen[base])),
            site_id=site, zone=None, event_time=toronto_to_utc(created.replace(" ", "T")),
            modality=MODALITY, text_input=kind,
            payload={"kind": kind, "status": (r.get("Status") or "").strip().lower() or None, "ownerpod": OWNER},
            geo_json={"postal_prefix": fsa, "ward_label": site if m else None,
                      "ward_code": f"{int(m.group(1)):02d}" if m else None,
                      "resolution": "ward_field" if m else "none"}))
    stats["events_built"] = len(events)
    return events, dict(stats)


def run(con, refresh: bool = False, limit: int | None = None) -> dict:
    from itertools import islice

    from ..db import remove_stale, upsert_events
    path = extract(refresh)
    rows = read_rows(path)
    if limit:
        rows = islice(rows, limit)
    events, stats = transform(rows)
    stats.update(upsert_events(con, events))
    if not limit:
        stats["removed_stale"] = remove_stale(con, SOURCE, (e["event_id"] for e in events))
    stats["file"] = path.name
    return stats
