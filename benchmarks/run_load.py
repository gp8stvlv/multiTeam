"""Measure a Docker gateway with isolated synthetic users and a fixture model."""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
from math import ceil
import json
import os
import platform
import sys
from time import perf_counter
from uuid import uuid4

import httpx

from benchmarks.model_fixture import MODEL
from benchmarks.seed_load_users import user_id
from services.common.security import Principal, create_access_token


RECOMMENDATIONS = "/api/v1/recommendations"
TERMINAL = {"completed", "failed"}
MEAL = {"mode": "meal_plan", "query": "Хинкали", "max_options": 1}
NATIVE_PORTS = {"catalog": 18101, "users": 18102, "recommendations": 18103, "fixture": 18104}


def ms(seconds):
    return round(seconds * 1_000, 2)


def latencies(values):
    if not values:
        return None
    values = sorted(values)
    return {f"p{percent}": values[ceil(percent / 100 * len(values)) - 1] for percent in (50, 95, 100)}


def bearer(principal):
    return {"Authorization": "Bearer " + create_access_token(principal, lifetime_seconds=900)}


async def browse(client, headers):
    started = perf_counter()
    try:
        response = await client.get("/api/v1/restaurants?limit=5", headers=headers)
        return str(response.status_code), ms(perf_counter() - started)
    except httpx.HTTPError as err:
        return type(err).__name__, ms(perf_counter() - started)


async def request_recommendation(client, headers, wait):
    started = perf_counter()
    entry = {}
    try:
        response = await client.post(RECOMMENDATIONS, json=MEAL,
                                     headers={**headers, "Idempotency-Key": str(uuid4())})
        entry = {"admission": str(response.status_code), "post_ms": ms(perf_counter() - started)}
        if response.status_code != 202:
            if response.headers.get("Content-Type", "").startswith("application/json"):
                entry["code"] = response.json().get("code")
            return entry
        job = response.json()
        while job["status"] not in TERMINAL and perf_counter() - started < wait:
            await asyncio.sleep(float(response.headers.get("Retry-After", "2")))
            response = await client.get(RECOMMENDATIONS + "/" + job["id"], headers=headers)
            response.raise_for_status()
            job = response.json()
        entry["get_ms"] = ms(perf_counter() - started)
        entry["status"] = job["status"]
        if job["status"] in TERMINAL:
            entry["job"] = job
        return entry
    except (httpx.HTTPError, ValueError, KeyError) as err:
        return {**entry, "error": type(err).__name__}


async def get_trace(client, admin, job):
    try:
        response = await client.get(f"{RECOMMENDATIONS}/{job['id']}/trace", headers=admin)
        response.raise_for_status()
        records = response.json()["runs"]
        first = min((datetime.fromisoformat(row["started_at"]) for row in records), default=None)
        calls = 0
        for row in records:
            if "; llm_calls=" in row["summary"]:
                calls += int(row["summary"].rsplit("; llm_calls=", 1)[1])
        return {"enqueue_to_first_trace_ms": ms((first - datetime.fromisoformat(job["created_at"])).total_seconds()) if first else None,
                "llm_calls": calls, "provider_input_tokens": sum(row["input_tokens"] for row in records),
                "provider_output_tokens": sum(row["output_tokens"] for row in records),
                "hit": any(row["summary"] == "recommendation_cache=hit; llm_calls=0" for row in records)}
    except (httpx.HTTPError, ValueError, KeyError):
        return None


async def recommendations(client, users, admin, wait):
    started = perf_counter()
    entries = await asyncio.gather(*(request_recommendation(client, headers, wait) for headers in users))
    seconds = perf_counter() - started
    jobs = [entry["job"] for entry in entries if "job" in entry]
    traces = await asyncio.gather(*(get_trace(client, admin, job) for job in jobs))
    observed = [trace for trace in traces if trace is not None]
    outcomes = Counter(entry.get("status") or entry.get("error") or "not_admitted" for entry in entries)
    result_outcomes = Counter((job.get("result") or {}).get("outcome") or (job.get("error") or {}).get("code") or "missing" for job in jobs)
    admitted = Counter(entry.get("admission") or entry.get("error") or "unknown" for entry in entries)
    return {
        "virtual_users": len(users), "wall_time_s": round(seconds, 2),
        "admission_status_counts": dict(admitted),
        "nonadmission_codes": dict(Counter(entry.get("code") or "unspecified" for entry in entries if entry.get("admission") != "202")),
        "job_status_counts": dict(outcomes), "result_or_error_counts": dict(result_outcomes),
        "completed_per_s": round(outcomes["completed"] / seconds, 3),
        "admission_ms": latencies([entry["post_ms"] for entry in entries if "post_ms" in entry]),
        "client_completion_ms": latencies([entry["get_ms"] for entry in entries if entry.get("status") in TERMINAL]),
        "backend_completion_ms": latencies([ms((datetime.fromisoformat(job["updated_at"]) - datetime.fromisoformat(job["created_at"])).total_seconds()) for job in jobs]),
        "enqueue_to_first_trace_ms": latencies([trace["enqueue_to_first_trace_ms"] for trace in observed if trace["enqueue_to_first_trace_ms"] is not None]),
        "trace_records_read": len(observed), "cache_hits": sum(trace["hit"] for trace in observed),
        "total_fixture_llm_calls": sum(trace["llm_calls"] for trace in observed),
        "total_fixture_input_tokens": sum(trace["provider_input_tokens"] for trace in observed),
        "total_fixture_output_tokens": sum(trace["provider_output_tokens"] for trace in observed),
        "client_errors": dict(Counter(entry["error"] for entry in entries if "error" in entry)),
    }


