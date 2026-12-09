"""Offline geographic resolution: address / point -> ward + neighbourhood.

Nothing here calls a live geocoder. Reference data is downloaded once with
`python -m etl.run geo-setup` and then reused for every batch:

* City Wards (25-ward model) polygons
* Neighbourhoods (158 model) polygons
* Address Points (Toronto One Address Repository), indexed into SQLite

`fill_geo_json` resolves a whole batch at once and caches repeated addresses,
as required by the KinesisIQ ETL guidelines.
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .config import REFERENCE_DIR, ward_site_id

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

WARDS_FILE = REFERENCE_DIR / "wards_4326.geojson"
NBHD_FILE = REFERENCE_DIR / "neighbourhoods_158_4326.geojson"
ADDRESS_INDEX = REFERENCE_DIR / "address_index.sqlite"

# --------------------------------------------------------------------------
# Address normalization
# --------------------------------------------------------------------------
_SUFFIX = {
    "STREET": "ST", "STR": "ST", "AVENUE": "AVE", "AV": "AVE", "ROAD": "RD",
    "DRIVE": "DR", "BOULEVARD": "BLVD", "BLV": "BLVD", "CRESCENT": "CRES",
    "CRESENT": "CRES", "CR": "CRES", "COURT": "CRT", "CT": "CRT", "PLACE": "PL",
    # Circle / circuit / parkway follow the City Address Points spelling (CRCL, CRCT, PKWY).
    "SQUARE": "SQ", "TERRACE": "TERR", "TER": "TERR", "CIRCLE": "CRCL", "CIR": "CRCL",
    "CIRCUIT": "CRCT", "CIRCT": "CRCT", "GARDENS": "GDNS", "GARDEN": "GDNS", "HEIGHTS": "HTS",
    "PARKWAY": "PKWY", "PKY": "PKWY", "TRAIL": "TRL", "LANE": "LANE", "LN": "LANE",
    "GROVE": "GRV", "GR": "GRV", "HIGHWAY": "HWY", "PATHWAY": "PTWY", "PTWAY": "PTWY",
    "WAY": "WAY", "GATE": "GT", "PARK": "PK", "EXPRESSWAY": "EXPY",
    "QUAY": "QUAY", "MEWS": "MEWS", "WOODS": "WDS", "VIEW": "VIEW",
}
_DIRECTION = {"EAST": "E", "WEST": "W", "NORTH": "N", "SOUTH": "S"}

# LTB city text -> Address Points MUNICIPALITY_NAME (former municipality).
# "TORONTO" is used for the whole amalgamated city, so it does not narrow.
_CITY_TO_MUNI = {
    "ETOBICOKE": "Etobicoke", "NORTH YORK": "North York", "NORTHYORK": "North York",
    "SCARBOROUGH": "Scarborough", "YORK": "York", "EAST YORK": "East York",
}
TORONTO_CITY_NAMES = {"TORONTO", *_CITY_TO_MUNI}

_UNIT_WORD = re.compile(r"\s(?:UNIT|APT|APARTMENT|SUITE|BSMT|BASEMENT|FLOOR|FLR|ROOM|RM)\b|\s?#")
_POSTAL = re.compile(r"\b([A-Z]\d[A-Z])[\s-]?(\d[A-Z]\d)\b")


# Bump when normalize_street changes: the address index stores normalized streets,
# so it must be rebuilt (python -m etl.run geo-setup) for the two sides to agree.
INDEX_VERSION = "2"


def normalize_street(street: str) -> str:
    # Apostrophes are deleted, not spaced: the City writes "QUEEN'S PARK CRES",
    # landlords often "QUEENS PARK CRES"; both become QUEENS.
    s = re.sub(r"['’]", "", street.upper())
    s = re.sub(r"[.,]", " ", s)
    toks = [t for t in s.split() if t]
    # D'ARCY / O'CONNOR / L'AMOREAUX typed with a space ("D ARCY ST") -> DARCY.
    if len(toks) > 2 and toks[0] in ("D", "L", "O"):
        toks = [toks[0] + toks[1], *toks[2:]]
    # Street text typed twice ("BAY ST BAY ST") -> once.
    half = len(toks) // 2
    if len(toks) % 2 == 0 and half and toks[:half] == toks[half:]:
        toks = toks[:half]
    # "LAKESHORE BLVD/DR" -> City "LAKE SHORE"; LAKESHORE AVE (Toronto Island) is one word.
    if len(toks) > 1 and toks[0] == "LAKESHORE" and toks[1] in ("BLVD", "BOULEVARD", "DR", "DRIVE"):
        toks = ["LAKE", "SHORE", *toks[1:]]
    out = []
    for i, t in enumerate(toks):
        if t == "SAINT" and i == 0 and len(toks) > 1:
            out.append("ST")  # City writes "ST CLARENS AVE", landlords often "SAINT CLARENS AVE"
        elif t in _DIRECTION and i == len(toks) - 1:
            out.append(_DIRECTION[t])
        elif t in _SUFFIX and i >= 1:
            out.append(_SUFFIX[t])
        else:
            out.append(t)
    return " ".join(out)


@dataclass
class ParsedAddress:
    number: str | None
    street: str | None      # normalized street name, no house number
    city: str | None
    postal: str | None      # full postal code, never stored in events
    unit_present: bool

    @property
    def postal_prefix(self) -> str | None:
        return self.postal[:3] if self.postal else None

    @property
    def key(self) -> str | None:
        return f"{self.number} {self.street}" if self.number and self.street else None


def parse_address(raw: str | None) -> ParsedAddress:
    """Parse LTB-style addresses, e.g. '1201-150 BELMONT DR, LONDON, ON N6J0A0'.

    The unit number is detected only so we can report it was dropped; it is
    never returned.
    """
    if not raw or not raw.strip():
        return ParsedAddress(None, None, None, None, False)
    text = raw.strip()
    up = text.upper()
    m = _POSTAL.search(up)
    postal = (m.group(1) + m.group(2)) if m else None
    parts = [p.strip() for p in text.split(",") if p.strip()]
    # Drop province / postal parts at the end.
    while parts and re.fullmatch(r"(ON|ONTARIO)(\s+[A-Z]\d[A-Z][\s-]?\d[A-Z]\d)?|[A-Z]\d[A-Z][\s-]?\d[A-Z]\d",
                                 parts[-1].upper()):
        parts.pop()
    city = parts.pop().upper() if len(parts) >= 2 else None
    # Remaining parts: optional unit part(s) then 'unit-number street'.
    street_part = parts[-1] if parts else ""
    unit_present = len(parts) > 1
    # Greedy unit: units can contain dashes themselves ("1-2 - 8 MAIN ST"), so the house
    # number is the LAST "- <number> <street>"; the street may not start with a dash.
    sm = re.match(r"^(?:(?P<unit>.*)\s*-\s*)?(?P<num>\d+[A-Z]?)\s+(?P<street>(?!-).+)$",
                  street_part.strip(), re.I)
    if not sm:
        return ParsedAddress(None, None, city, postal, unit_present)
    unit_present = unit_present or bool(sm.group("unit"))
    # Malformed rows sometimes repeat the postal code inside the street text: a full
    # postal code must never be stored, so remove any from the street.
    street = _POSTAL.sub(" ", sm.group("street").upper())
    # Units written AFTER the street ("KING ST W UNIT 12", "AVE APT 3", "ST #4",
    # "ST 3RD FLOOR", "AVE 9") are PII too: cut at a unit word, then drop any token
    # that contains a digit. Toronto street names are spelled out (EIGHTH ST).
    cut = _UNIT_WORD.split(street, maxsplit=1)[0]
    kept = [t for t in cut.split() if not re.search(r"\d", t)]
    if cut != street or len(kept) != len(cut.split()):
        unit_present = True
    number = sm.group("num").upper()
    # "12 A NORWOOD RD": a lone letter before the street is a unit or a lettered
    # house number, never part of a street name. Keep it as 12A, not in the street.
    # (D, L and O are excluded: they start D'ARCY, L'AMOREAUX, O'CONNOR.)
    if len(kept) > 1 and re.fullmatch(r"[ABC]", kept[0]) and number.isdigit():
        number += kept.pop(0)
    street = " ".join(kept)
    if not street:
        return ParsedAddress(None, None, city, postal, unit_present)
    return ParsedAddress(number, normalize_street(street), city, postal, unit_present)


def is_toronto(addr: ParsedAddress) -> bool:
    """Toronto postal codes all start with M; fall back on city name."""
    if addr.postal:
        return addr.postal.startswith("M")
    return (addr.city or "") in TORONTO_CITY_NAMES


# --------------------------------------------------------------------------
# Reference data setup
# --------------------------------------------------------------------------
def setup_reference(refresh: bool = False) -> dict:
    """Download boundaries + address points and build the address index."""
    from .ckan import toronto

    REFERENCE_DIR.mkdir(parents=True, exist_ok=True)
    client = toronto()
    report = {}
    for pkg, pattern, dest in (
        ("city-wards", r"^City Wards Data - 4326\.geojson$", WARDS_FILE),
        ("neighbourhoods", r"^Neighbourhoods - 4326\.geojson$", NBHD_FILE),
    ):
        if refresh or not dest.exists():
            res = client.find_resource(pkg, pattern)
            path = client.download(res, REFERENCE_DIR / "_downloads", refresh=refresh)
            dest.write_bytes(path.read_bytes())
        report[dest.name] = len(json.loads(dest.read_text(encoding="utf-8"))["features"])

    cached_points = REFERENCE_DIR / "_downloads" / "address-points-4326.csv"
    if refresh or not ADDRESS_INDEX.exists() or index_version() != INDEX_VERSION:
        if refresh or not cached_points.exists():
            res = client.find_resource("address-points-municipal-toronto-one-address-repository",
                                       r"^Address Points - 4326\.csv$")
            cached_points = client.download(res, REFERENCE_DIR / "_downloads", refresh=refresh)
        # Rebuilt from the cached download when only the normalization changed, so the
        # set of address points stays the same until someone asks for --refresh.
        report["address_points"] = _build_address_index(cached_points)
    else:
        with sqlite3.connect(ADDRESS_INDEX) as con:
            report["address_points"] = con.execute("SELECT COUNT(*) FROM addr").fetchone()[0]
    report["nbhd_ward_weights"] = len(neighbourhood_ward_weights(refresh=True))
    return report


def index_version() -> str | None:
    """Normalization version the address index was built with (None = before versioning)."""
    if not ADDRESS_INDEX.exists():
        return None
    with sqlite3.connect(ADDRESS_INDEX) as con:
        try:
            row = con.execute("SELECT value FROM meta WHERE name='index_version'").fetchone()
        except sqlite3.OperationalError:
            return None
    return row[0] if row else None


def _build_address_index(csv_path: Path) -> int:
    tmp = ADDRESS_INDEX.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.execute("CREATE TABLE addr (key TEXT, muni TEXT, ward_code TEXT, ward_name TEXT,"
                " street TEXT, lon REAL, lat REAL)")
    batch, n = [], 0
    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            # Historic points are kept too: LTB addresses can lag renumbering.
            num, street = row.get("ADDRESS_NUMBER"), row.get("LINEAR_NAME_FULL")
            if not num or not street or not row.get("WARD"):
                continue
            try:
                lon, lat = json.loads(row["geometry"])["coordinates"][0]
            except (KeyError, ValueError, IndexError, TypeError):
                lon = lat = None
            norm = normalize_street(street)
            batch.append((f"{num.upper()} {norm}", row.get("MUNICIPALITY_NAME"),
                          row["WARD"], row.get("WARD_NAME"), norm, lon, lat))
            n += 1
            if len(batch) >= 50_000:
                con.executemany("INSERT INTO addr VALUES (?,?,?,?,?,?,?)", batch)
                batch.clear()
    con.executemany("INSERT INTO addr VALUES (?,?,?,?,?,?,?)", batch)
    con.execute("CREATE INDEX idx_addr_key ON addr(key)")
    con.execute("CREATE INDEX idx_addr_street ON addr(street)")
    con.execute("CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO meta VALUES ('index_version', ?)", (INDEX_VERSION,))
    con.commit()
    con.close()
    tmp.replace(ADDRESS_INDEX)
    return n


# --------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------
class GeoResolver:
    """Point-in-polygon + address lookup against local reference files."""

    def __init__(self):
        from shapely import STRtree
        from shapely.geometry import Point, shape

        missing = [p.name for p in (WARDS_FILE, NBHD_FILE, ADDRESS_INDEX) if not p.exists()]
        if missing:
            raise FileNotFoundError(f"reference data missing {missing}; run: python -m etl.run geo-setup")
        if index_version() != INDEX_VERSION:
            raise RuntimeError("address index was built with older street rules; "
                               "run: python -m etl.run geo-setup")
        self._Point = Point

        def load(path, width):
            feats = json.loads(path.read_text(encoding="utf-8"))["features"]
            geoms = [shape(f["geometry"]) for f in feats]
            props = [(f"{int(f['properties']['AREA_SHORT_CODE']):0{width}d}",
                      f["properties"]["AREA_NAME"]) for f in feats]
            return STRtree(geoms), geoms, props

        self._wards = load(WARDS_FILE, 2)
        self._nbhds = load(NBHD_FILE, 3)
        self.neighbourhoods = {code: (name, geom) for (code, name), geom
                               in zip(self._nbhds[2], self._nbhds[1])}
        self._con = sqlite3.connect(ADDRESS_INDEX)

    def _locate(self, layer, lon: float, lat: float):
        tree, geoms, props = layer
        pt = self._Point(lon, lat)
        for i in tree.query(pt, predicate="intersects"):
            return props[int(i)]
        return None

    def from_point(self, lon: float, lat: float) -> dict:
        geo = {"longitude": lon, "latitude": lat}
        w = self._locate(self._wards, lon, lat)
        if w:
            geo.update(_ward_fields(w[0], w[1]))
        n = self._locate(self._nbhds, lon, lat)
        if n:
            geo.update(neighbourhood_code=n[0], neighbourhood_name=n[1])
        return geo

    def from_address(self, addr: ParsedAddress) -> dict:
        base = {
            "street": addr.street, "postal_prefix": addr.postal_prefix,
            "neighbourhood_code": None, "neighbourhood_name": None,
            "ward_code": None, "ward_name": None, "ward_label": None,
            "longitude": None, "latitude": None, "resolution": "unresolved",
        }
        if addr.postal_prefix:
            base["resolution"] = "postal_prefix"
        # Only a street that exists in the City address list is stored: free text that
        # is not a City street (a typo, or leftover unit or name text) is dropped.
        if addr.street and not self._con.execute(
                "SELECT 1 FROM addr WHERE street=? LIMIT 1", (addr.street,)).fetchone():
            base["street"] = None
        if not addr.key:
            return base
        cands = self._con.execute(
            "SELECT muni, ward_code, ward_name, lon, lat FROM addr WHERE key=?", (addr.key,)
        ).fetchall()
        if not cands:
            return base
        wards = {c[1] for c in cands}
        if len(wards) > 1 and addr.city in _CITY_TO_MUNI:
            narrowed = [c for c in cands if c[0] == _CITY_TO_MUNI[addr.city]]
            if narrowed:
                cands, wards = narrowed, {c[1] for c in narrowed}
        if len(wards) > 1:
            base["resolution"] = "ambiguous_address"
            return base
        muni, ward_code, ward_name, lon, lat = cands[0]
        base.update(_ward_fields(ward_code, ward_name))
        base["resolution"] = "address_point"
        if lon is not None and lat is not None:
            base["longitude"], base["latitude"] = lon, lat
            n = self._locate(self._nbhds, lon, lat)
            if n:
                base["neighbourhood_code"], base["neighbourhood_name"] = n
        return base

    def ward_for_neighbourhood(self, code: str) -> tuple[str, str] | None:
        """Ward containing the neighbourhood's representative interior point."""
        code = neighbourhood_code(code)
        if code not in self.neighbourhoods:
            return None
        pt = self.neighbourhoods[code][1].representative_point()
        return self._locate(self._wards, pt.x, pt.y)


