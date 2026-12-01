"""Seed unique synthetic users in an isolated benchmark database."""

import argparse
import os
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import insert, select

from services.common.db import make_database
from services.users.models import Account, ProfileRow


def user_id(run_id: str, index: int) -> str:
    return str(uuid5(NAMESPACE_URL, f"gastrogid-benchmark:{run_id}:{index}"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--users", type=int, choices=range(1, 1001), default=1000, metavar="[1–1000]")
    args = parser.parse_args()
    if os.getenv("GASTRO_BENCHMARK") != "isolated" or os.getenv("APP_ENV") != "test":
        parser.error("Run only inside the isolated benchmark stack")
    if not os.environ.get("USERS_DATABASE_URL", "").startswith("postgresql+psycopg://users:"):
        parser.error("Expected the Docker benchmark database")
    _, session_factory = make_database("USERS_DATABASE_URL", "")
    run_ids = [user_id(args.run_id, index) for index in range(args.users)]
    with session_factory.begin() as session:
        existing = set(session.scalars(select(Account.id).where(Account.id.in_(run_ids))))
        missing = [key for key in run_ids if key not in existing]
        if missing:
            session.execute(insert(Account), [{"id": key, "email": f"bench-{key}@example.test",
                            "password_hash": "disabled-benchmark-account", "role": "user"} for key in missing])
            session.execute(insert(ProfileRow), [{"user_id": key} for key in missing])
    print(f"Synthetic benchmark profiles ready: {args.users}")


if __name__ == "__main__":
    main()
