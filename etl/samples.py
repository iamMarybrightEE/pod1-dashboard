"""One real source row and the event it became, for report section 4.

LTB name columns are printed as [REDACTED] so the report itself never
contains personal names.
"""
from __future__ import annotations

import csv
import json
import re

from .events import event_id

REDACT_PREFIXES = ("Landlord Name", "Landlord Agent Name", "Tenant Name", "Former Tenant Name",
                   "Sub-Tenant Name", "Occupant Names", "Co-op Member Name", "Co-op Name",
                   "ContentDownload URL")
ADDRESS_PREFIXES = ("Rental Unit Address", "Complex Address")
_POSTAL_ANY = re.compile(r"[A-Z]\d[A-Z][\s-]?\d[A-Z]\d", re.I)


def mask_address(v: str) -> str:
    """Unit numbers and full postal codes are PII under the brief: mask them in reports too.

    The address is rebuilt from its parsed parts (house number, street, city, postal
    prefix) rather than masked piece by piece, so a unit in any position ("UNIT 12"
    after the street, "Upper Unit," before it) and a postal code in any spelling are
    left out. Text that cannot be parsed is withheld entirely.
    """
    from .geo import parse_address

    a = parse_address(v)
    if not a.number or not a.street:
        return "[address withheld]"
    city = _POSTAL_ANY.sub("", a.city or "")
    city = re.sub(r"\s+(ON|ONTARIO)$", "", city.strip(), flags=re.I).strip()
    out = ("[unit]-" if a.unit_present else "") + f"{a.number} {a.street}"
    if city:
        out += f", {city}"
    if a.postal_prefix:
        out += f", ON {a.postal_prefix} ***"
    return out


def _show(h: str, v: str) -> str:
    if h.startswith(REDACT_PREFIXES) and v:
        return "[REDACTED]"
    if h.startswith(ADDRESS_PREFIXES) and v:
        return mask_address(v)
    return v


def _event(con, eid):
    r = con.execute("SELECT * FROM events WHERE event_id=?", (eid,)).fetchone()
    d = dict(r)
    for k in ("payload", "geo_json", "consent_scope"):
        d[k] = json.loads(d[k]) if d[k] else None
    d.pop("ingested_at", None)
    return d


def sample(con, source: str) -> dict:
    if source == "ltb_orders":
        from .pipelines.ltb_orders import extract
        # The first L1-only Toronto order (by date) that was placed at a City address point.
        eid_row = con.execute(
            "SELECT json_extract(payload,'$.documentid') FROM events WHERE source='ltb_orders' "
            "AND json_extract(geo_json,'$.resolution')='address_point' "
            "AND text_input='L1' ORDER BY event_time, event_id LIMIT 1").fetchone()
        doc = eid_row[0]
        for path in extract():
            with open(path, encoding="utf-8-sig", newline="") as fh:
                reader = csv.reader(fh)
                header = [h.split("/")[0] for h in next(reader)]
                for row in reader:
                    if doc in row:
                        src = {h: _show(h, v) for h, v in zip(header, row)}
                        return {"source_row": src,
                                "event": _event(con, event_id("ltb_orders", doc))}
        raise LookupError(doc)

    if source == "neighbourhood_profiles":
        from .pipelines.neighbourhood_profiles import VARIABLES, extract, locate_rows, read_sheet
        rows = read_sheet(extract())
        idx = locate_rows([r[0] for r in rows])
        col = 1
        src = {str(rows[i][0]).strip(): rows[i][col] for i in (0, 1, 2)}
        src.update({str(rows[r][0]).strip() + f"  [row {r + 1}]": rows[r][col] for r in idx.values()})
        code = f"{int(float(rows[1][col])):03d}"
        return {"source_row": src,
                "event": _event(con, event_id("neighbourhood_profiles", f"2021:{code}"))}
    raise KeyError(source)
