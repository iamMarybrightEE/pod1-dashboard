"""Pod 1 measures. Import this module to register them.

Preliminary measures for the pipeline reports (section 5). Indicators that
combine several measures (e.g. orders per 1,000 renter households) should be
built from these calculators rather than re-implementing the formulas.
"""
from __future__ import annotations

from .registry import MeasureResult, register


@register(
    "ltb_order_count",
    source="ltb_orders", modality="ltb_order",
    description="Number of LTB orders issued in the window and place. "
                "Optional filters: params.applications keeps orders that include any listed "
                "type; params.flag keeps orders whose payload flag is true (eviction, "
                "nonpayment, rentowed); params.first_decisions_only drops Review and Amended "
                "orders; params.exclude_multiunit drops building-wide orders; params.doctypes keeps only "
                "the listed document types (e.g. [\"Order\"], used to compare with Pod 4).",
    applications=None,
    doctypes=None,
    flag=None,
    first_decisions_only=False,
    exclude_multiunit=False,
)
def ltb_order_count(inputs, context, params):
    from etl.pipelines.ltb_orders import FIRST_DECISIONS

    wanted = set(params.get("applications") or [])

    def keep(p):
        if wanted and not wanted & set(p.get("applications") or []):
            return False
        if params.get("flag") and not p.get(params["flag"]):
            return False
        if params.get("first_decisions_only") and p.get("doctype") not in FIRST_DECISIONS:
            return False
        if params.get("doctypes") and p.get("doctype") not in params["doctypes"]:
            return False
        return not (params.get("exclude_multiunit") and p.get("multiunit"))

    n = sum(1 for e in inputs if keep(e["payload"]))
    filters = {k: params[k] for k in ("applications", "flag", "first_decisions_only",
                                      "exclude_multiunit", "doctypes") if params.get(k)}
    return MeasureResult(n, diagnostics={"orders_in_window": len(inputs), "filter": filters or "all"})


@register(
    "ltb_nonpayment_share",
    source="ltb_orders", modality="ltb_order",
    description="Share of LTB orders that include an L1 (non-payment of rent) application.",
)
def ltb_nonpayment_share(inputs, context, params):
    if not inputs:
        return MeasureResult(None, diagnostics={"n": 0, "reason": "no orders in window"})
    k = sum(1 for e in inputs if e["payload"].get("nonpayment"))
    return MeasureResult(round(k / len(inputs), 4), diagnostics={"n": len(inputs), "nonpayment": k})


@register(
    "census_value",
    source="neighbourhood_profiles", modality="census_profile",
    description="Sum (counts) or weighted mean (percentages: tenant shares by renters, "
                "low income and unemployment by population) of a census payload field "
                "for the site. params.field names the payload field. For a ward, each "
                "neighbourhood counts by the share of its address points inside that ward.",
    site_filter=False,
    field="renters",
)
def census_value(inputs, context, params):
    from etl.geo import neighbourhood_ward_weights

    f = params["field"]
    # Each percentage is averaged with weights matching its census denominator:
    # tenant-household shares by renter households; low income (share of people)
    # and unemployment (share of the labour force, not stored) by population.
    pct_weight = {"subsidized": "renters", "rentburden": "renters", "renterneed": "renters",
                  "lowincome": "population", "unemployment": "population"}
    wfield = pct_weight.get(f, "renters")
    site = context.get("site_id")
    if site and not context.get("zone"):
        weights = neighbourhood_ward_weights()
        share = lambda e: weights.get(e["zone"], {}).get(site, 0.0)
    else:
        share = lambda e: 1.0
    vals = [(e["payload"].get(f), e["payload"].get(wfield) or 0, share(e)) for e in inputs]
    vals = [v for v in vals if v[2] > 0]
    present = [v for v in vals if v[0] is not None]
    missing = len(vals) - len(present)
    diag = {"neighbourhoods": len(vals), "missing_count": missing,
            "split_neighbourhoods": sum(1 for v in vals if v[2] < 1)}
    if not present:
        return MeasureResult(None, diagnostics=diag)
    if f in pct_weight:
        wsum = sum(w * s for _, w, s in present)
        value = round(sum(v * w * s for v, w, s in present) / wsum, 2) if wsum else None
        diag["weighting"] = f"{wfield} x share of neighbourhood in site"
    elif f in MEDIAN_FIELDS:
        if len(present) == 1 and present[0][2] == 1:
            value = present[0][0]
        else:
            value = None
            diag["reason"] = "medians cannot be summed or averaged across neighbourhoods"
    else:
        value = round(sum(v * s for v, _, s in present), 1)
    if diag["split_neighbourhoods"]:
        diag["note"] = ("neighbourhoods crossing the ward line are split by the share of their "
                        "City address points in the ward (a proxy for where residents live)")
    return MeasureResult(value, confidence=1 - missing / len(vals), diagnostics=diag)


