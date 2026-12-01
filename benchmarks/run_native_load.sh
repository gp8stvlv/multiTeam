#!/usr/bin/env bash
# Native HTTP fallback when rebuilding Linux containers is unavailable.
set -euo pipefail
cd "$(dirname "$0")/.."

python=${GASTRO_BENCHMARK_PYTHON:-.venv/bin/python}
browse_users=${1:-1000}
recommendation_users=${2:-32}
burst_users=${3:-1000}
workers=${4:-4}
queue_limit=${5:-128}
for count in "$browse_users" "$recommendation_users" "$burst_users" "$workers" "$queue_limit"; do
    if [[ ! "$count" =~ ^(0|[1-9][0-9]{0,3})$ ]]; then
        echo 'Expected five integer arguments: browse_users recommendation_users burst_users workers queue_limit' >&2
        exit 2
    fi
done
if (( browse_users > 1000 || recommendation_users > 128 || burst_users > 1000 || workers < 1 || workers > 16 || queue_limit < 1 )); then
    echo 'Limits: browse and burst 0–1000, recommendations 0–128, workers 1–16, active queue 1–9999.' >&2
    exit 2
fi

config=$(mktemp -d)
run_id=$("$python" -c 'import uuid; print(uuid.uuid4().hex[:12])')
container="gastrogid-native-load-${run_id}"
children=()
cleanup() {
    for pid in "${children[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    for pid in "${children[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
    docker rm -fv "$container" >/dev/null 2>&1 || true
    rm -rf "$config"
}
trap cleanup EXIT

export APP_ENV=test GASTRO_BENCHMARK=isolated LANGFUSE_ENABLED=false PYTHONDONTWRITEBYTECODE=1
export AUTH_SECRET INTERNAL_TOKEN POSTGRES_PASSWORD
AUTH_SECRET=$("$python" -c 'import secrets; print(secrets.token_hex(32))')
INTERNAL_TOKEN=$("$python" -c 'import secrets; print(secrets.token_hex(32))')
POSTGRES_PASSWORD=$("$python" -c 'import secrets; print(secrets.token_hex(32))')
docker run -d --name "$container" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD \
    -v "$PWD/deploy/init-db.sh:/docker-entrypoint-initdb.d/10-databases.sh:ro" pgvector/pgvector:pg16 >&2
db_port=$(docker port "$container" 5432/tcp)
db_port=${db_port##*:}
export CATALOG_DATABASE_URL="postgresql+psycopg://catalog:${POSTGRES_PASSWORD}@127.0.0.1:${db_port}/catalog"
export USERS_DATABASE_URL="postgresql+psycopg://users:${POSTGRES_PASSWORD}@127.0.0.1:${db_port}/users"
export RECOMMENDATIONS_DATABASE_URL="postgresql+psycopg://recommendations:${POSTGRES_PASSWORD}@127.0.0.1:${db_port}/recommendations"
export CATALOG_URL=http://127.0.0.1:18101 USERS_URL=http://127.0.0.1:18102
export CATALOG_SEED_DEMO=true CATALOG_TEST_MODE=1 CATALOG_EMBEDDING_PROVIDER=test
export LLM_API_KEY=fixture-only LLM_MODEL=gastrogid-load-fixture LLM_BASE_URL=http://127.0.0.1:18104/v1
export RECOMMENDATIONS_WORKER_ENABLED=true RECOMMENDATIONS_CONCURRENCY="$workers" RECOMMENDATIONS_MAX_ACTIVE="$queue_limit"

"$python" - <<'PY'
import os
from time import sleep
from sqlalchemy import create_engine, text

for _ in range(90):
    try:
        for service in ("CATALOG", "USERS", "RECOMMENDATIONS"):
            engine = create_engine(os.environ[f"{service}_DATABASE_URL"], connect_args={"connect_timeout": 2})
            with engine.connect() as conn:
                conn.execute(text("select 1"))
            engine.dispose()
        break
    except Exception:
        sleep(0.5)
else:
    raise SystemExit("PostgreSQL benchmark instances did not start")
PY

launch() {
    "$python" -m uvicorn "$1" --host 127.0.0.1 --port "$2" --no-access-log > "$config/$2.log" 2>&1 &
    children+=("$!")
}
launch services.catalog.app:app 18101
launch services.users.app:app 18102
launch services.recommendations.app:app 18103
launch benchmarks.model_fixture:app 18104
if ! "$python" - <<'PY'
from time import sleep
from urllib.request import urlopen

urls = [f"http://127.0.0.1:{port}/ready" for port in (18101, 18102, 18103)] + ["http://127.0.0.1:18104/health"]
for _ in range(80):
    try:
        for url in urls:
            with urlopen(url, timeout=2) as response:
                assert response.status == 200
        break
    except OSError:
        sleep(0.5)
else:
    raise SystemExit("Native benchmark applications did not start")
PY
then
    cat "$config"/*.log >&2
    exit 1
fi

profile_count=$(( browse_users > recommendation_users ? browse_users : recommendation_users ))
if (( profile_count > 0 )); then
    "$python" -m benchmarks.seed_load_users --run-id "$run_id" --users "$profile_count" >&2
fi
if (( burst_users > 0 )); then
    "$python" -m benchmarks.seed_load_users --run-id "${run_id}-burst" --users "$burst_users" >&2
fi
revision=$(git rev-parse --short HEAD)
if [[ -n "$(git status --porcelain)" ]]; then revision="${revision}+working-tree"; fi
if ! "$python" -m benchmarks.run_load --native --run-id "$run_id" --revision "$revision" --workers "$workers" --queue-limit "$queue_limit" \
    --browse-users "$browse_users" --recommendation-users "$recommendation_users" --burst-users "$burst_users"; then
    cat "$config"/*.log >&2
    exit 1
fi
"$python" - "$config" <<'PY' >&2
from collections import Counter
from pathlib import Path
import re
import sys

for path in sorted(Path(sys.argv[1]).glob("*.log")):
    errors = Counter(re.findall(r"^((?:sqlalchemy|psycopg|httpx)\.[a-z_.]+[A-Z]\w+):", path.read_text(), re.MULTILINE))
    if errors:
        print(f"Benchmark service {path.stem} exceptions: {dict(errors)}")
PY
