"""Pod 1 dashboard API: the ONLY layer the dashboard talks to.

    uvicorn api.app:app --port 8000          (or: python -m api)

Every number the dashboard shows comes from a registered measure or indicator called
here with the place, window, resolution and baseline the user picked. The dashboard
holds no formulas and transforms no data (brief: decoupled presentation), so the same
endpoints can feed the main KinesisIQ frontend.

Dates in and out are Toronto local dates (YYYY-MM-DD); they are converted to UTC window
edges before any measure sees them.

    GET /api/meta                                   measures, indicators, presets, places, data windows
    GET /api/value?key=&site_id=&zone=&start=&end=&params={json}
    GET /api/series?key=&site_id=&zone=&start=&end=&resolution=week|month|quarter|year&params=
    GET /api/compare?key=&...&resolution=&baseline_start=&baseline_end=
    GET /api/change?key=&start=&end=&baseline_start=&baseline_end=&per_day=&site_id=&zone=&params=
                                                    series + the baseline's mean and 95% band per period
    GET /api/map?key=&level=ward|neighbourhood&start=&end=&params=
    GET /api/geo/{ward|neighbourhood}               boundaries (simplified GeoJSON)
    GET /api/results/{name}                         analysis outputs (who, types, forecast, big_picture, nlp_quality)
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict
from functools import lru_cache

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from etl.config import REFERENCE_DIR, ROOT
from etl.db import connect
from etl.events import toronto_to_utc
from measures import library  # noqa: F401
from measures.indicators import COUNTS, INDICATORS, compute, series
from measures.registry import REGISTRY, calculate
from measures.series import RESOLUTIONS, data_window, periods

app = FastAPI(title="KinesisIQ Pod 1 - Tenant Vulnerability & Distress API", version="1.0")
# The dashboard is served from the same address as the API, so browsers need no CORS.
# Only the Vite dev server (npm run dev) is allowed by default; KIQ_CORS_ORIGINS
# (comma-separated) adds others, e.g. the main KinesisIQ frontend.
_ORIGINS = [o.strip() for o in os.environ.get(
    "KIQ_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_ORIGINS, allow_methods=["GET"], allow_headers=["*"])
PORT = int(os.environ.get("PORT", "8000"))
RESULTS = ROOT / "reports" / "results"
DIST = ROOT / "dashboard" / "dist"

# The events table only changes when the ETL runs, so successful GET /api responses are
# cached in memory for the life of the server (restart it after an ETL or analysis run).
_CACHE: dict[str, tuple[bytes, str]] = {}
_CACHE_MAX = 2000


@app.middleware("http")
async def cache_api(request, call_next):
    from fastapi.responses import Response

    if request.method != "GET" or not request.url.path.startswith("/api/"):
        return await call_next(request)
    key = str(request.url.path) + "?" + str(request.url.query)
    hit = _CACHE.get(key)
    if hit:
        return Response(content=hit[0], media_type=hit[1], headers={"X-Cache": "hit"})
    resp = await call_next(request)
    if resp.status_code != 200:
        return resp
    body = b"".join([chunk async for chunk in resp.body_iterator])
    if len(_CACHE) < _CACHE_MAX:
        _CACHE[key] = (body, resp.media_type or "application/json")
    return Response(content=body, status_code=200, media_type=resp.media_type or "application/json",
                    headers={"X-Cache": "miss"})


# Requests the dashboard makes on first load (default window May–Jul 2026 against Jan 5 – May 1).
WARM = [
    "meta", "results/signals", "results/who", "results/types", "results/forecast", "results/big_picture",
    "geo/ward", "geo/neighbourhood",
    "value?key=eviction&start=2026-05-01&end=2026-08-01",
    "value?key=eviction_rate&start=2026-05-01&end=2026-08-01",
    "value?key=vulnerability_index",
    "compare?key=eviction&start=2026-05-01&end=2026-08-01&baseline_start=2026-01-05&baseline_end=2026-05-01&resolution=week",
    "map?key=eviction_rate&level=ward&start=2026-05-01&end=2026-08-01",
    "map?key=vulnerability_index&level=neighbourhood",
    "map?key=eviction_rate&level=neighbourhood&start=2026-05-01&end=2026-08-01",
    "map?key=concentration_shift&level=ward&start=2026-05-01&end=2026-08-01"
    "&params=%7B%22count%22%3A%22eviction%22%2C%22baseline_start%22%3A%222026-01-05%22%2C%22baseline_end%22%3A%222026-05-01%22%7D",
]


@app.on_event("startup")
def _warm():
    """Fill the cache with the default view in the background, so the first visit is fast."""
    import threading
    import urllib.request

    def go():
        for path in WARM:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/{path}", timeout=600).read()
            except Exception:
                pass

    threading.Timer(1.0, go).start()


def _con():
    return connect()


def _params(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        p = json.loads(raw)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"params must be JSON: {e}")
    if not isinstance(p, dict):
        raise HTTPException(400, "params must be a JSON object")
    return p


def _ctx(site_id, zone, start, end):
    return {"site_id": site_id or None, "zone": zone or None,
            "start": toronto_to_utc(start) if start else None,
            "end": toronto_to_utc(end) if end else None}


def _run(key: str, ctx: dict, params: dict):
    con = _con()
    if key in INDICATORS:
        return compute(con, key, ctx, params)
    if key in REGISTRY:
        return calculate(con, key, ctx, params)
    if key in COUNTS:  # a named count preset, e.g. "eviction"
        m, p = COUNTS[key]
        return calculate(con, m, ctx, {**p, **params})
    raise HTTPException(404, f"unknown measure, indicator or preset {key!r}")


def _clean(o):
    """JSON-safe (NaN -> null)."""
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    return o


@app.get("/api/meta")
def meta():
    con = _con()
    windows = {}
    for src in ("ltb_orders", "sr311_tenant", "shelter_occupancy", "rentsafeto_evaluations", "rental_demolition"):
        try:
            f, e = data_window(con, src)
            windows[src] = {"first": f.isoformat(), "end": e.isoformat()}
        except Exception:
            windows[src] = None
    wards, nbhds = {}, []
    for zone, geo in con.execute("SELECT zone, geo_json FROM events WHERE source='neighbourhood_profiles' ORDER BY zone"):
        g = json.loads(geo)
        nbhds.append({"zone": zone, "name": g.get("neighbourhood_name"), "ward": g.get("ward_label")})
    for f in json.loads((REFERENCE_DIR / "wards_4326.geojson").read_text())["features"]:
        pr = f["properties"]
        wards[f"ward_{int(pr['AREA_SHORT_CODE']):02d}"] = pr["AREA_NAME"]
    return {
        "measures": [{"key": m.key, "source": m.source, "modality": m.modality, "description": m.description,
                      "default_params": m.default_params} for m in REGISTRY.values()],
        "indicators": [{"key": i.key, "description": i.description, "built_from": list(i.built_from),
                        "default_params": i.default_params, "needs_place": i.needs_place} for i in INDICATORS.values()],
        "count_presets": {k: {"measure": m, "params": p} for k, p in ((k, v[1]) for k, v in COUNTS.items())
                          for m in [COUNTS[k][0]]},
        "resolutions": list(RESOLUTIONS),
        "data_windows": windows,
        "places": {"wards": [{"site_id": k, "name": v} for k, v in sorted(wards.items())], "neighbourhoods": nbhds},
        "updated": _db_updated(con),
    }


def _db_updated(con) -> str | None:
    """Date the Pod 1 database file was last written (shown as 'Updated' on the dashboard)."""
    import datetime as dt
    try:
        path = con.execute("PRAGMA database_list").fetchone()[2]
        return dt.date.fromtimestamp(os.path.getmtime(path)).isoformat() if path else None
    except Exception:
        return None


@app.get("/api/value")
def value(key: str, site_id: str | None = None, zone: str | None = None, start: str | None = None,
          end: str | None = None, params: str | None = None):
    r = _run(key, _ctx(site_id, zone, start, end), _params(params))
    return _clean({"key": key, **asdict(r)})


@app.get("/api/series")
def get_series(key: str, start: str, end: str, resolution: str = "month", site_id: str | None = None,
               zone: str | None = None, params: str | None = None):
    if resolution not in RESOLUTIONS:
        raise HTTPException(400, f"resolution must be one of {RESOLUTIONS}")
    p = _params(params)
    if key in COUNTS:
        m, preset = COUNTS[key]
        key, p = m, {**preset, **p}
    return _clean({"key": key, "resolution": resolution,
                   "points": series(_con(), key, {"site_id": site_id, "zone": zone}, start, end, resolution, p)})


@app.get("/api/change")
def change(key: str, start: str, end: str, baseline_start: str, baseline_end: str, per_day: bool = False,
           site_id: str | None = None, zone: str | None = None, params: str | None = None):
    """A measure in the window against the same measure in the baseline, as a % change.
    per_day compares daily averages, so windows of different length compare fairly (counts and
    window rates); without it the two values are compared directly (medians, shares)."""
    import datetime as dt
    p = _params(params)
    now = _run(key, _ctx(site_id, zone, start, end), p).value
    before = _run(key, _ctx(site_id, zone, baseline_start, baseline_end), p).value
    days = lambda a, b: max(1, (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days)
    pct = None
    if now is not None and before:
        r = (now / days(start, end)) / (before / days(baseline_start, baseline_end)) if per_day else now / before
        pct = round((r - 1) * 100, 1)
    return _clean({"key": key, "now": now, "before": before, "per_day": per_day, "change_pct": pct,
                   "baseline": {"start": baseline_start, "end": baseline_end}})


@app.get("/api/compare")
def compare(key: str, start: str, end: str, baseline_start: str, baseline_end: str, resolution: str = "month",
            site_id: str | None = None, zone: str | None = None, params: str | None = None):
    """The window's series against a user-chosen historical baseline: mean per period of the
    baseline, with a 95% band (the baseline's own period-to-period spread, never narrower than
    Poisson), plus the acceleration indicator for the whole window."""
    base = get_series(key, baseline_start, baseline_end, resolution, site_id, zone, params)["points"]
    cur = get_series(key, start, end, resolution, site_id, zone, params)["points"]
    vals = [b["value"] for b in base if b["value"] is not None]
    if not vals:
        raise HTTPException(400, "baseline has no complete periods; widen it or use a finer resolution")
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / (len(vals) - 1) if len(vals) > 1 else mean
    sd = math.sqrt(max(var, mean))
    for c in cur:
        c["baseline_mean"] = round(mean, 2)
        c["band_95"] = [round(max(0.0, mean - 1.96 * sd), 2), round(mean + 1.96 * sd, 2)]
        c["outside_band"] = None if c["value"] is None else (c["value"] > mean + 1.96 * sd or c["value"] < mean - 1.96 * sd)
    preset = key if key in COUNTS else None
    acc = None
    if preset:
        acc = asdict(compute(_con(), "acceleration", _ctx(site_id, zone, start, end),
                             {"count": preset, "resolution": resolution,
                              "baseline_start": baseline_start, "baseline_end": baseline_end}))
    return _clean({"key": key, "resolution": resolution, "baseline": {"start": baseline_start, "end": baseline_end,
                                                                     "periods": len(vals), "mean": mean, "sd": sd},
                   "points": cur, "acceleration": acc})


@lru_cache(maxsize=256)
def _map_cached(key, level, start, end, params):
    con = _con()
    p = json.loads(params) if params else {}
    out = []
    if level == "ward":
        places = [(f"ward_{i:02d}", None) for i in range(1, 26)]
    else:
        places = [(None, z) for (z,) in con.execute(
            "SELECT zone FROM events WHERE source='neighbourhood_profiles' ORDER BY zone")]
    for site, zone in places:
        r = _run(key, _ctx(site, zone, start, end), p)
        out.append({"site_id": site, "zone": zone, "value": r.value, "confidence": r.confidence,
                    "low_confidence": (r.diagnostics or {}).get("low_confidence"),
                    "status": (r.diagnostics or {}).get("status")})
    return out


@app.get("/api/map")
def get_map(key: str, level: str = "ward", start: str | None = None, end: str | None = None,
            params: str | None = None):
    if level not in ("ward", "neighbourhood"):
        raise HTTPException(400, "level must be ward or neighbourhood")
    return _clean({"key": key, "level": level, "values": _map_cached(key, level, start, end, params or "")})


@lru_cache(maxsize=2)
def _geo(level):
    from shapely.geometry import mapping, shape
    path = REFERENCE_DIR / ("wards_4326.geojson" if level == "ward" else "neighbourhoods_158_4326.geojson")
    gj = json.loads(path.read_text())
    feats = []
    for f in gj["features"]:
        pr = f["properties"]
        code = int(pr["AREA_SHORT_CODE"])
        geom = shape(f["geometry"]).simplify(0.0003, preserve_topology=True)
        feats.append({"type": "Feature", "geometry": mapping(geom),
                      "properties": {"id": f"ward_{code:02d}" if level == "ward" else f"{code:03d}",
                                     "name": pr["AREA_NAME"]}})
    return {"type": "FeatureCollection", "features": feats}


@app.get("/api/geo/{level}")
def geo(level: str):
    if level not in ("ward", "neighbourhood"):
        raise HTTPException(404)
    return JSONResponse(_geo(level))


@app.get("/api/results/{name}")
def results(name: str):
    path = RESULTS / f"{name}.json"
    if not path.resolve().parent == RESULTS.resolve() or not path.exists():
        raise HTTPException(404, f"no result {name!r}; run python -m analysis.run")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.get("/api/periods")
def get_periods(start: str, end: str, resolution: str = "month"):
    return periods(start, end, resolution)


if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = DIST / path
        if path and f.is_file() and f.resolve().is_relative_to(DIST.resolve()):
            return FileResponse(f)
        return FileResponse(DIST / "index.html")
