"""Opt-in, bounded export of operational metadata to Langfuse over OTLP/HTTP."""

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx


logger = logging.getLogger(__name__)
STEPS = {"coordinator", "search", "nutrition", "planner", "validator"}
TOOLS = {"search_menu", "restaurant_reviews", "calculate_meal"}
OUTCOMES = {"ready", "no_matches", "needs_clarification"}
ERROR_CODES = {
    "dependency_unavailable", "tool_request_rejected", "model_invalid_output",
    "model_missing_tool_call", "nutrition_inspection_failed", "llm_not_configured",
    "recommendation_timeout", "recommendation_failed",
}
MAX_SPANS_PER_RUN = 80


def _label(value: str, default: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9_.+:/-]{1,100}", value) else default


def _nanos(value: datetime | str) -> int:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    elapsed = value - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ((elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds) * 1000


def _attributes(values: dict) -> list[dict]:
    return [{"key": key, "value": {"intValue": str(value)} if isinstance(value, int)
             else {"stringValue": value}} for key, value in values.items()]


def _span(trace_id, span_id, name, started, finished, attrs, *, parent=None, failed=False):
    return {"traceId": trace_id, "spanId": span_id, "name": name, "kind": 1,
            "startTimeUnixNano": str(started), "endTimeUnixNano": str(max(started, finished)),
            "attributes": _attributes(attrs), "status": {"code": 2 if failed else 1},
            **({"parentSpanId": parent} if parent else {})}


class RunObservation:
    def __init__(self, exporter, run_id, trigger: str, queued_at: datetime, started_at: datetime):
        self.exporter = exporter
        self.trace_id = UUID(run_id).hex
        self.root_id = uuid4().hex[:16]
        self.trigger = trigger if trigger in {"manual", "proactive"} else "unknown"
        self.started = _nanos(started_at)
        self.queue_ms = max(0, (self.started - _nanos(queued_at)) // 1_000_000)
        self.spans: list[dict] = []
        self.step_ids: set[str] = set()
        self.cache = "miss_or_disabled"
        self.route = "full"
        self.component_candidates = 0
        self.calls = self.input_tokens = self.output_tokens = 0
        self.finished = False

    def step(self, record: dict):
        role = record.get("agent")
        if role not in STEPS:
            return
        summary = record.get("summary", "")
        if record.get("status") == "skipped" and summary in {
            "recommendation_cache=hit; llm_calls=0", "recommendation_cache=invalidated; llm_calls=0",
        }:
            self.cache = "hit" if summary.startswith("recommendation_cache=hit;") else "invalidated"
        if record.get("status") == "skipped" and summary in {
            "recommendation_route=fast; llm_calls=0", "recommendation_route=fallback; llm_calls=0",
        }:
            self.route = "fast" if summary.startswith("recommendation_route=fast;") else "fallback"
        if role == "search" and (match := re.search(r"; component_candidates=([1-3])(?:;|$)", summary)):
            self.component_candidates = max(self.component_candidates, int(match[1]))
        if len(self.spans) >= MAX_SPANS_PER_RUN:
            return
        status = record.get("status")
        if status not in {"completed", "failed", "skipped"}:
            status = "unknown"
        span_id = UUID(record["id"]).hex[:16]
        attrs = {"langfuse.observation.type": "agent" if role != "validator" else "guardrail",
                 "langfuse.environment": self.exporter.environment,
                 "langfuse.observation.metadata.status": status,
                 "langfuse.observation.metadata.tools": ",".join(t for t in record.get("tool_names", []) if t in TOOLS)}
        self.spans.append(_span(self.trace_id, span_id, role, _nanos(record["started_at"]),
                                _nanos(record["finished_at"]), attrs, parent=self.root_id, failed=status == "failed"))
        self.step_ids.add(span_id)

    def model_call(self, step_id: str, role: str, started: int, finished: int, usage: dict, failed: bool):
        values = {key: max(0, value) if isinstance(value, int) and not isinstance(value, bool) else 0
                  for key, value in (("input", usage.get("input_tokens")), ("output", usage.get("output_tokens")))}
        self.calls += 1
        self.input_tokens += values["input"]
        self.output_tokens += values["output"]
        if role not in STEPS or len(self.spans) >= MAX_SPANS_PER_RUN:
            return
        attrs = {"langfuse.observation.type": "generation", "langfuse.observation.model.name": self.exporter.model,
                 "langfuse.environment": self.exporter.environment}
        if usage:
            attrs["langfuse.observation.usage_details"] = json.dumps(values, separators=(",", ":"))
        self.spans.append(_span(self.trace_id, uuid4().hex[:16], role + " LLM", started, finished, attrs,
                                parent=UUID(step_id).hex[:16], failed=failed))

    def finish(self, *, status: str, outcome: str | None = None, error_code: str | None = None):
        if self.finished:
            return
        self.finished = True
        ended = time.time_ns()
        failed = status == "failed"
        values = {"trigger": self.trigger, "status": "failed" if failed else "completed", "cache": self.cache,
                  "route": "cache" if self.cache == "hit" else self.route,
                  "component_candidates": self.component_candidates,
                  "queue_ms": self.queue_ms, "processing_ms": max(0, (ended - self.started) // 1_000_000),
                  "llm_calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens}
        if failed:
            values["error_code"] = error_code if error_code in ERROR_CODES else "other"
        elif outcome in OUTCOMES:
            values["outcome"] = outcome
        attrs = {"langfuse.trace.name": "recommendation", "langfuse.observation.type": "chain",
                 "langfuse.environment": self.exporter.environment,
                 **{"langfuse.observation.metadata." + key: value for key, value in values.items()}}
        root = _span(self.trace_id, self.root_id, "recommendation", self.started, ended, attrs, failed=failed)
        for span in self.spans:
            if span["parentSpanId"] not in self.step_ids:
                span["parentSpanId"] = self.root_id
        self.exporter.submit([root, *self.spans])


class LangfuseExporter:
    def __init__(self, endpoint: str, public_key: str, secret_key: str, *, model: str, environment: str,
                 queue_size: int = 256, transport: httpx.AsyncBaseTransport | None = None):
        self.endpoint, self.auth = endpoint, (public_key, secret_key)
        self.model, self.environment = model, environment
        self.transport = transport
        self.queue = asyncio.Queue(maxsize=queue_size)
        self.dropped = 0
        self.failures = 0

    @classmethod
    def from_env(cls):
        if os.getenv("LANGFUSE_ENABLED", "false").lower() != "true":
            return None
        host = os.getenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com").rstrip("/")
        public, secret = (os.getenv("LANGFUSE_" + key + "_KEY", "") for key in ("PUBLIC", "SECRET"))
        try:
            url = urlsplit(host)
            loopback = url.hostname in {"127.0.0.1", "localhost", "::1"}
            valid = (bool(url.hostname) and not (url.username or url.password or url.query or url.fragment)
                     and (url.scheme == "https" or (url.scheme == "http" and loopback)))
        except ValueError:
            valid = False
        if not valid or not all(key and not key.startswith("<") for key in (public, secret)):
            logger.warning("Langfuse disabled because endpoint or credentials are incomplete")
            return None
        return cls(host + "/api/public/otel/v1/traces", public, secret,
                   model=_label(os.getenv("LLM_MODEL", ""), "unknown"),
                   environment=_label(os.getenv("LANGFUSE_ENVIRONMENT", "production"), "production"))

    def start(self, run_id: str, trigger: str, queued_at: datetime, started_at: datetime):
        return RunObservation(self, run_id, trigger, queued_at, started_at)

    def submit(self, spans: list[dict]):
        try:
            self.queue.put_nowait(spans)
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped & (self.dropped - 1) == 0:
                logger.warning("Langfuse queue full, dropped_traces=%d", self.dropped)

    async def run(self):
        headers = {"x-langfuse-ingestion-version": "4"}
        async with httpx.AsyncClient(auth=self.auth, headers=headers, timeout=3, transport=self.transport) as client:
            while True:
                batches = [await self.queue.get()]
                try:
                    # Let simultaneous completed requests share one export without holding worker jobs.
                    await asyncio.sleep(0.1)
                    while len(batches) < 16 and not self.queue.empty():
                        batches.append(self.queue.get_nowait())
                    payload = {"resourceSpans": [
                        {"resource": {"attributes": _attributes({"service.name": "gastrogid-recommendations"})},
                         "scopeSpans": [{"scope": {"name": "gastrogid.langfuse"},
                                         "spans": [span for batch in batches for span in batch]}]},
                    ]}
                    response = await client.post(self.endpoint, json=payload)
                    response.raise_for_status()
                    if response.content:
                        partial = response.json().get("partialSuccess", {})
                        if int(partial.get("rejectedSpans", 0)):
                            raise ValueError("partial OTLP rejection")
                except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                    self.failures += 1
                    if self.failures & (self.failures - 1) == 0:
                        logger.warning("Langfuse export failed, failed_batches=%d", self.failures)
                finally:
                    for _ in batches:
                        self.queue.task_done()

    async def flush(self):
        try:
            await asyncio.wait_for(self.queue.join(), timeout=4)
        except TimeoutError:
            logger.warning("Langfuse flush timed out")
