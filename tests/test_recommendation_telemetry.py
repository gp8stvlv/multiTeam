import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from services.recommendations.graph import RecommendationGraph
from services.recommendations.telemetry import LangfuseExporter


def attributes(span):
    return {entry["key"]: next(iter(entry["value"].values())) for entry in span["attributes"]}


def new_run(exporter):
    now = datetime.now(timezone.utc)
    return exporter.start(str(uuid4()), "manual", now - timedelta(milliseconds=75), now)


@pytest.mark.asyncio
async def test_exports_real_generation_usage_in_sanitized_otlp_tree():
    captured = []

    def receive(request):
        captured.append(json.loads(request.content))
        assert request.url.path == "/api/public/otel/v1/traces"
        assert request.headers["x-langfuse-ingestion-version"] == "4"
        assert request.headers["Authorization"] == "Basic cGs6c2s="
        return httpx.Response(200, json={})

    exporter = LangfuseExporter("https://example.test/api/public/otel/v1/traces", "pk", "sk",
                               model="glm-test", environment="staging",
                               transport=httpx.MockTransport(receive))
    obs = new_run(exporter)

    class FakeModel:
        async def ainvoke(self, messages):
            assert messages == ["SECRET PROMPT"]
            return SimpleNamespace(usage_metadata={"input_tokens": 180, "output_tokens": 17}, content="SECRET RESULT")

    async with httpx.AsyncClient() as client:
        graph = RecommendationGraph("SECRET TOKEN", obs.step, FakeModel(), client, observe_call=obs.model_call)

        async def call_twice(_):
            await graph.invoke(graph.model, ["SECRET PROMPT"])
            await graph.invoke(graph.model, ["SECRET PROMPT"])
            graph.metrics["tool_names"] = ["calculate_meal", "SECRET TOOL"]
            return {}

        await graph.traced("nutrition", call_twice, {})

    obs.finish(status="completed", outcome="ready")
    task = asyncio.create_task(exporter.run())
    try:
        await exporter.flush()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert exporter.failures == 0
    assert "SECRET" not in json.dumps(captured)
    assert len(captured) == 1
    root, generation1, generation2, step = captured[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    meta = attributes(root)
    assert meta["langfuse.observation.metadata.queue_ms"] == "75"
    assert meta["langfuse.observation.metadata.llm_calls"] == "2"
    assert meta["langfuse.observation.metadata.input_tokens"] == "360"
    assert meta["langfuse.observation.metadata.outcome"] == "ready"
    assert generation1["parentSpanId"] == generation2["parentSpanId"] == step["spanId"]
    assert step["parentSpanId"] == root["spanId"]
    assert attributes(step)["langfuse.observation.metadata.tools"] == "calculate_meal"
    assert attributes(generation1)["langfuse.observation.type"] == "generation"
    assert json.loads(attributes(generation1)["langfuse.observation.usage_details"]) == {"input": 180, "output": 17}


@pytest.mark.asyncio
async def test_queue_pressure_and_failed_export_do_not_break_run(caplog):
    exporter = LangfuseExporter("https://example.test/api/public/otel/v1/traces", "pk", "sk",
                               model="glm-test", environment="staging", queue_size=1,
                               transport=httpx.MockTransport(lambda _: httpx.Response(503, text="SECRET DETAIL")))
    obs = new_run(exporter)
    at = datetime.now(timezone.utc).isoformat()
    obs.step({"id": str(uuid4()), "agent": "coordinator", "status": "skipped", "started_at": at,
              "finished_at": at, "summary": "recommendation_cache=hit; llm_calls=0"})
    obs.finish(status="completed", outcome="ready")
    new_run(exporter).finish(status="failed", error_code="SECRET ERROR")
    queued = exporter.queue._queue[0][0]
    assert attributes(queued)["langfuse.observation.metadata.cache"] == "hit"
    assert exporter.dropped == 1
    task = asyncio.create_task(exporter.run())
    try:
        await exporter.flush()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert exporter.failures == 1 and "SECRET" not in caplog.text


def test_cloud_export_requires_opt_in_auth_and_https(monkeypatch):
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    assert LangfuseExporter.from_env() is None
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://example.test")
    assert LangfuseExporter.from_env() is None
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    assert LangfuseExporter.from_env().endpoint == "https://cloud.langfuse.com/api/public/otel/v1/traces"


@pytest.mark.parametrize("marker, expected", [
    ("recommendation_route=fast", "fast"),
    ("recommendation_route=fallback", "fallback"),
    ("recommendation_cache=hit", "cache"),
])
def test_emits_route_and_component_counts_without_trace_messages(marker, expected):
    exporter = LangfuseExporter("https://example.test/v1/traces", "pk", "sk", model="glm-test", environment="test")
    obs = new_run(exporter)
    at = datetime.now(timezone.utc).isoformat()
    obs.step({"id": str(uuid4()), "agent": "coordinator", "status": "skipped",
              "started_at": at, "finished_at": at, "summary": marker + "; llm_calls=0"})
    obs.step({"id": str(uuid4()), "agent": "search", "status": "completed", "started_at": at,
              "finished_at": at, "summary": "SECRET QUERY; component_candidates=2; llm_calls=1"})
    obs.finish(status="completed", outcome="ready")
    spans = exporter.queue.get_nowait()
    meta = attributes(spans[0])
    assert meta["langfuse.observation.metadata.route"] == expected
    assert meta["langfuse.observation.metadata.component_candidates"] == "2"
    assert "SECRET QUERY" not in json.dumps(spans)
