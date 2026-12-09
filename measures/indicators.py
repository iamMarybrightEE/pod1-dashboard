"""Behavioural indicators: higher-level signals built ONLY from registered measures.

An indicator never reads the events table itself and never repeats a measure's
formula. It calls `calculate()` on registered measures and combines the results
(a ratio, a comparison with a baseline window, a standardised score). Like a
measure it returns a MeasureResult: value, optional confidence, diagnostics.

    from measures.indicators import compute
    compute(con, "acceleration", {"site_id": "ward_07", "start": ..., "end": ...},
            {"count": "eviction", "resolution": "month", "baseline_periods": 4})

Context is the same as for measures: site_id (ward), zone (neighbourhood code),
start / end (ISO UTC, end exclusive). Dashboards and reports call indicators by
key; the formulas live here only.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Callable
from zoneinfo import ZoneInfo

from etl.events import toronto_to_utc

from . import library  # noqa: F401  (registers the measures)
from .library import RATE_KINDS, orders_per_1000_renters
from .registry import MeasureResult, calculate
from .series import data_window, periods, shift_back

TZ = ZoneInfo("America/Toronto")


@dataclass(frozen=True)
class Indicator:
    key: str
    description: str
    built_from: tuple[str, ...]
    fn: Callable[[Any, dict, dict], MeasureResult]
    default_params: dict = field(default_factory=dict)
    needs_place: bool = False


INDICATORS: dict[str, Indicator] = {}


def register_indicator(key, *, description, built_from, needs_place=False, **defaults):
    def deco(fn):
        if key in INDICATORS:
            raise ValueError(f"indicator {key!r} already registered")
        INDICATORS[key] = Indicator(key, description, tuple(built_from), fn, defaults, needs_place)
        return fn
    return deco


def compute(con, key: str, context: dict, params: dict | None = None) -> MeasureResult:
    ind = INDICATORS[key]
    p = {**ind.default_params, **(params or {})}
    if ind.needs_place and not (context.get("site_id") or context.get("zone")):
        return MeasureResult(None, diagnostics={"reason": "choose a ward or neighbourhood"})
    return ind.fn(con, context, p)


# ------------------------------------------------------------------ count presets
# Named counts that indicators compare over time or space. Each is a registered
# measure plus fixed parameters, so "eviction" means the same thing everywhere.
COUNTS: dict[str, tuple[str, dict]] = {
    "eviction": ("ltb_order_count", RATE_KINDS["eviction"]),
    "nonpayment": ("ltb_order_count", RATE_KINDS["nonpayment"]),
    "all": ("ltb_order_count", {}),
    "agi": ("ltb_order_count", {"applications": ["L5"]}),
    "ownuse": ("ltb_detail_count", {"field": "grounds", "value": "ownuse", "applications": ["L2"]}),
    "renovation": ("ltb_detail_count", {"field": "grounds", "value": "renovation", "applications": ["L2"]}),
}


def count(con, preset: str, context: dict) -> MeasureResult:
    key, params = COUNTS[preset]
    return calculate(con, key, context, params)


def _local(utc: str | None):
    if not utc:
        return None
    return datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(TZ).date()


def _window(con, context):
    first, end = data_window(con)
    s = _local(context.get("start")) or first
    e = _local(context.get("end")) or end
    return s, min(e, end)


def _baseline(con, context, params):
    """Baseline window: explicit baseline_start/baseline_end (local dates) or the
    `baseline_periods` complete periods just before the current window."""
    s, _ = _window(con, context)
    if params.get("baseline_start") and params.get("baseline_end"):
        bs = datetime.fromisoformat(params["baseline_start"]).date()
        be = datetime.fromisoformat(params["baseline_end"]).date()
    else:
        be = s
        bs = shift_back(s, params["resolution"], int(params["baseline_periods"]))
    first, _ = data_window(con)
    return max(bs, first), be


def _place(context):
    return {"site_id": context.get("site_id"), "zone": context.get("zone")}


def _dispersion(con, preset, place, bs, be, res):
    """Variance / mean of the baseline's per-period counts (>= 1). Counts of LTB orders
    vary more than a Poisson count would, so tests are widened by this factor."""
    ps = periods(bs, be, res)
    if len(ps) < 3:
        return 1.0, len(ps)
    vals = [count(con, preset, {**place, "start": p["start"], "end": p["end"]}).value or 0 for p in ps]
    m = statistics.mean(vals)
    if m <= 0:
        return 1.0, len(ps)
    return max(1.0, statistics.variance(vals) / m), len(ps)


def _phi_normal_p(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2))


# ------------------------------------------------------------------ rate indicators
for _kind, _desc in (("eviction", "Eviction orders (L1, L2 or L4; first decisions; building-wide orders "
                                  "left out) per 1,000 renter households (Project 1)."),
                     ("nonpayment", "Non-payment (L1) orders per 1,000 renter households: the lead's "
                                    "financial-distress measure (Project 3)."),
                     ("all", "All LTB orders per 1,000 renter households (background only).")):
    def _make(kind):
        def fn(con, context, params):
            return orders_per_1000_renters(con, context, kind)
        return fn
    register_indicator(f"{_kind}_rate" if _kind != "all" else "order_rate", description=_desc,
                       built_from=("ltb_order_count", "census_value"))(_make(_kind))


@register_indicator(
    "service_request_rate",
    description="Tenant-relevant 311 service requests (Pod 4's dataset) per 1,000 renter "
                "households (2021 census), for a ward or the city.",
    built_from=("service_request_count", "census_value"),
)
def service_request_rate(con, context, params):
    from .library import rate_per

    sr = calculate(con, "service_request_count", context, {k: v for k, v in params.items() if k == "kinds"})
    renters = calculate(con, "census_value", {"site_id": context.get("site_id"), "zone": context.get("zone")},
                        {"field": "renters"})
    r = rate_per(sr.value, renters.value, 1000)
    r.diagnostics.update({"requests": sr.value, "renters": renters.value})
    return r


# ------------------------------------------------------------------ acceleration
@register_indicator(
    "acceleration",
    description="Is activity in the window faster than its own history? Observed count in the "
                "window divided by the count expected from the baseline's daily pace (brief example: "
                "this quarter against the four-quarter average). z widens the Poisson test by the "
                "baseline's own month-to-month variation. status: accelerating (z >= 1.96), "
                "decelerating (z <= -1.96) or stable.",
    built_from=("ltb_order_count", "ltb_detail_count"),
    count="eviction", resolution="month", baseline_periods=4, baseline_start=None, baseline_end=None,
)
def acceleration(con, context, params):
    place = _place(context)
    s, e = _window(con, context)
    bs, be = _baseline(con, context, params)
    days_now, days_base = (e - s).days, (be - bs).days
    if days_now <= 0 or days_base <= 0:
        return MeasureResult(None, diagnostics={
            "reason": "no baseline before this window: data start "
                      f"{data_window(con)[0]}, window start {s}. Pick a later window or an explicit baseline."})
    obs = count(con, params["count"], {**place, "start": toronto_to_utc(s), "end": toronto_to_utc(e)}).value or 0
    base = count(con, params["count"], {**place, "start": toronto_to_utc(bs), "end": toronto_to_utc(be)}).value or 0
    expected = base / days_base * days_now
    phi, nper = _dispersion(con, params["count"], place, bs, be, params["resolution"])
    if expected <= 0:
        return MeasureResult(None, diagnostics={"observed": obs, "baseline": base, "reason": "baseline count is 0"})
    z = (obs - expected) / math.sqrt(phi * expected)
    status = "accelerating" if z >= 1.96 else "decelerating" if z <= -1.96 else "stable"
    small = expected < 20 or nper < 3
    return MeasureResult(
        round(obs / expected, 3), confidence=0.5 if small else 1.0,
        diagnostics={"status": status, "z": round(z, 2), "p_one_sided": round(_phi_normal_p(abs(z)), 4),
                     "observed": obs, "expected": round(expected, 1), "count": params["count"],
                     "window": [s.isoformat(), e.isoformat()], "baseline": [bs.isoformat(), be.isoformat()],
                     "baseline_periods_complete": nper, "dispersion": round(phi, 2),
                     "low_confidence": small,
                     "note": "pace is compared per day, so windows of different length are comparable"})


# ------------------------------------------------------------------ spatial shift
@register_indicator(
    "concentration_shift",
    description="Is activity moving into (or out of) this place? The place's share of the city's count "
                "in the window divided by its share in the baseline (the WOW-factor question: is "
                "activity shifting to new neighbourhoods?). z is a binomial test of the window count "
                "against the baseline share.",
    built_from=("ltb_order_count", "ltb_detail_count"), needs_place=True,
    count="eviction", resolution="month", baseline_periods=4, baseline_start=None, baseline_end=None,
)
def concentration_shift(con, context, params):
    place = _place(context)
    s, e = _window(con, context)
    bs, be = _baseline(con, context, params)
    if (be - bs).days <= 0:
        return MeasureResult(None, diagnostics={"reason": "no baseline before this window"})
    now = {"start": toronto_to_utc(s), "end": toronto_to_utc(e)}
    base = {"start": toronto_to_utc(bs), "end": toronto_to_utc(be)}
    p_now, c_now = (count(con, params["count"], {**place, **now}).value or 0,
                    count(con, params["count"], now).value or 0)
    p_base, c_base = (count(con, params["count"], {**place, **base}).value or 0,
                      count(con, params["count"], base).value or 0)
    if not c_now or not c_base or not p_base:
        return MeasureResult(None, diagnostics={"reason": "no activity in the window or baseline",
                                                "place_now": p_now, "place_baseline": p_base})
    share_base, share_now = p_base / c_base, p_now / c_now
    expected = c_now * share_base
    z = (p_now - expected) / math.sqrt(max(expected * (1 - share_base), 1e-9))
    status = "shifting_in" if z >= 1.96 else "shifting_out" if z <= -1.96 else "stable"
    return MeasureResult(
        round(share_now / share_base, 3), confidence=0.5 if expected < 20 else 1.0,
        diagnostics={"status": status, "z": round(z, 2), "share_now": round(share_now, 4),
                     "share_baseline": round(share_base, 4), "place_now": p_now, "expected": round(expected, 1),
                     "city_now": c_now, "window": [s.isoformat(), e.isoformat()],
                     "baseline": [bs.isoformat(), be.isoformat()], "low_confidence": expected < 20})


# ------------------------------------------------------------------ vulnerability
# Fields and directions come from analysis/who.py (reports/results/who.json): the six census
# shares with the largest univariate negative-binomial rate ratios for eviction orders
# (each about 1.3-1.4 per SD, all with 95% ranges above 1). Each enters as a z-score against
# the 158 neighbourhoods, equally weighted: a transparent index, not a fitted model.
VULNERABILITY_FIELDS = {
    "renterneed": ("renterneed", None, +1),                 # % tenants in core housing need
    "loneparent": ("loneparent", "households", +1),         # lone-parent households
    "unemployment": ("unemployment", None, +1),             # unemployment rate
    "crowded": ("crowded", "households", +1),               # households in unsuitable (crowded) housing
    "refugees": ("refugees", "population", +1),             # immigrants admitted as refugees
    "black": ("black", "population", +1),                   # Black residents
}


def _field_value(con, place, num, den):
    v = calculate(con, "census_value", place, {"field": num}).value
    if v is None or den is None:
        return v
    d = calculate(con, "census_value", place, {"field": den}).value
    return 100 * v / d if d else None


@lru_cache(maxsize=4)
def _distribution(db_key: str):
    """Mean and SD of each field across the 158 neighbourhoods (cached per database)."""
    from etl.db import connect
    con = connect()
    zones = [r[0] for r in con.execute(
        "SELECT zone FROM events WHERE source='neighbourhood_profiles' AND zone IS NOT NULL")]
    out = {}
    for name, (num, den, _) in VULNERABILITY_FIELDS.items():
        vals = [x for z in zones if (x := _field_value(con, {"zone": z, "site_id": None}, num, den)) is not None]
        out[name] = (statistics.mean(vals), statistics.pstdev(vals))
    return out


@register_indicator(
    "vulnerability_index",
    description="Tenant vulnerability index for a ward, neighbourhood or the city: the mean z-score "
                "(against the 158 neighbourhoods) of core housing need, lone-parent share, unemployment, "
                "crowding, refugee share and Black share: the six census fields most associated with "
                "eviction rates in analysis/who.py. 0 = the average neighbourhood; +1 = one SD more vulnerable.",
    built_from=("census_value",),
)
def vulnerability_index(con, context, params):
    from etl.config import DB_PATH
    dist = _distribution(str(DB_PATH))
    place = _place(context)
    parts = {}
    for name, (num, den, sign) in VULNERABILITY_FIELDS.items():
        v = _field_value(con, place, num, den)
        m, sd = dist[name]
        if v is not None and sd:
            parts[name] = round(sign * (v - m) / sd, 3)
    if not parts:
        return MeasureResult(None, diagnostics={"reason": "no census values"})
    return MeasureResult(round(sum(parts.values()) / len(parts), 3),
                         confidence=round(len(parts) / len(VULNERABILITY_FIELDS), 2),
                         diagnostics={"components_z": parts,
                                      "note": "association with eviction rates, not a cause; 2021 census"})


# ------------------------------------------------------------------ series
def series(con, key: str, place: dict, start, end, resolution: str, params: dict | None = None) -> list[dict]:
    """A measure or indicator evaluated for every complete period of `resolution`
    between local dates start and end."""
    from dataclasses import asdict
    out = []
    for p in periods(start, end, resolution):
        ctx = {**place, "start": p["start"], "end": p["end"]}
        if key in INDICATORS:
            r = compute(con, key, ctx, {**(params or {}), "resolution": resolution})
        else:
            r = calculate(con, key, ctx, params)
        out.append({"period": p["label"], "local_start": p["local_start"], "local_end": p["local_end"],
                    **asdict(r)})
    return out


def first_window_with_baseline(con, resolution: str, baseline_periods: int):
    """Earliest period start that has `baseline_periods` complete periods of data before it."""
    first, end = data_window(con)
    p = periods(first, end, resolution)
    return p[baseline_periods]["local_start"] if len(p) > baseline_periods else None

