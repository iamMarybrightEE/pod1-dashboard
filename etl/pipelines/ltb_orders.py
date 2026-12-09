"""LTB Order Catalogue -> events (Toronto rows only).

Source: Ontario Data Catalogue, package `ltb-order-catalogue`
        https://data.ontario.ca/dataset/ltb-order-catalogue
Grain:  one event per order document (Document ID).

Privacy: the published CSV contains tenant, landlord, agent, occupant and
co-op member names. Those columns are never copied out of the parsed row:
the reader keeps only the allowed columns by position, so names cannot reach
the events table. (validate's PII scan reads them separately, only to prove
that none were stored.) Unit numbers are stripped during address parsing. The PDF link is
not stored; `documentid` in the payload is enough to find the PDF later.
"""
from __future__ import annotations

import csv
from collections import Counter
from pathlib import Path

from ..ckan import ontario
from ..config import UNRESOLVED_SITE
from ..events import anon_token, make_event, toronto_to_utc
from ..geo import GeoResolver, fill_geo_json, is_toronto, parse_address

SOURCE = "ltb_orders"
MODALITY = "ltb_order"
PACKAGE = "ltb-order-catalogue"

# English header prefix -> our field. Only these columns are ever read.
ALLOWED = {
    "File Number": "file_number",
    "Applications": "applications",
    "Application Type": "category",
    "Rental Unit Address//": "address_alt",   # second, differently formatted copy
    "Complex Address": "address_complex",
    "Rental Unit Address/": "address",
    "Document Type": "doctype",
    "Order Date": "order_date",
    "Document ID": "document_id",
}
# Pod 1 decision (2026-11-19, after team review):
# Landlord applications to evict: L1 non-payment, L2 other grounds, L4 breach of a
# settlement. L3 is left out: it rests on the tenant's own notice or agreement to leave,
# a consensual ending rather than an eviction.
EVICTION_APPS = {"L1", "L2", "L4"}
# Unpaid money owed by a CURRENT tenant: L1 eviction for non-payment, L9 rent owed
# without eviction. L10 (money owed by a former tenant) is left out: it is placed at the
# unit the tenant already left. L4 is excluded: whether it concerns payment is only in the PDF.
RENT_OWED_APPS = {"L1", "L9"}
# Document types that are a first decision on a case. Review and Amended orders are a
# second document on a decided case, so rates count FIRST_DECISIONS only.
FIRST_DECISIONS = {"Order", "ExParte Order"}
# Project lead (2026-11-19): use 2026 data for now. Rows dated in other years are
# dropped and counted, so a publisher back-fill cannot silently change the scope.
ORDER_YEARS = {2026}


def _column_map(header: list[str]) -> dict[int, str]:
    out: dict[int, str] = {}
    for i, h in enumerate(header):
        h = h.lstrip("\ufeff")
        # Longest prefix first so "Rental Unit Address//" beats "Rental Unit Address/".
        for prefix in sorted(ALLOWED, key=len, reverse=True):
            if h.startswith(prefix):
                out[i] = ALLOWED[prefix]
                break
    missing = set(ALLOWED.values()) - set(out.values())
    if missing:
        raise ValueError(f"LTB CSV header changed, missing columns: {sorted(missing)}")
    return out


def read_rows(path: Path):
    """Yield dicts with ONLY the allowed columns (name cells are never copied out of the parsed row)."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        cmap = _column_map(next(reader))
        for raw in reader:
            # strip() keeps a stray byte-order mark inside a cell; remove it too.
            yield {field: raw[i].replace("\ufeff", "").strip()
                   for i, field in cmap.items() if i < len(raw)}


def extract(refresh: bool = False) -> list[Path]:
    client = ontario()
    pkg = client.package(PACKAGE)
    paths = []
    for res in pkg["resources"]:
        if (res.get("format") or "").upper() == "CSV":
            paths.append(client.download(res, refresh=refresh))
    if not paths:
        raise LookupError(f"no CSV resources in {PACKAGE}")
    return paths


def _first_usable_address(row: dict):
    """First address column that names a city or postal code.

    Rental Unit Address/, then the // copy, then Complex Address. Building-wide
    orders write "Multiple Rental Units" in the first two and give the building
    only in Complex Address.
    """
    for col in ("address", "address_alt", "address_complex"):
        a = parse_address(row.get(col))
        if a.postal or a.city:
            return a
    return None


def transform(rows, resolver: GeoResolver | None = None) -> tuple[list[dict], dict]:
    stats = Counter()
    kept: list[tuple[dict, object]] = []
    seen: set[str] = set()
    for row in rows:
        stats["rows_read"] += 1
        doc = row.get("document_id")
        if not doc:
            stats["dropped_no_document_id"] += 1
            continue
        if doc in seen:
            stats["dropped_duplicate_document_id"] += 1
            continue
        seen.add(doc)
        multiunit = (row.get("address") or "").upper().startswith("MULTIPLE RENTAL UNITS")
        addr = _first_usable_address(row)
        if addr is None:
            stats["dropped_no_address_cannot_place_in_province"] += 1
            continue
        if multiunit:
            # Building-wide orders (mostly L5, rent increase above the guideline):
            # the unit column says "Multiple Rental Units", the building is in Complex Address.
            stats["multiunit_order_building_address"] += 1
        row["multiunit"] = multiunit
        if not is_toronto(addr):
            stats["dropped_outside_toronto"] += 1
            continue
        if not row.get("order_date"):
            stats["dropped_no_order_date"] += 1
            continue
        if int(row["order_date"][:4]) not in ORDER_YEARS:
            stats["dropped_outside_order_years"] += 1
            continue
        if addr.unit_present:
            stats["unit_number_stripped"] += 1
        kept.append((row, addr))

    geos = fill_geo_json((a for _, a in kept), resolver)
    events = []
    for (row, _addr), geo in zip(kept, geos):
        apps = [a.strip().upper() for a in row["applications"].split(";") if a.strip()]
        stats[f"geo_{geo['resolution']}"] += 1
        events.append(make_event(
            source=SOURCE,
            source_key=row["document_id"],
            anon_id=anon_token("ltb_file", row["file_number"]),
            site_id=geo["ward_label"] or UNRESOLVED_SITE,
            event_time=toronto_to_utc(row["order_date"]),
            zone=geo["neighbourhood_code"],
            modality=MODALITY,
            text_input=";".join(apps) or None,
            payload={
                "applications": apps,
                "category": row.get("category") or None,
                "doctype": row.get("doctype") or None,
                "nonpayment": "L1" in apps,
                "rentowed": bool(RENT_OWED_APPS & set(apps)),
                "eviction": bool(EVICTION_APPS & set(apps)),
                "multiunit": row["multiunit"],
                "documentid": row["document_id"],
            },
            geo_json=geo,
        ))
    stats["events_built"] = len(events)
    return events, dict(stats)


def run(con, refresh: bool = False, limit: int | None = None) -> dict:
    from itertools import islice

    from ..db import remove_stale, upsert_events

    paths = extract(refresh)
    rows = (r for p in paths for r in read_rows(p))
    if limit:
        rows = islice(rows, limit)
    events, stats = transform(rows, GeoResolver())
    stats.update(upsert_events(con, events))
    if not limit:  # only a full run knows which events the source no longer has
        stats["removed_stale"] = remove_stale(con, SOURCE, (e["event_id"] for e in events))
    stats["files"] = [p.name for p in paths]
    return stats
