"""Validation checks on the events table, per source.

These produce the numbers for the report: row counts, place resolution,
time span, suppressed values, and a PII scan proving no names were stored.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter

from .config import UNRESOLVED_SITE


def summarize(con: sqlite3.Connection, source: str) -> dict:
    q = lambda sql, *a: con.execute(sql, (source, *a)).fetchall()  # noqa: E731
    total = q("SELECT COUNT(*) FROM events WHERE source=?")[0][0]
    if not total:
        return {"source": source, "events": 0}
    span = q("SELECT MIN(event_time), MAX(event_time) FROM events WHERE source=?")[0]
    unresolved = q("SELECT COUNT(*) FROM events WHERE source=? AND site_id=?", UNRESOLVED_SITE)[0][0]
    res = Counter(dict(q(
        "SELECT json_extract(geo_json,'$.resolution'), COUNT(*) FROM events "
        "WHERE source=? GROUP BY 1")))
    bad_pairs = q(
        "SELECT COUNT(*) FROM events WHERE source=? AND "
        "((json_extract(geo_json,'$.longitude') IS NULL) != (json_extract(geo_json,'$.latitude') IS NULL))"
    )[0][0]
    bad_time = q("SELECT COUNT(*) FROM events WHERE source=? AND event_time NOT GLOB "
                 "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'")[0][0]
    sites = dict(q("SELECT site_id, COUNT(*) FROM events WHERE source=? GROUP BY 1 ORDER BY 1"))
    months = dict(q("SELECT substr(event_time,1,7), COUNT(*) FROM events WHERE source=? GROUP BY 1 ORDER BY 1"))
    return {
        "source": source,
        "events": total,
        "event_time_min": span[0],
        "event_time_max": span[1],
        "events_by_month_utc": months,
        "site_resolved_pct": round(100 * (total - unresolved) / total, 1),
        "site_unresolved": unresolved,
        "geo_resolution": dict(res),
        "distinct_sites": len(sites),
        "events_by_site": sites,
        "coordinate_pair_violations": bad_pairs,
        "bad_event_time_format": bad_time,
        "full_postal_codes_stored": _full_postal_codes(con, source),
        # A stored street must not contain a digit: digits there are unit numbers.
        "streets_with_digits": q("SELECT COUNT(*) FROM events WHERE source=? AND "
                                 "json_extract(geo_json,'$.street') GLOB '*[0-9]*'")[0][0],
        "streets_not_in_city_list": _streets_not_in_city_list(con, source),
    }


# Columns holding hashes or UUIDs: hex text can look like a postal code by chance.
_HASH_COLUMNS = {"event_id", "anon_id", "privacy_token"}


def _full_postal_codes(con: sqlite3.Connection, source: str) -> int:
    """Events whose stored text contains a full postal code (must be 0: only the
    3-character prefix may be kept).

    Every text column except hashes is scanned, with no word boundaries, so
    "M5H-0A0", "m5h 0a0" and codes run into other text ("101M5H0A0") are found.
    """
    import re
    pat = re.compile(r"[A-Z]\d[A-Z][\s-]?\d[A-Z]\d", re.I)
    cols = [r[1] for r in con.execute("PRAGMA table_info(events)") if r[1] not in _HASH_COLUMNS]
    sql = f"SELECT {', '.join(cols)} FROM events WHERE source=?"
    return sum(1 for row in con.execute(sql, (source,))
               if pat.search(" ".join(str(x) for x in row if x is not None)))


def _streets_not_in_city_list(con: sqlite3.Connection, source: str) -> int | None:
    """Stored streets that are not a City street name (must be 0: anything else is
    free text, which could carry a unit word or a name)."""
    from .geo import ADDRESS_INDEX
    if not ADDRESS_INDEX.exists():
        return None
    with sqlite3.connect(ADDRESS_INDEX) as idx:
        streets = {s for (s,) in idx.execute("SELECT DISTINCT street FROM addr")}
    return sum(1 for (s,) in con.execute(
        "SELECT json_extract(geo_json,'$.street') FROM events WHERE source=? "
        "AND json_extract(geo_json,'$.street') IS NOT NULL", (source,)) if s not in streets)


def ward_consistency(con: sqlite3.Connection, source: str) -> dict:
    """Cross-check: the ward taken from the City address list should equal the
    ward polygon that contains the stored coordinates."""
    from .geo import GeoResolver

    resolver = GeoResolver()
    checked = agree = 0
    disagree: Counter = Counter()
    for site_id, geo in con.execute(
            "SELECT site_id, geo_json FROM events WHERE source=? "
            "AND json_extract(geo_json,'$.longitude') IS NOT NULL", (source,)):
        g = json.loads(geo)
        poly = resolver.from_point(g["longitude"], g["latitude"]).get("ward_label")
        checked += 1
        if poly == site_id:
            agree += 1
        else:
            disagree[f"{site_id}->{poly}"] += 1
    return {"events_with_coordinates": checked, "ward_agrees_with_polygon": agree,
            "agreement_pct": round(100 * agree / checked, 2) if checked else None,
            "disagreements": dict(disagree.most_common(10))}


def ltb_municipality_agreement(raw_paths) -> dict:
    """Independent check of address matching: when the LTB address names a former
    municipality (Scarborough, Etobicoke, ...), the matched City address point
    should be in that same former municipality."""
    from .geo import ADDRESS_INDEX, _CITY_TO_MUNI, is_toronto, parse_address
    from .pipelines.ltb_orders import read_rows

    idx = sqlite3.connect(ADDRESS_INDEX)
    c: Counter = Counter()
    seen: set[str] = set()
    for path in raw_paths:
        for r in read_rows(path):
            a = parse_address(r.get("address") or r.get("address_alt") or r.get("address_complex"))
            if r.get("document_id") in seen or not is_toronto(a) or not a.key:
                continue
            seen.add(r["document_id"])
            if a.city not in _CITY_TO_MUNI:
                continue
            munis = {m for (m,) in idx.execute("SELECT muni FROM addr WHERE key=?", (a.key,))}
            if not munis:
                continue
            c["checked"] += 1
            c["agree" if _CITY_TO_MUNI[a.city] in munis else "disagree"] += 1
    c["agreement_pct"] = round(100 * c["agree"] / c["checked"], 2) if c["checked"] else None
    return dict(c)


def ltb_spotcheck_sheet(con: sqlite3.Connection, raw_paths, n: int = 20, seed: int = 7):
    """Write a CSV of n random placed orders for a person to verify on a map.

    Saved under data/ (git-ignored). Building address only: no unit, no names.
    """
    import csv
    import random

    from .config import DATA_DIR
    from .pipelines.ltb_orders import _first_usable_address, read_rows

    out = DATA_DIR / "spotcheck" / "ltb_address_spotcheck.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        with open(out, encoding="utf-8") as fh:
            if any(r.get("correct_building_Y_N") for r in csv.DictReader(fh)):
                return out  # already checked by a person: keep the results (delete the file to resample)
    rows = con.execute(
        "SELECT json_extract(payload,'$.documentid'), site_id, geo_json FROM events "
        "WHERE source='ltb_orders' AND json_extract(geo_json,'$.longitude') IS NOT NULL "
        "ORDER BY event_id").fetchall()
    if not rows:
        return None
    pick = {d: (s, json.loads(g)) for d, s, g in random.Random(seed).sample(rows, min(n, len(rows)))}
    found = []
    for path in raw_paths:
        for r in read_rows(path):
            if r["document_id"] in pick:
                # Same address column the pipeline used (building-wide orders give the
                # building only in Complex Address).
                a = _first_usable_address(r)
                site, g = pick.pop(r["document_id"])
                found.append({
                    "document_id": r["document_id"],
                    "building_address": f"{a.number} {a.street}, {a.city}",
                    "postal_prefix": a.postal_prefix,
                    "matched_ward": f"{site} {g['ward_name']}",
                    "matched_neighbourhood": f"{g['neighbourhood_code']} {g['neighbourhood_name']}",
                    "map_link": f"https://www.openstreetmap.org/?mlat={g['latitude']:.6f}"
                                f"&mlon={g['longitude']:.6f}#map=18/{g['latitude']:.6f}/{g['longitude']:.6f}",
                    "correct_building_Y_N": "",
                    "notes": "",
                })
    if not found:
        return None
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(found[0]))
        w.writeheader()
        w.writerows(found)
    return out


PLACE_FIELDS = {"street", "neighbourhood_name", "ward_name"}

# Every other text field has a fixed vocabulary. A value outside it is reported,
# whatever it contains: this also catches a short name or a lone surname, which the
# name-part comparison below can miss.
import re as _re  # noqa: E402

_ALLOWED_TEXT = {
    "applications": _re.compile(r"[A-Z]\d{1,2}"),
    "text_input": _re.compile(r"[A-Z]\d{1,2}(;[A-Z]\d{1,2})*"),
    "category": _re.compile(r"[LTC]"),
    "doctype": _re.compile(r"(ExParte |Review |Amended )?Order"),
    "documentid": _re.compile(r"DOC-\d+"),
    "postal_prefix": _re.compile(r"[A-Z]\d[A-Z]"),
    "resolution": _re.compile(r"address_point|ambiguous_address|postal_prefix|unresolved|neighbourhood"),
    "neighbourhood_code": _re.compile(r"\d{3}"),
    "ward_code": _re.compile(r"\d{2}"),
    "ward_label": _re.compile(r"ward_\d{2}"),
}


def _word_runs(text: str, max_words: int = 6) -> set[str]:
    """Every run of 1..max_words consecutive words, so a name inside a longer value is found."""
    w = text.upper().split()
    return {" ".join(w[a:b]) for a in range(len(w)) for b in range(a + 1, min(len(w), a + max_words) + 1)}


def pii_scan_ltb(con: sqlite3.Connection, raw_paths) -> dict:
    """Load LTB name columns in memory ONLY to prove none appear in stored events.

    Every text value of every event (text_input, payload, geo_json) is split into
    runs of consecutive words, and each run is compared with every name part in the
    source. A match inside a public place-name field (a City street name, or a
    neighbourhood or ward name, e.g. "JOHN PERKINS" in John Perkins Bull Dr) is counted
    separately as a coincidence; any other match is a leak, including a match in a
    "street" that is not in the City address list. Separately, every non-place text
    value must fit its field's fixed vocabulary (_ALLOWED_TEXT). Returns counts; never
    returns a name.
    """
    import csv

    name_prefixes = ("Landlord Name", "Landlord Agent Name", "Tenant Name", "Former Tenant Name",
                     "Sub-Tenant Name", "Occupant Names", "Co-op Member Name", "Co-op Name")
    names: set[str] = set()
    for path in raw_paths:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader)
            idx = [i for i, h in enumerate(header) if h.startswith(name_prefixes)]
            for row in reader:
                for i in idx:
                    if i < len(row):
                        for part in row[i].split(","):
                            part = " ".join(part.strip().upper().split())
                            if len(part) >= 4:
                                names.add(part)
    from .geo import ADDRESS_INDEX
    city_streets: set[str] = set()
    if ADDRESS_INDEX.exists():
        with sqlite3.connect(ADDRESS_INDEX) as idx:
            city_streets = {s for (s,) in idx.execute("SELECT DISTINCT street FROM addr")}
    leaks = coincidences = scanned = off_vocabulary = 0
    for text_input, payload, geo in con.execute(
            "SELECT text_input, payload, geo_json FROM events WHERE source='ltb_orders'"):
        scanned += 1
        fields: dict[str, list[str]] = {"text_input": [text_input or ""]}
        for blob in (payload, geo):
            if blob:
                # Text values only: booleans/numbers are not names (one source
                # name cell literally contains "True").
                for k, v in json.loads(blob).items():
                    fields.setdefault(k, []).extend(
                        x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str))
        leak = place = odd = False
        for k, vals in fields.items():
            if k in _ALLOWED_TEXT:
                odd |= any(not _ALLOWED_TEXT[k].fullmatch(v) for v in vals if v)
            elif k not in PLACE_FIELDS:
                odd |= any(bool(v) for v in vals)  # a text field nobody declared
            if any(_word_runs(v) & names for v in vals):
                real_place = k in PLACE_FIELDS and (k != "street" or all(v in city_streets for v in vals))
                if real_place:
                    place = True
                else:
                    leak = True
        leaks += leak
        coincidences += place and not leak
        off_vocabulary += odd
    return {"names_checked": len(names), "events_scanned": scanned,
            "events_containing_a_name": leaks,
            "events_where_a_place_name_equals_a_name": coincidences,
            "events_with_unexpected_text": off_vocabulary}