async def run(args):
    users = [bearer(Principal(user_id(args.run_id, index)))
             for index in range(max(args.browse_users, args.recommendation_users, args.burst_users))]
    admin = bearer(Principal(str(uuid4()), role="admin"))
    limits = httpx.Limits(max_connections=args.connections, max_keepalive_connections=args.connections)
    scope = ("native FastAPI HTTP services and Docker PostgreSQL/pgvector, no Nginx gateway"
             if args.native else "isolated Docker Compose with actual HTTP gateway/services/PostgreSQL")
    metadata = {"scope": scope,
                "model": MODEL, "measured_at_utc": datetime.now(timezone.utc).isoformat(),
                "python": platform.python_version(), "http_connections": args.connections,
                "local_revision": args.revision, "queue_workers": args.workers, "queue_limit": args.queue_limit,
                "catalog": "synthetic bundled menus, deterministic test encoder", "maximum_poll_time_s": args.wait}
    hooks = {"request": [route_native_request]} if args.native else None
    base = "http://benchmark-services.invalid" if args.native else "http://gateway"
    fixture_port = NATIVE_PORTS["fixture"] if args.native else 8004
    async with httpx.AsyncClient(base_url=base, limits=limits, timeout=30, trust_env=False, event_hooks=hooks) as client:
        proof = await client.get(f"http://127.0.0.1:{fixture_port}/health")
        proof.raise_for_status()
        assert proof.json()["model"] == MODEL, "Benchmark must not run against a live model"
        metadata["fixture_delay_per_model_http_call_ms"] = proof.json()["delay_ms"]
        for service in ("catalog", "users", "recommendations"):
            (await client.get("/ready/" + service)).raise_for_status()
        report = {"configuration": metadata}
        if args.browse_users:
            print(f"Browse phase: {args.browse_users} virtual users", file=sys.stderr)
            started = perf_counter()
            wave = await asyncio.gather(*(browse(client, headers) for headers in users[:args.browse_users]))
            seconds = perf_counter() - started
            report["browse"] = {"virtual_users": args.browse_users, "wall_time_s": round(seconds, 2),
                "status_counts": dict(Counter(status for status, _ in wave)),
                "requests_per_s": round(len(wave)/seconds, 2), "latency_ms": latencies([value for _, value in wave])}
        if args.recommendation_users:
            print(f"Cold/warm recommendation phases: {args.recommendation_users} virtual users", file=sys.stderr)
            sample = users[:args.recommendation_users]
            report["cold_recommendations"] = await recommendations(client, sample, admin, args.wait)
            report["warm_recommendations"] = await recommendations(client, sample, admin, args.wait)
        if args.burst_users:
            print(f"Recommendation burst: {args.burst_users} virtual users", file=sys.stderr)
            # Separate query cache keys from the cold/warm exercise while retaining distinct users.
            burst_users = [bearer(Principal(user_id(args.run_id + "-burst", index))) for index in range(args.burst_users)]
            report["recommendation_burst"] = await recommendations(client, burst_users, admin, args.wait)
        return report


async def route_native_request(request):
    if request.url.host == "127.0.0.1":
        return
    path = request.url.path
    if path.startswith("/ready/"):
        service = path.removeprefix("/ready/")
        path = "/ready"
    elif path.startswith(RECOMMENDATIONS):
        service = "recommendations"
    else:
        service = "catalog"
    request.url = request.url.copy_with(host="127.0.0.1", port=NATIVE_PORTS[service], path=path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--queue-limit", type=int, required=True)
    parser.add_argument("--browse-users", type=int, choices=range(1001), default=1000, metavar="[0–1000]")
    parser.add_argument("--recommendation-users", type=int, choices=range(129), default=32, metavar="[0–128]")
    parser.add_argument("--burst-users", type=int, choices=range(1001), default=0, metavar="[0–1000]")
    parser.add_argument("--connections", type=int, choices=range(1, 257), default=128, metavar="[1–256]")
    parser.add_argument("--wait", type=int, choices=range(5, 241), default=120, metavar="[5–240]")
    parser.add_argument("--native", action="store_true", help="Use the fixed local ports of run_native_load.sh")
    args = parser.parse_args()
    if os.getenv("GASTRO_BENCHMARK") != "isolated" or os.getenv("APP_ENV") != "test":
        parser.error("Run only inside the fixture container of the isolated benchmark Docker stack")
    print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
