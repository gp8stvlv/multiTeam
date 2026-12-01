"""A deterministic local OpenAI-compatible adapter for HTTP/load tests only."""

import asyncio
import json
import os
from time import time
from uuid import uuid4

from fastapi import FastAPI, HTTPException


MODEL = "gastrogid-load-fixture"
DELAY_SECONDS = 0.08
app = FastAPI(title="GastroGuide benchmark fixture")


@app.get("/health")
def health():
    return {"model": MODEL, "delay_ms": round(DELAY_SECONDS * 1000)}


@app.post("/v1/chat/completions")
async def completion(body: dict):
    if os.environ.get("APP_ENV") != "test" or body.get("model") != MODEL:
        raise HTTPException(400, "Only the local benchmark model is supported")
    await asyncio.sleep(DELAY_SECONDS)
    names = {tool["function"]["name"] for tool in body.get("tools", [])}
    instruction = body["messages"][0]["content"]
    name = None
    if "CoordinatorDecision" in names:
        request = json.loads(instruction.split("Context: ", 1)[1])["request"]
        name, args = "CoordinatorDecision", {"action": "search", "search_query": request["query"]}
    elif "calculate_meal" in names:
        item = json.loads(instruction.split("Data: ", 1)[1])["candidates"]["items"][0]
        name, args = "calculate_meal", {"menu_item_ids": [item["menu_item_id"]]}
    elif "MealPlan" in names:
        item = json.loads(instruction.split("Context: ", 1)[1])["candidates"]["items"][0]
        name, args = "MealPlan", {"options": [{"items": [{"menu_item_id": item["menu_item_id"], "portions": 1}]}]}
    elif not {"search_menu", "restaurant_reviews"}.issubset(names):
        raise HTTPException(400, "Unexpected tool schema in the benchmark")
    message = {"role": "assistant", "content": "DONE"}
    if name:
        message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_" + uuid4().hex,
                   "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
    return {"id": "bench-" + uuid4().hex, "object": "chat.completion", "created": int(time()), "model": MODEL,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if name else "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}
