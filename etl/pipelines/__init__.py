"""Pipeline registry: name -> module exposing SOURCE and run(con, refresh, limit)."""
from importlib import import_module

PIPELINES = {
    "ltb_orders": "etl.pipelines.ltb_orders",
    "neighbourhood_profiles": "etl.pipelines.neighbourhood_profiles",
    "ltb_order_details": "etl.pipelines.ltb_order_details",
    # Big Picture context: thin Pod 1 readers of datasets other pods own (credited in
    # payload.ownerpod). Used until those pods share their events tables.
    "rentsafeto_evaluations": "etl.pipelines.rentsafeto_evaluations",
    "sr311_tenant": "etl.pipelines.sr311_tenant",
    "shelter_occupancy": "etl.pipelines.shelter_occupancy",
    "rental_demolition": "etl.pipelines.rental_demolition",
}
# Pipelines `python -m etl.run all` skips: the PDF/NLP run downloads every order PDF
# (hours), so it is started on its own, usually with --sample first.
NOT_IN_ALL = {"ltb_order_details"}


def get(name: str):
    if name not in PIPELINES:
        raise KeyError(f"unknown pipeline {name!r}; choose from {sorted(PIPELINES)}")
    return import_module(PIPELINES[name])