# Census medians are published per neighbourhood and cannot be combined.
MEDIAN_FIELDS = {"medianincome", "rentcost"}


# Pod 1 decision (2026-11-19): two rates, one per project. Both count first decisions
# only (a case is not counted again for its review or amended order) and leave out
# building-wide orders. "all" (every LTB order) is background only.
RATE_KINDS = {
    "eviction": {"flag": "eviction", "first_decisions_only": True, "exclude_multiunit": True},
    "nonpayment": {"flag": "nonpayment", "first_decisions_only": True, "exclude_multiunit": True},
    "all": {},
}


def orders_per_1000_renters(con, context, kind: str):
    """Indicator: LTB orders per 1,000 renter households (2021 census) for a ward,
    a neighbourhood (context["zone"]) or the city.

    kind="eviction" (Project 1: L1, L2 or L4 orders), kind="nonpayment" (Project 3:
    L1 orders, the lead's financial-distress measure) or kind="all" (background).
    Built from the two registered measures; no formula of its own beyond the ratio."""
    from .registry import calculate

    if kind not in RATE_KINDS:
        raise ValueError(f"kind must be one of {sorted(RATE_KINDS)}")
    orders = calculate(con, "ltb_order_count", context, RATE_KINDS[kind])
    renters = calculate(con, "census_value", {"site_id": context.get("site_id"),
                                              "zone": context.get("zone")}, {"field": "renters"})
    if not renters.value:
        return MeasureResult(None, diagnostics={"reason": "no renter households"})
    k, r = orders.value, renters.value
    rate = rate_per(k, r, 1000, digits=1)
    small = k < MIN_ORDERS or r < MIN_RENTERS
    return MeasureResult(
        rate.value,
        confidence=0.5 if small else 1.0,
        diagnostics={"kind": kind, "orders": k, "renters": r,
                     "range_95": rate.diagnostics["range_95"],
                     "low_confidence": small,
                     "period": _order_period(con, context) + " orders over 2021 renter households "
                               "(not annualised)",
                     "census": renters.diagnostics})


def rate_per(count, base, per: int, digits: int = 2) -> MeasureResult:
    """THE rate formula for every Pod 1 rate: count / base * per, with a Poisson 95% range.

    Used by orders per 1,000 renters, orders per 100 units and 311 requests per 1,000
    renters, so no analysis re-implements it."""
    if not base:
        return MeasureResult(None, diagnostics={"reason": "denominator is zero or missing"})
    lo, hi = _poisson_95(int(count))
    return MeasureResult(round(count / base * per, digits),
                         diagnostics={"count": count, "base": base, "per": per,
                                      "range_95": [round(lo / base * per, digits), round(hi / base * per, digits)]})


@register(
    "ltb_orders_per_100_units",
    source="ltb_orders", modality="ltb_order",
    description="LTB orders per 100 rental units, for a building or a group of buildings. "
                "params.units (required) is the rental units of the building(s) the orders belong "
                "to (RentSafeTO); the order filters are those of ltb_order_count (e.g. the "
                "eviction or nonpayment preset). Inputs are the orders already matched to the "
                "building(s); a whole-place call is not meaningful without the matching units.",
    units=None,
    applications=None,
    doctypes=None,
    flag=None,
    first_decisions_only=False,
    exclude_multiunit=False,
)
def ltb_orders_per_100_units(inputs, context, params):
    k = ltb_order_count(inputs, context, params).value
    r = rate_per(k, params.get("units"), 100)
    r.diagnostics.update({"orders": k, "units": params.get("units")})
    return r


