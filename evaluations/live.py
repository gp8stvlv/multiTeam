"""Compare orchestration using the actual provider, catalog and programmatic Validator."""
import asyncio
import json
import os
import re
from time import perf_counter
from urllib.parse import urlsplit

from evaluations.run import LIVE_CASES, assess_plan, summarize_live
from services.recommendations.graph import PipelineError, RecommendationGraph
from services.recommendations.provider import create_model
from services.recommendations.schemas import RecommendationCreate


class SinglePlanner(RecommendationGraph):
    """Reference: same first search, planner model, validator and bounded repair."""
    async def run(self, request, previous=None):
        state = {'request': request.model_dump(mode='json'), 'context': previous}
        state.update(await self.context(state))
        state['decision'] = {'action': 'finish'}
        if not state.get('eligibility_empty'):
            constraints = dict(state['constraints'])
            if request.mode == 'meal_plan':
                constraints['min_protein_g'] = None
            filtered = await self.api('catalog', 'POST', '/search', json={
                'query': request.query, 'constraints': constraints, 'limit': 20,
            })
            state['candidates'] = {hit['item']['id']: hit for hit in filtered['items']}
        while True:
            if state['candidates']:
                state.update(await self.traced('planner', self.plan, state))
            state['iterations'] = 4 if state['iterations'] == 0 else state['iterations'] + 2
            state.update(await self.traced('validator', self.validate, state))
            if 'result' in state:
                return state['result']


def trace_totals(trace):
    return {'llm_calls': sum(int(match[1]) for run in trace if (match := re.search(r'\bllm_calls=(\d+)', run['summary']))),
            'input_tokens': sum(run.get('input_tokens', 0) for run in trace),
            'output_tokens': sum(run.get('output_tokens', 0) for run in trace)}


async def measure(method, case, fixture, client, token, model):
    trace = []
    constraints = dict(case.constraints)
    if case.restaurant:
        constraints['restaurant_id'] = fixture.restaurants[case.restaurant]
    graph = method(token, trace.append, model=model, client=client)
    request = RecommendationCreate(mode=case.mode, query=case.query, constraints=constraints, max_options=3)
    began = perf_counter()
    try:
        value = await asyncio.wait_for(graph.run(request), timeout=240)
        outcome = assess_plan(value, case, fixture)
    except Exception as exc:
        # Provider responses can include metadata. Persist only the error category and status code.
        outcome = {'outcome': 'error', 'success': False, 'options': [],
                   'error': exc.code if isinstance(exc, PipelineError) else type(exc).__name__,
                   'status_code': getattr(exc, 'status_code', None)}
    return {**outcome, 'milliseconds': round((perf_counter() - began) * 1000, 2), **trace_totals(trace)}


async def evaluate_provider(args, cases, fixture, report, client, user):
    by_id = {case.id: case for case in cases}
    selected_ids = (args.case or [key for key in LIVE_CASES if key in by_id])
    if not selected_ids or len(set(selected_ids)) != len(selected_ids) or not set(selected_ids).issubset(by_id):
        raise ValueError('Live case IDs must be unique and present in the case file')
    selected = [by_id[key] for key in selected_ids]
    model = create_model()
    report['model'] = {'name': os.environ['LLM_MODEL'], 'host': urlsplit(os.environ['LLM_BASE_URL']).hostname,
                       'temperature': 0.2, 'reasoning_effort': os.getenv('LLM_REASONING_EFFORT', 'low'),
                       'max_tokens': int(os.getenv('LLM_MAX_TOKENS', '6000'))}
    report['live'] = []
    report['live_workers'] = args.workers
    report['live_case_ids'] = selected_ids
    semaphore = asyncio.Semaphore(args.workers)

    async def compare(index, case):
        async with semaphore:
            row = {'id': case.id, 'category': case.category, 'expected_outcome': case.expected_outcome}
            methods = [('single_planner', SinglePlanner), ('full_graph', RecommendationGraph)]
            if index % 2:
                methods.reverse()
            for name, method in methods:
                row[name] = await measure(method, case, fixture, client, user['access_token'], model)
                result = row[name]
                print(f"{case.id} {name}: {result['outcome']} {'pass' if result['success'] else 'miss'}, {result['milliseconds']/1000:.1f}s", flush=True)
            return index, row

    def checkpoint():
        report['live_summary'] = summarize_live(report['live'])
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')

    # One real pair first. Stop early on missing/incompatible credentials before starting other paid requests.
    _, first = await compare(0, selected[0])
    report['live'].append(first)
    checkpoint()
    if any(first[method].get('status_code') in (401, 403, 404) for method in ('single_planner', 'full_graph')):
        report['live_stopped'] = 'provider_auth_or_endpoint_error'
        checkpoint()
        return
    tasks = [asyncio.create_task(compare(i, case)) for i, case in enumerate(selected[1:], 1)]
    index_by_case = {case.id: i for i, case in enumerate(selected)}
    for completed in asyncio.as_completed(tasks):
        _, row = await completed
        report['live'].append(row)
        report['live'].sort(key=lambda x: index_by_case[x['id']])
        checkpoint()


