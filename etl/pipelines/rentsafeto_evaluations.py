"""RentSafeTO Apartment Building Evaluations -> events (Big Picture context; owned by Pods 3 and 4).

Source: Toronto Open Data, package `apartment-building-evaluation`, resource
        "Apartment Building Evaluations 2023 - current" (CSV).
Grain:  one event per building evaluation (RSN + evaluation date).

Pod 1 reads this dataset only to put its LTB orders in context (the brief's "Big Picture":
cross-referencing other pods' events). Pods 3 and 4 own it; the mapping follows the shared
schema so their events and these agree. The building address is resolved with
fill_geo_json against the same City address points as the LTB orders, so an LTB order and
a RentSafeTO building at the same address get identical coordinates: that pair is the join
key used in analysis/big_picture.py (no fuzzy matching).
"""
from __future__ import annotations

import csv
from collections import Counter

from ..ckan import toronto
from ..config import UNRESOLVED_SITE
from ..events import anon_token, make_event, toronto_to_utc
from ..geo import GeoResolver, fill_geo_json, parse_address

SOURCE = "rentsafeto_evaluations"
MODALITY = "building_evaluation"
PACKAGE = "apartment-building-evaluation"
RESOURCE_PATTERN = r"^Apartment Building Evaluations 2023 - current$"
OWNER = "pod3,pod4"


def extract(refresh: bool = False):
    c = toronto()
    return c.download(c.find_resource(PACKAGE, RESOURCE_PATTERN + "|2023 - current.csv"), refresh=refresh)


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def transform(rows, resolver=None):
    stats = Counter()
    kept = []
    for r in rows:
        stats["rows_read"] += 1
        date = (r.get("EVALUATION COMPLETED ON") or "")[:10]
        if not r.get("RSN") or not date:
            stats["dropped_no_rsn_or_date"] += 1
            continue
        addr = parse_address(f"{r['SITE ADDRESS']}, TORONTO ON")
        kept.append((r, date, addr))
    geos = fill_geo_json((a for _, _, a in kept), resolver)
    events = []
    for (r, date, _), geo in zip(kept, geos):
        if geo.get("longitude") is None and r.get("LONGITUDE") and r.get("LATITUDE"):
            # Address not in the City index: fall back to the publisher's own point.
            geo = {**geo, **(resolver or GeoResolver()).from_point(float(r["LONGITUDE"]), float(r["LATITUDE"])),
                   "resolution": "publisher_point"}
        stats[f"geo_{geo.get('resolution')}"] += 1
        events.append(make_event(
            source=SOURCE, source_key=f"{r['RSN']}:{date}", anon_id=anon_token("rsn", r["RSN"]),
            site_id=geo.get("ward_label") or UNRESOLVED_SITE, zone=geo.get("neighbourhood_code"),
            event_time=toronto_to_utc(date), modality=MODALITY,
            text_input=(r.get("PROPERTY TYPE") or "").strip().lower() or None,
            payload={"rsn": r["RSN"], "score": _int(r.get("CURRENT BUILDING EVAL SCORE")),
                     "units": _int(r.get("CONFIRMED UNITS")), "storeys": _int(r.get("CONFIRMED STOREYS")),
                     "yearbuilt": _int(r.get("YEAR BUILT")),
                     "propertytype": (r.get("PROPERTY TYPE") or "").strip().lower() or None,
                     "ownerpod": OWNER},
            geo_json=geo))
    stats["events_built"] = len(events)
    return events, dict(stats)


def run(con, refresh: bool = False, limit: int | None = None) -> dict:
    from ..db import remove_stale, upsert_events
    path = extract(refresh)
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if limit:
        rows = rows[:limit]
    events, stats = transform(rows, GeoResolver())
    stats.update(upsert_events(con, events))
    if not limit:
        stats["removed_stale"] = remove_stale(con, SOURCE, (e["event_id"] for e in events))
    stats["file"] = path.name
    return stats