NBHD_WARD_WEIGHTS = REFERENCE_DIR / "nbhd_ward_weights.json"


def neighbourhood_ward_weights(refresh: bool = False) -> dict[str, dict[str, float]]:
    """Share of each neighbourhood's City address points that fall in each ward.

    {"001": {"ward_01": 0.97, "ward_07": 0.03}, ...}. Used to split neighbourhood
    census counts across wards: 56 of the 158 neighbourhoods touch more than one
    ward and 37 are less than 90% inside a single ward, so assigning each to one
    ward distorts ward totals.
    Address points stand in for where people live (they also include some
    non-residential addresses). The ward of each point is the City's own
    attribute; the neighbourhood is found by point-in-polygon.
    """
    if NBHD_WARD_WEIGHTS.exists() and not refresh:
        return json.loads(NBHD_WARD_WEIGHTS.read_text(encoding="utf-8"))
    import numpy as np
    import shapely
    from shapely.geometry import shape

    with sqlite3.connect(ADDRESS_INDEX) as con:
        pts = con.execute("SELECT lon, lat, ward_code FROM addr "
                          "WHERE lon IS NOT NULL AND lat IS NOT NULL AND ward_code IS NOT NULL").fetchall()
    lon = np.array([p[0] for p in pts]); lat = np.array([p[1] for p in pts])
    ward = np.array([ward_site_id(f"{int(p[2]):02d}") for p in pts])
    weights = {}
    for f in json.loads(NBHD_FILE.read_text(encoding="utf-8"))["features"]:
        code = neighbourhood_code(f["properties"]["AREA_SHORT_CODE"])
        g = shape(f["geometry"])
        x0, y0, x1, y1 = g.bounds
        box = (lon >= x0) & (lon <= x1) & (lat >= y0) & (lat <= y1)
        inside = np.zeros(len(lon), bool)
        inside[box] = shapely.contains_xy(g, lon[box], lat[box])
        wards, counts = np.unique(ward[inside], return_counts=True)
        total = counts.sum()
        weights[code] = {str(w): round(int(c) / int(total), 4) for w, c in zip(wards, counts)} if total else {}
    NBHD_WARD_WEIGHTS.write_text(json.dumps(weights, indent=1, sort_keys=True), encoding="utf-8")
    return weights


def neighbourhood_code(code) -> str:
    """Canonical 158-model neighbourhood code: 3-digit zero-padded, e.g. 1 -> '001'."""
    return f"{int(float(code)):03d}"


def _ward_fields(code: str, name: str) -> dict:
    code = f"{int(code):02d}"
    return {"ward_code": code, "ward_name": name, "ward_label": ward_site_id(code)}


def fill_geo_json(addresses: Iterable[ParsedAddress], resolver: GeoResolver | None = None) -> list[dict]:
    """Resolve a batch of parsed addresses once, caching repeats."""
    resolver = resolver or GeoResolver()
    cache: dict[tuple, dict] = {}
    out = []
    for a in addresses:
        k = (a.key, a.city, a.postal_prefix)
        if k not in cache:
            cache[k] = resolver.from_address(a)
        out.append(dict(cache[k]))
    return out
