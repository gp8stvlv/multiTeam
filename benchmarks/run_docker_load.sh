#!/usr/bin/env bash
# Runs an isolated synthetic benchmark and removes only its temporary Compose project.
set -euo pipefail
cd "$(dirname "$0")/.."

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
run_id=$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')
project="gastrogid-load-${run_id}"
export GASTRO_BENCHMARK_ENV="$config/.env"
docker_cmd=(docker compose --project-name "$project" --env-file "$GASTRO_BENCHMARK_ENV" -f compose.yaml -f benchmarks/compose.load.yaml)
cleanup() {
    "${docker_cmd[@]}" down --volumes --timeout 10 >&2 || true
    rm -f "$GASTRO_BENCHMARK_ENV" "$config/.env.example"
    rmdir "$config"
}
trap cleanup EXIT

cp .env.example "$config/.env.example"
python3 - "$config" "$workers" "$queue_limit" <<'PY'
from pathlib import Path
import sys

from scripts.configure import configure

directory, workers, limit = sys.argv[1:]
env = configure(Path(directory))
settings = {"RECOMMENDATIONS_CONCURRENCY": workers, "RECOMMENDATIONS_MAX_ACTIVE": limit}
lines = [line for line in env.read_text().splitlines() if line.partition("=")[0] not in settings]
lines += [f"{key}={value}" for key, value in settings.items()]
env.write_text("\n".join(lines) + "\n")
PY
revision=$(git rev-parse --short HEAD)
if [[ -n "$(git status --porcelain)" ]]; then revision="${revision}+working-tree"; fi
build_args=()
if [[ -n "${GASTRO_BENCHMARK_PIP_INDEX_URL:-}" ]]; then
    build_args=(--build-arg "PIP_INDEX_URL=$GASTRO_BENCHMARK_PIP_INDEX_URL")
fi
"${docker_cmd[@]}" build "${build_args[@]}" catalog users recommendations >&2
"${docker_cmd[@]}" up -d --no-build --wait --wait-timeout 150 >&2
profile_count=$(( browse_users > recommendation_users ? browse_users : recommendation_users ))
if (( profile_count > 0 )); then
    "${docker_cmd[@]}" exec -T users python -m benchmarks.seed_load_users --run-id "$run_id" --users "$profile_count" >&2
fi
if (( burst_users > 0 )); then
    "${docker_cmd[@]}" exec -T users python -m benchmarks.seed_load_users --run-id "${run_id}-burst" --users "$burst_users" >&2
fi
"${docker_cmd[@]}" exec -T model-fixture python -m benchmarks.run_load \
    --run-id "$run_id" --revision "$revision" --workers "$workers" --queue-limit "$queue_limit" \
    --browse-users "$browse_users" --recommendation-users "$recommendation_users" --burst-users "$burst_users"