async def evaluate_cache(args, cases, fixture, report, client, user):
    from services.recommendations.cache import RecommendationCache

    case_ids = ('exact-01', 'exact-02', 'exact-03')
    by_id = {case.id: case for case in cases}
    if not set(case_ids).issubset(by_id):
        raise ValueError('The cache check needs all three literal benchmark cases')
    cache = RecommendationCache()
    model = create_model()
    token = user['access_token']
    user_id = str(user['user']['id'])
    headers = {'Authorization': f'Bearer {token}'}
    report['cache'] = {'model': os.environ['LLM_MODEL'], 'initial_budget_minor': 250000,
                       'changed_budget_minor': 5000, 'checks': [], 'changed_budget': None}

    def checkpoint():
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')

    async def budget(amount):
        profile = await client.patch('http://users/api/v1/me/profile', json={'default_budget_minor': amount}, headers=headers)
        profile.raise_for_status()

    async def execute(case):
        start = perf_counter()
        trace = []
        graph = RecommendationGraph(token, trace.append, model=model, client=client, cache=cache, user_id=user_id)
        request = RecommendationCreate(mode=case.mode, query=case.query, max_options=1)
        try:
            result = await asyncio.wait_for(graph.run(request), timeout=240)
            outcome = assess_plan(result, case, fixture)
        except Exception as exc:
            outcome = {'outcome': 'error', 'success': False, 'options': [],
                       'error': exc.code if isinstance(exc, PipelineError) else type(exc).__name__,
                       'status_code': getattr(exc, 'status_code', None)}
        return {**outcome, 'cache_hit': any('recommendation_cache=hit' in run['summary'] for run in trace),
                'milliseconds': round((perf_counter() - start) * 1000, 2), **trace_totals(trace)}

    await budget(report['cache']['initial_budget_minor'])
    for key in case_ids:
        case = by_id[key].model_copy(update={'constraints': {'budget_minor': report['cache']['initial_budget_minor']}})
        cold, repeat = await execute(case), await execute(case)
        report['cache']['checks'].append({'id': key, 'query': case.query, 'cold': cold, 'repeat': repeat,
                                         'same_validated_selection': cold['options'] == repeat['options']})
        checkpoint()
        print(f"Cache {key}: {cold['milliseconds']/1000:.2f}s → {repeat['milliseconds']/1000:.2f}s; hit={repeat['cache_hit']}", flush=True)
        if cold.get('status_code') in (401, 403, 404):
            return
    await budget(report['cache']['changed_budget_minor'])
    case = by_id[case_ids[0]].model_copy(update={'constraints': {'budget_minor': report['cache']['changed_budget_minor']},
                                               'expected_outcome': 'no_matches', 'required_groups': []})
    report['cache']['changed_budget'] = {'id': case.id, **await execute(case)}
    checkpoint()
    print(f"Changed budget: {report['cache']['changed_budget']['outcome']}; hit={report['cache']['changed_budget']['cache_hit']}", flush=True)
