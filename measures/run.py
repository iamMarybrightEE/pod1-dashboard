"""Call a registered measure from the command line.

    python -m measures.run --list
    python -m measures.run ltb_order_count --site ward_07 --start 2026-01-01 --end 2026-02-01
    python -m measures.run ltb_order_count --param applications='["L1"]'
    python -m measures.run census_value --site ward_07 --param field='"lowincome"'
    python -m measures.run ltb_order_count --zone 022
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from etl.db import connect
from etl.events import toronto_to_utc

from . import library  # noqa: F401
from .registry import REGISTRY, calculate


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m measures.run")
    p.add_argument("key", nargs="?")
    p.add_argument("--list", action="store_true")
    p.add_argument("--site")
    p.add_argument("--zone", help="neighbourhood code, e.g. 022")
    p.add_argument("--start", help="local Toronto date, e.g. 2026-01-01")
    p.add_argument("--end", help="local Toronto date (exclusive)")
    p.add_argument("--param", action="append", default=[], help="name=JSON value")
    a = p.parse_args(argv)
    if a.list or not a.key:
        for m in REGISTRY.values():
            print(f"{m.key:24} {m.source}/{m.modality}\n    {m.description}")
        return 0
    ctx = {"site_id": a.site, "zone": a.zone,
           "start": toronto_to_utc(a.start) if a.start else None,
           "end": toronto_to_utc(a.end) if a.end else None}
    params = {k: json.loads(v) for k, v in (s.split("=", 1) for s in a.param)}
    print(json.dumps({"measure": a.key, "context": ctx, "params": params,
                      **asdict(calculate(connect(), a.key, ctx, params))}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
