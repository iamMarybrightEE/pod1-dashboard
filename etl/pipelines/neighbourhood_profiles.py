"""Neighbourhood Profiles (2021 Census, 158-neighbourhood model) -> events.

Source: City of Toronto Open Data, package `neighbourhood-profiles`,
        resource `neighbourhood-profiles-2021-158-model` (XLSX).
Grain:  one event per neighbourhood (158 events), dated Census day 2021-05-11.

The workbook is wide (rows = census characteristics, columns = neighbourhoods)
and many row labels repeat (e.g. "65 years and over" appears several times),
so each variable is located by an anchor row plus the label that follows it.
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path

from ..ckan import toronto
from ..config import UNRESOLVED_SITE
from ..events import anon_token, make_event, toronto_to_utc
from ..geo import GeoResolver, neighbourhood_code

SOURCE = "neighbourhood_profiles"
MODALITY = "census_profile"
PACKAGE = "neighbourhood-profiles"
RESOURCE_PATTERN = r"2021-158-model"
CENSUS_DAY = date(2021, 5, 11)
SUPPRESSED_MARKERS = {"...", "x", "X", "F", ".."}

# payload field -> (anchor label prefix or None, target label prefix)
# The target is the first row at/after the anchor whose stripped label starts
# with the target text. Anchor None = search from the top of the sheet.
VARIABLES: dict[str, tuple[str | None, str]] = {
    "population":       (None, "Total - Age groups of the population"),
    "seniors":          ("Total - Age groups of the population", "65 years and over"),
    "households":       (None, "Total - Private households by tenure"),
    "owners":           ("Total - Private households by tenure", "Owner"),
    "renters":          ("Total - Private households by tenure", "Renter"),
    "medianincome":     (None, "Median total income of household in 2020"),
    "lowincome":        (None, "Prevalence of low income based on the Low-income measure, after tax (LIM-AT) (%)"),
    "loneparent":       (None, "One-parent-family households"),
    "subsidized":       ("Total - Tenant households in non-farm", "% of tenant households in subsidized housing"),
    "rentburden":       ("Total - Tenant households in non-farm", "% of tenant households spending 30% or more"),
    "renterneed":       ("Total - Tenant households in non-farm", "% in core housing need"),
    "recentimmigrants": ("Total - Immigrant status and period of immigration", "2016 to 2021"),
    "visibleminority":  ("Total - Visible minority", "Total visible minority population"),
    "unemployment":     (None, "Unemployment rate"),
    # Added 2026-11-29 (partner feedback: test more profile breakdowns against the LTB
    # events). All counts except rentcost, which is a median like medianincome.
    "young":            ("Total - Age groups of the population", "20 to 24 years"),
    "dwellings":        (None, "Total - Occupied private dwellings by structural type"),
    "highrise":         ("Total - Occupied private dwellings by structural type", "Apartment in a building that has five or more storeys"),
    "oneperson":        ("Total - Private households by household size", "One-person households"),
    "crowded":          ("Total - Private households by housing suitability", "Not suitable"),
    "oldbuild":         ("Total - Occupied private dwellings by period of construction", "1960 or before"),
    "midbuild":         ("Total - Occupied private dwellings by period of construction", "1961 to 1980"),
    "repairs":          ("Total - Occupied private dwellings by dwelling condition", "Major repairs needed"),
    "rentcost":         (None, "Median monthly shelter costs for rented dwellings"),
    "nolanguage":       ("Total - Knowledge of official languages", "Neither English nor French"),
    "indigenous":       ("Total - Indigenous identity", "Indigenous identity"),
    "nonpermanent":     ("Total - Immigrant status and period of immigration", "Non-permanent residents"),
    "refugees":         ("Total - Admission category and applicant type", "Refugees"),
    "black":            ("Total - Visible minority", "Black"),
    "nodegree":         ("Total - Highest certificate, diploma or degree for the population aged 15", "No certificate, diploma or degree"),
}


def extract(refresh: bool = False) -> Path:
    client = toronto()
    res = client.find_resource(PACKAGE, RESOURCE_PATTERN)
    return client.download(res, refresh=refresh)


def locate_rows(labels: list[str]) -> dict[str, int]:
    clean = [str(l or "").strip() for l in labels]
    out = {}
    for field, (anchor, target) in VARIABLES.items():
        start = 0
        if anchor:
            start = next((i for i, l in enumerate(clean) if l.startswith(anchor)), None)
            if start is None:
                raise ValueError(f"{field}: anchor {anchor!r} not found")
        idx = next((i for i in range(start, len(clean)) if clean[i].startswith(target)), None)
        if idx is None:
            raise ValueError(f"{field}: label {target!r} not found after {anchor!r}")
        out[field] = idx
    return out


def read_sheet(path: Path) -> list[tuple]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["hd2021_census_profile"] if "hd2021_census_profile" in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    return rows


def _number(v):
    if v is None:
        return None, False
    if isinstance(v, (int, float)):
        return v, False
    s = str(v).strip()
    if s in SUPPRESSED_MARKERS:
        return None, True
    try:
        f = float(s.replace(",", ""))
        return (int(f) if f.is_integer() else f), False
    except ValueError:
        return None, True


def transform(rows: list[tuple], resolver: GeoResolver | None = None) -> tuple[list[dict], dict]:
    labels = [r[0] for r in rows]
    name_row = next(r for r in rows if str(r[0]).strip() == "Neighbourhood Name")
    num_row = next(r for r in rows if str(r[0]).strip() == "Neighbourhood Number")
    tsns_row = next((r for r in rows if str(r[0]).strip().startswith("TSNS")), None)
    idx = locate_rows(labels)
    stats = Counter()
    event_time = toronto_to_utc(CENSUS_DAY)
    events = []
    for col in range(1, len(num_row)):
        if num_row[col] in (None, ""):
            continue
        code = neighbourhood_code(num_row[col])
        name = str(name_row[col]).strip()
        payload, suppressed = {}, []
        for field, r in idx.items():
            val, hidden = _number(rows[r][col])
            payload[field] = val
            if hidden:
                suppressed.append(field)
                stats["values_suppressed"] += 1
        payload["suppressed"] = suppressed
        ward = resolver.ward_for_neighbourhood(code) if resolver else None
        if ward is None:
            stats["neighbourhood_without_ward"] += 1
        geo = {
            "street": None, "postal_prefix": None,
            "neighbourhood_code": code, "neighbourhood_name": name,
            "ward_code": f"{int(ward[0]):02d}" if ward else None,
            "ward_name": ward[1] if ward else None,
            "ward_label": f"ward_{int(ward[0]):02d}" if ward else None,
            "longitude": None, "latitude": None,
            "resolution": "neighbourhood",
        }
        events.append(make_event(
            source=SOURCE,
            source_key=f"2021:{code}",
            anon_id=anon_token("neighbourhood", code),
            site_id=geo["ward_label"] or UNRESOLVED_SITE,
            zone=code,
            event_time=event_time,
            modality=MODALITY,
            text_input=str(tsns_row[col]).strip() if tsns_row and tsns_row[col] else None,
            payload=payload,
            geo_json=geo,
        ))
    stats["neighbourhoods"] = len(events)
    stats["variables"] = len(VARIABLES)
    return events, dict(stats)


def run(con, refresh: bool = False, limit: int | None = None) -> dict:
    from ..db import remove_stale, upsert_events

    path = extract(refresh)
    events, stats = transform(read_sheet(path), GeoResolver())
    if limit:
        events = events[:limit]
    stats.update(upsert_events(con, events))
    if not limit:  # only a full run knows which events the source no longer has
        stats["removed_stale"] = remove_stale(con, SOURCE, (e["event_id"] for e in events))
    stats["file"] = path.name
    return stats
