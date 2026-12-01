from copy import deepcopy
import json
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage

from services.recommendations.graph import RecommendationGraph
from services.recommendations.schemas import RecommendationCreate
from test_recommendations_graph import EVIDENCE_ID, ITEM_ID, ScriptedModel, World, message


async def run(world, request, *, handler=None, model=None, fast=True, components=False, previous=None):
    traces = []
    model = model or ScriptedModel()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler or world.respond)) as client:
        graph = RecommendationGraph("test", traces.append, model=model, client=client,
                                    fast_path=fast, cover_components=components)
        result = await graph.run(request, previous)
    return result, traces, [name for name, _ in model.calls]


def route(traces, value):
    return any(f"recommendation_route={value};" in step["summary"] for step in traces)


@pytest.mark.asyncio
async def test_literal_uses_only_planner_and_revalidates_evidence_and_structured_budget():
    world = World()
    world.item["name"] = "Тёплый картофель"
    request = RecommendationCreate(mode="dish_search", query='Покажи «теплый картофель».',
                                   constraints={"budget_minor": 80000})
    result, traces, calls = await run(world, request)
    assert route(traces, "fast") and calls == ["MealPlan"]
    assert result["options"][0]["total_price_minor"] == 75000
    assert result["options"][0]["items"][0]["portions"] == 1
    assert result["options"][0]["evidence_ids"] == [EVIDENCE_ID]
    searches = [req for req in world.calls if req.url.path.endswith("/search")]
    assert len(searches) == 1 and json.loads(searches[0].content)["constraints"]["budget_minor"] == 80000
    assert any(req.url.path.endswith(f"/evidence/{EVIDENCE_ID}") for req in world.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, query, followup", [
    ("meal_plan", "Demo khinkali", False),
    ("dish_search", "Demo khinkali без пшеницы", False),
    ("dish_search", "Demo khinkali или салат", False),
    ("dish_search", "Demo khinkali до 900 ₽", False),
    ("dish_search", "Demo khinkali", True),
])
async def test_ambiguous_or_nonliteral_request_enters_full_graph_without_trial(mode, query, followup):
    request = RecommendationCreate(mode=mode, query=query, context_request_id=uuid4() if followup else None)
    _, traces, calls = await run(World(), request, previous={"query": "прошлый запрос"} if followup else None)
    assert calls[0] == "CoordinatorDecision"
    assert not route(traces, "fast") and not route(traces, "fallback")
    assert not any("literal_probe=" in row["summary"] for row in traces)


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", (False, True))
async def test_duplicates_or_an_incomplete_index_decline_the_literal_trial(ambiguous):
    world = World()

    def respond(request):
        response = world.respond(request)
        if request.url.path.endswith("/search"):
            payload = response.json()
            if ambiguous:
                another = deepcopy(payload["items"][0])
                another["item"]["id"] = str(uuid4())
                payload["items"].append(another)
            else:
                payload["warnings"] = ["Индекс пока неполный"]
            return httpx.Response(200, json=payload)
        return response

    result, traces, calls = await run(world, RecommendationCreate(mode="dish_search", query="Demo khinkali"), handler=respond)
    assert result["outcome"] == "ready" and calls[0] == "CoordinatorDecision"
    assert route(traces, "fallback") and not route(traces, "fast")


@pytest.mark.asyncio
async def test_a_literal_selection_over_budget_is_never_served():
    world = World()  # Simulate a menu item price changing after the shortlist was retrieved.
    request = RecommendationCreate(mode="dish_search", query="Demo khinkali", constraints={"budget_minor": 70000})
    result, traces, calls = await run(world, request)
    assert calls[0] == "MealPlan" and "CoordinatorDecision" in calls
    assert route(traces, "fallback") and not route(traces, "fast")
    assert result["outcome"] == "no_matches" and not result["options"]


@pytest.mark.asyncio
async def test_component_prefetch_keeps_original_query_and_reserved_anchor_after_refinement():
    world = World()
    world.item["name"] = "Борщ с говядиной"
    anchor_id = ITEM_ID
    refined_id = str(uuid4())
    original = "Борщ и салат"
    search_payloads = []

    def respond(request):
        response = world.respond(request)
        if request.url.path.endswith("/search"):
            data = response.json()
            payload = json.loads(request.content)
            search_payloads.append(payload)
            if payload.get("cover_components"):
                data["items"][0]["ranking_method"] = "component_coverage_then_cosine_plus_explicit_name_tag_bonus"
            else:
                data["items"][0]["item"]["id"] = refined_id
            return httpx.Response(200, json=data)
        return response

    class RefiningSearch:
        calls = 0

        def bind_tools(self, *args, **kwargs):
            return self

        async def ainvoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                assert original in messages[-1].content
                return message("search_menu", {"query": "Салат"})
            return AIMessage(content="DONE")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        graph = RecommendationGraph("test", lambda _: None, model=RefiningSearch(), client=client, cover_components=True)
        updates = await graph.traced("search", graph.search, {
            "request": {"mode": "meal_plan", "query": original}, "search_query": "Только суп",
            "search_count": 0, "candidates": {}, "constraints": {"budget_minor": 90000, "min_protein_g": 40},
        })
    assert [x["query"] for x in search_payloads] == [original, "Салат"]
    assert [x.get("cover_components", False) for x in search_payloads] == [True, False]
    assert all(x["constraints"] == {"budget_minor": 90000, "min_protein_g": None} for x in search_payloads)
    assert list(updates["candidates"]) == [anchor_id, refined_id]
