"""Measure registry: each measure is registered once, as an isolated calculator.

A calculator takes (inputs, context, params) and returns a MeasureResult with a
value plus optional confidence and diagnostics. Formulas live here only, never
in dashboards or notebooks, so they cannot drift between consumers.

    inputs   rows from the events table for the measure's source/modality,
             already filtered to the place and time window. Measures registered
             with site_filter=False receive every site and apportion themselves
             (census neighbourhoods that cross ward lines).
    context  {"site_id": "ward_07" | None, "zone": "022" | None (neighbourhood),
              "start": ISO UTC, "end": ISO UTC}
    params   measure-specific options, e.g. {"applications": ["L1"]}
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class MeasureResult:
    value: float | int | None
    confidence: float | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Measure:
    key: str
    source: str
    modality: str
    description: str
    calculator: Callable[[list[dict], dict, dict], MeasureResult]
    default_params: dict = field(default_factory=dict)
    site_filter: bool = True


REGISTRY: dict[str, Measure] = {}


def register(key: str, *, source: str, modality: str, description: str,
             site_filter: bool = True, **default_params):
    def deco(fn):
        if key in REGISTRY:
            raise ValueError(f"measure {key!r} already registered")
        REGISTRY[key] = Measure(key, source, modality, description, fn, default_params, site_filter)
        return fn
    return deco


def load_inputs(con: sqlite3.Connection, m: Measure, context: dict) -> list[dict]:
    sql = "SELECT * FROM events WHERE source=? AND modality=?"
    args: list = [m.source, m.modality]
    if context.get("site_id") and m.site_filter:
        sql += " AND site_id=?"
        args.append(context["site_id"])
    if context.get("zone"):
        sql += " AND zone=?"
        args.append(context["zone"])
    if context.get("start"):
        sql += " AND event_time>=?"
        args.append(context["start"])
    if context.get("end"):
        sql += " AND event_time<?"
        args.append(context["end"])
    rows = []
    for r in con.execute(sql, args):
        d = dict(r)
        for k in ("payload", "geo_json", "consent_scope"):
            d[k] = json.loads(d[k]) if d[k] else None
        rows.append(d)
    return rows


def calculate(con: sqlite3.Connection, key: str, context: dict, params: dict | None = None) -> MeasureResult:
    from . import library  # noqa: F401  (registers the measures)

    m = REGISTRY[key]
    p = {**m.default_params, **(params or {})}
    return m.calculator(load_inputs(con, m, context), context, p)
