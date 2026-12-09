"""Daily Shelter & Overnight Service Occupancy -> events (Big Picture context; owned by Pod 2).

Source: Toronto Open Data, package `daily-shelter-overnight-service-occupancy-capacity`,
        resource "Daily shelter overnight occupancy" (current year, CSV).
Grain:  one event per date x sector x capacity type, Toronto-wide - the analytical grain of
        Pod 2's modelling contract (docs/modelling_contract.txt in Pod 2's repository):
        occupied = OCCUPIED_BEDS for bed-based programs and OCCUPIED_ROOMS for room-based;
        capacity = CAPACITY_ACTUAL_BED / CAPACITY_ACTUAL_ROOM; the rate is
        sum(occupied) / sum(capacity), never a mean of program rates.

Pod 1 uses it only as city-wide context for its eviction counts (do eviction orders and
shelter demand move together?). Refugee programs (PROGRAM_AREA "Temporary Refugee Response")
are counted separately, because the partner pointed to refugee arrivals as a driver of
shelter demand.
"""
from __future__ import annotations

import csv
from collections import Counter, defaultdict

from ..ckan import toronto
from ..events import anon_token, make_event, toronto_to_utc

SOURCE = "shelter_occupancy"
MODALITY = "shelter_day"
PACKAGE = "daily-shelter-overnight-service-occupancy-capacity"
RESOURCE_PATTERN = r"^Daily shelter overnight occupancy$"
OWNER = "pod2"
SITE = "toronto"   # Toronto-wide (same idea as Pod 3's "citywide")


def extract(refresh: bool = False):
    c = toronto()
    return c.download(c.find_resource(PACKAGE, RESOURCE_PATTERN), refresh=refresh)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def transform(rows):
    stats = Counter()
    agg = defaultdict(lambda: {"occupied": 0.0, "capacity": 0.0, "programs": 0, "refugee": 0.0, "invalid": 0})
    for r in rows:
        stats["rows_read"] += 1
        date = (r.get("OCCUPANCY_DATE") or "")[:10]
        rooms = "Room" in (r.get("CAPACITY_TYPE") or "")
        occ = _num(r.get("OCCUPIED_ROOMS" if rooms else "OCCUPIED_BEDS"))
        cap = _num(r.get("CAPACITY_ACTUAL_ROOM" if rooms else "CAPACITY_ACTUAL_BED"))
        key = (date, (r.get("SECTOR") or "unknown").strip().lower(), "rooms" if rooms else "beds")
        a = agg[key]
        if occ is None or cap is None:
            a["invalid"] += 1
            stats["program_rows_invalid"] += 1
            continue
        a["occupied"] += occ
        a["capacity"] += cap
        a["programs"] += 1
        if "Refugee" in (r.get("PROGRAM_AREA") or ""):
            a["refugee"] += occ
    events = []
    for (date, sector, unit), a in sorted(agg.items()):
        if not date:
            continue
        events.append(make_event(
            source=SOURCE, source_key=f"{date}:{sector}:{unit}", anon_id=anon_token("shelter", sector, unit),
            site_id=SITE, zone=None, event_time=toronto_to_utc(date), modality=MODALITY,
            text_input=sector,
            payload={"sector": sector, "unit": unit, "occupied": a["occupied"], "capacity": a["capacity"],
                     "rate": round(a["occupied"] / a["capacity"], 4) if a["capacity"] else None,
                     "refugee": a["refugee"], "programs": a["programs"], "invalid": a["invalid"],
                     "ownerpod": OWNER},
            geo_json=None))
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
