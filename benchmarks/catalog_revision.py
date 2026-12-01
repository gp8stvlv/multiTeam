"""Compare the old full scan and the current PostgreSQL revision read."""
import argparse
import json
import os
from statistics import median, quantiles
from time import perf_counter

from sqlalchemy import func, select

from services.catalog.models import MenuItemRow, RestaurantRow
from services.catalog.revision import catalog_data_fingerprint, recommendation_revision, revision_settings
from services.common.db import make_database


def elapsed_ms(factory, calculate, model):
    started = perf_counter()
    with factory() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        calculate(session, model)
    return (perf_counter() - started) * 1000


def summary(times):
    return {"p50_ms": round(median(times), 3), "p95_ms": round(quantiles(times, n=20, method="inclusive")[18], 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", default=50, type=int, choices=range(5, 101), metavar="5..100")
    args = parser.parse_args()
    if not os.getenv("CATALOG_DATABASE_URL", "").startswith("postgresql"):
        parser.error("a catalog PostgreSQL database is required")
    engine, factory = make_database("CATALOG_DATABASE_URL", "")
    model = os.getenv("CATALOG_EMBEDDING_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    try:
        with factory() as session:
            restaurants = session.scalar(select(func.count()).select_from(RestaurantRow))
            items = session.scalar(select(func.count()).select_from(MenuItemRow))
        methods = [("full_sha256", catalog_data_fingerprint), ("transaction_counter", recommendation_revision)]
        timings = {name: [] for name, _ in methods}
        for _, calculate in methods:
            elapsed_ms(factory, calculate, model)
        for index in range(args.iterations):
            order = methods if index % 2 == 0 else methods[::-1]
            for name, calculate in order:
                timings[name].append(elapsed_ms(factory, calculate, model))
        print(json.dumps({"iterations": args.iterations, "restaurants": restaurants, "menu_items": items,
                          "revision_config": revision_settings(model),
                          **{name: summary(times) for name, times in timings.items()}}, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
