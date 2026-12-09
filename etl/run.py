"""Command line entry point.

    python -m etl.run init-db
    python -m etl.run geo-setup [--refresh]
    python -m etl.run ltb_orders [--refresh] [--limit N]
    python -m etl.run neighbourhood_profiles [--refresh]
    python -m etl.run ltb_order_details [--sample]   (order PDFs -> detail events; not part of `all`)
    python -m etl.run nlp-review              (sheet for checking the PDF extraction by hand)
    python -m etl.run all
    python -m etl.run validate [source ...]
    python -m etl.run sample [source ...]     (one source row + its event, for report section 4)

Each pipeline run writes its stats to reports/run_logs/ for the report.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from . import geo, validate
from .config import DB_PATH, ROOT
from .db import connect, init_db
from .pipelines import NOT_IN_ALL, PIPELINES, get

LOG_DIR = ROOT / "reports" / "run_logs"


def _dump(name: str, stats: dict) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = LOG_DIR / f"{name}_{stamp}.json"
    path.write_text(json.dumps(stats, indent=2, default=str))
    print(json.dumps(stats, indent=2, default=str))
    print(f"\nlog written: {path.relative_to(ROOT)}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m etl.run")
    p.add_argument("command", help=f"init-db | geo-setup | all | validate | {' | '.join(PIPELINES)}")
    p.add_argument("sources", nargs="*", help="sources to validate (default: all)")
    p.add_argument("--refresh", action="store_true", help="re-download source files")
    p.add_argument("--limit", type=int, help="only process the first N source rows (testing)")
    p.add_argument("--sample", action="store_true",
                   help="ltb_order_details: building-wide orders + a stratified 1,000 only")
    a = p.parse_args(argv)

    con = connect()
    init_db(con)

    if a.command == "init-db":
        print(f"events table ready at {DB_PATH}")
    elif a.command == "geo-setup":
        _dump("geo_setup", geo.setup_reference(refresh=a.refresh))
    elif a.command == "validate":
        sources = a.sources or list(PIPELINES)   # validation covers every pipeline, PDF details included
        out = {s: validate.summarize(con, s) for s in sources}
        if "ltb_orders" in sources and out["ltb_orders"].get("events"):
            raw = get("ltb_orders").extract()
            out["ltb_orders"]["pii_scan"] = validate.pii_scan_ltb(con, raw)
            out["ltb_orders"]["ward_consistency"] = validate.ward_consistency(con, "ltb_orders")
            out["ltb_orders"]["municipality_agreement"] = validate.ltb_municipality_agreement(raw)
            sheet = validate.ltb_spotcheck_sheet(con, raw)
            out["ltb_orders"]["spotcheck_sheet"] = str(sheet.relative_to(ROOT)) if sheet else None
        _dump("validate", out)
    elif a.command == "sample":
        from .samples import sample
        for s in a.sources or list(PIPELINES):
            print(json.dumps(sample(con, s), indent=2, ensure_ascii=False))
    elif a.command == "nlp-review":
        sheet = get("ltb_order_details").review_sheet(con)
        print(f"review sheet written: {sheet}")
    elif a.command == "all":
        for name in PIPELINES:
            if name not in NOT_IN_ALL:
                _dump(name, get(name).run(con, refresh=a.refresh, limit=a.limit))
    elif a.command == "ltb_order_details":
        _dump(a.command, get(a.command).run(con, refresh=a.refresh, limit=a.limit, sample=a.sample))
    elif a.command in PIPELINES:
        _dump(a.command, get(a.command).run(con, refresh=a.refresh, limit=a.limit))
    else:
        p.error(f"unknown command {a.command!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