# Rates resting on fewer orders or renters than this are flagged low_confidence:
# their 95% range is wide, so ranks between such places should not be read.
MIN_ORDERS = 50
MIN_RENTERS = 1000


def _poisson_95(k: int) -> tuple[float, float]:
    """Approximate 95% range of a Poisson count (Byar's method; no SciPy needed)."""
    import math
    if k <= 0:
        return 0.0, 3.69
    lo = k * (1 - 1 / (9 * k) - 1.96 / (3 * math.sqrt(k))) ** 3
    k1 = k + 1
    hi = k1 * (1 - 1 / (9 * k1) + 1.96 / (3 * math.sqrt(k1))) ** 3
    return lo, hi


def _order_period(con, context) -> str:
    """First and last order date in the window (Toronto local dates)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    sql = "SELECT MIN(event_time), MAX(event_time) FROM events WHERE source='ltb_orders'"
    args = []
    for key, op in (("start", ">="), ("end", "<")):
        if context.get(key):
            sql += f" AND event_time {op} ?"
            args.append(context[key])
    first, last = con.execute(sql, args).fetchone()
    if not first:
        return "no"
    local = lambda t: datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(  # noqa: E731
        ZoneInfo("America/Toronto")).date().isoformat()
    return f"{local(first)} to {local(last)}"


# --------------------------------------------------------------------------------------
# Measures over the order-PDF detail events (NLP phase, etl/pipelines/ltb_order_details.py).
# Every detail event carries payload.weight: 1 in a full run; in the sample run the number of
# orders in its application family that it stands for (L2 is oversampled). Shares and
# totals below are therefore weighted, and say how many PDFs they rest on.

def _detail_keep(p, params):
    wanted = set(params.get("applications") or [])
    if wanted and not wanted & set(p.get("applications") or []):
        return False
    if params.get("exclude_multiunit") and p.get("multiunit"):
        return False
    if params.get("only_multiunit") and not p.get("multiunit"):
        return False
    return bool(p.get("parsed"))


def _matches(value, target):
    if isinstance(value, list):
        return target in value
    return value == target


def _wilson(k_w: float, n_w: float, n_eff: float) -> list[float]:
    """95% Wilson interval for a weighted share, using the effective sample size."""
    import math
    if n_w <= 0 or n_eff <= 0:
        return [0.0, 1.0]
    p, z = k_w / n_w, 1.96
    d = 1 + z * z / n_eff
    c = (p + z * z / (2 * n_eff)) / d
    h = z * math.sqrt(p * (1 - p) / n_eff + z * z / (4 * n_eff * n_eff)) / d
    return [round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)]


@register(
    "ltb_detail_share",
    source="ltb_order_details", modality="ltb_order_detail",
    description="Weighted share of orders (read from the order PDF) where params.field equals "
                "params.value, among orders where the field is known. Examples: field=tenantpresent "
                "value=false (tenant absent at the hearing); field=outcome value=eviction; "
                "field=grounds value=ownuse (list field: contains). params.not_in (a list) instead "
                "counts orders whose field is none of the listed values, e.g. the 'other outcomes' "
                "remainder, so no consumer has to subtract shares itself. Filters: applications, "
                "exclude_multiunit, only_multiunit.",
    field="outcome", value="eviction", applications=None, not_in=None,
    exclude_multiunit=True, only_multiunit=False,
)
def ltb_detail_share(inputs, context, params):
    field, target = params["field"], params["value"]
    rows = [e["payload"] for e in inputs if _detail_keep(e["payload"], params)]
    known = [p for p in rows if p.get(field) is not None]
    if not known:
        return MeasureResult(None, diagnostics={"pdfs": len(rows), "reason": f"{field} not found in any PDF"})
    w = [float(p.get("weight") or 1) for p in known]
    not_in = params.get("not_in")
    hit = (lambda v: v not in not_in) if not_in else (lambda v: _matches(v, target))
    n_w, k_w = sum(w), sum(wi for wi, p in zip(w, known) if hit(p.get(field)))
    n_eff = n_w * n_w / sum(wi * wi for wi in w)
    share = k_w / n_w
    return MeasureResult(
        round(share, 4), confidence=0.5 if len(known) < 30 else 1.0,
        diagnostics={"field": field, "value": target if not not_in else {"not_in": not_in}, "pdfs_used": len(known), "pdfs_in_window": len(rows),
                     "field_found_share": round(len(known) / len(rows), 4) if rows else None,
                     "weighted_orders": round(n_w, 1), "range_95": _wilson(k_w, n_w, n_eff),
                     "low_confidence": len(known) < 30})


@register(
    "ltb_detail_median",
    source="ltb_order_details", modality="ltb_order_detail",
    description="Weighted median of a number read from the order PDFs (params.field: arrears, rent, "
                "units, agi), with the 25th and 75th percentiles. Filters as ltb_detail_share.",
    field="arrears", applications=None, exclude_multiunit=True, only_multiunit=False,
)
def ltb_detail_median(inputs, context, params):
    field = params["field"]
    rows = [e["payload"] for e in inputs if _detail_keep(e["payload"], params)]
    vals = sorted((float(p[field]), float(p.get("weight") or 1)) for p in rows if p.get(field) is not None)
    if not vals:
        return MeasureResult(None, diagnostics={"pdfs": len(rows), "reason": f"{field} not found"})
    total = sum(w for _, w in vals)

    def q(frac):
        acc = 0.0
        for v, w in vals:
            acc += w
            if acc >= frac * total:
                return round(v, 2)
        return round(vals[-1][0], 2)

    return MeasureResult(q(0.5), confidence=0.5 if len(vals) < 30 else 1.0,
                         diagnostics={"field": field, "p25": q(0.25), "p75": q(0.75), "pdfs_used": len(vals),
                                      "pdfs_in_window": len(rows), "low_confidence": len(vals) < 30})


@register(
    "ltb_units_affected",
    source="ltb_order_details", modality="ltb_order_detail",
    description="Rental units listed in the 'Units affected' schedule of building-wide orders "
                "(partner request, 2026-11): total units, orders, and orders whose schedule could "
                "not be read. Optional params.applications (e.g. [\"L5\"] for above-guideline increases).",
    applications=None,
)
def ltb_units_affected(inputs, context, params):
    wanted = set(params.get("applications") or [])
    rows = [e["payload"] for e in inputs if e["payload"].get("multiunit") and e["payload"].get("parsed")
            and (not wanted or wanted & set(e["payload"].get("applications") or []))]
    counted = [p["units"] for p in rows if p.get("units")]
    agi = [p["agi"] for p in rows if p.get("agi") is not None]
    return MeasureResult(
        sum(counted), confidence=round(len(counted) / len(rows), 3) if rows else None,
        diagnostics={"orders": len(rows), "orders_with_unit_count": len(counted),
                     "orders_schedule_unread": len(rows) - len(counted),
                     "median_units_per_order": sorted(counted)[len(counted) // 2] if counted else None,
                     "median_agi_percent": sorted(agi)[len(agi) // 2] if agi else None,
                     "note": "units are counted from the order's schedule; unit numbers are never stored"})


@register(
    "ltb_detail_count",
    source="ltb_order_details", modality="ltb_order_detail",
    description="Estimated number of orders (weighted) whose PDF shows params.field = params.value, "
                "e.g. field=grounds value=ownuse (landlord's own use) or value=renovation "
                "(demolition, conversion or major repairs: 'renoviction' grounds).",
    field="grounds", value="ownuse", applications=None, exclude_multiunit=True, only_multiunit=False,
)
def ltb_detail_count(inputs, context, params):
    rows = [e["payload"] for e in inputs if _detail_keep(e["payload"], params)]
    hits = [p for p in rows if _matches(p.get(params["field"]), params["value"])]
    est = sum(float(p.get("weight") or 1) for p in hits)
    return MeasureResult(round(est), confidence=0.5 if len(hits) < 10 else 1.0,
                         diagnostics={"pdfs_matching": len(hits), "pdfs_in_window": len(rows),
                                      "estimate": "weighted" if any((p.get("weight") or 1) != 1 for p in rows) else "exact"})


# --------------------------------------------------------------------------------------
# Big Picture context measures: datasets other pods own (payload.ownerpod), read by thin
# Pod 1 readers. One registered calculator per event type, like Pod 1's own measures.

@register(
    "service_request_count",
    source="sr311_tenant", modality="service_request",
    description="311 service requests of tenant-relevant types (Pod 4's dataset). params.kinds "
                "limits to propertystandards, heat, cooling, multitenant (default: all four).",
    kinds=None,
)
def service_request_count(inputs, context, params):
    kinds = set(params.get("kinds") or [])
    n = sum(1 for e in inputs if not kinds or e["payload"].get("kind") in kinds)
    return MeasureResult(n, diagnostics={"kinds": sorted(kinds) or "all", "requests_in_window": len(inputs)})


@register(
    "building_score",
    source="rentsafeto_evaluations", modality="building_evaluation",
    description="RentSafeTO evaluations in the window (Pods 3/4's dataset): unit-weighted mean "
                "building score, and the share of buildings scoring under params.threshold "
                "(default 60, the band that triggers a full audit).",
    threshold=60,
)
def building_score(inputs, context, params):
    rows = [e["payload"] for e in inputs if e["payload"].get("score") is not None]
    if not rows:
        return MeasureResult(None, diagnostics={"evaluations": 0})
    w = [max(1, p.get("units") or 1) for p in rows]
    mean = sum(p["score"] * wi for p, wi in zip(rows, w)) / sum(w)
    low = sum(1 for p in rows if p["score"] < params["threshold"])
    return MeasureResult(round(mean, 1), diagnostics={
        "evaluations": len(rows), "units": sum(w), "below_threshold": low,
        "share_below_threshold": round(low / len(rows), 4), "threshold": params["threshold"]})


@register(
    "shelter_occupancy",
    source="shelter_occupancy", modality="shelter_day",
    description="Shelter use in the window (Pod 2's dataset, Pod 2's rule): sum(occupied) / "
                "sum(capacity) across days, and mean occupied per night. params.sector "
                "(families, men, women, youth, mixed adult) and params.unit (beds | rooms).",
    sector=None, unit=None,
)
def shelter_occupancy(inputs, context, params):
    rows = [e["payload"] for e in inputs
            if (not params.get("sector") or e["payload"].get("sector") == params["sector"])
            and (not params.get("unit") or e["payload"].get("unit") == params["unit"])]
    days = {e["event_time"] for e in inputs}
    if not rows or not days:
        return MeasureResult(None, diagnostics={"days": 0})
    occ, cap = sum(p["occupied"] for p in rows), sum(p["capacity"] for p in rows)
    return MeasureResult(round(occ / cap, 4) if cap else None, diagnostics={
        "days": len(days), "mean_occupied_per_night": round(occ / len(days), 1),
        "mean_refugee_occupied_per_night": round(sum(p.get("refugee") or 0 for p in rows) / len(days), 1),
        "rule": "sum(occupied)/sum(capacity), never a mean of program rates (Pod 2)"})


@register(
    "demolition_units",
    source="rental_demolition", modality="rental_demolition",
    description="Rental homes approved for demolition in the window (Pods 3/4's dataset): total, "
                "affordable, and replaced, from City Council approvals.",
)
def demolition_units(inputs, context, params):
    s = lambda k: sum(e["payload"].get(k) or 0 for e in inputs)  # noqa: E731
    return MeasureResult(s("demolished"), diagnostics={"files": len(inputs), "affordable": s("affordable"),
                                                       "replaced": s("replaced")})
