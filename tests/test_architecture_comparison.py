from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from evaluations import final_comparison as benchmark
from evaluations.run import CASES, read_cases
from services.recommendations.schemas import RecommendationCreate


def test_rotation_gives_every_case_each_arm_once_per_repetition():
    cases = read_cases(CASES)
    arms = ['B0', 'B1', 'B2', 'B3']
    jobs = list(benchmark.schedule(cases, 3, arms))
    assert len(jobs) == len({(n, case.id, arm) for n, case, arm in jobs}) == 360
    assert [jobs[i][2] for i in range(0, 16, 4)] == arms
    assert [jobs[i][2] for i in range(0, 360, 120)] == arms[:3]


def test_rules_only_joins_distinct_dishes_with_one_restaurant_and_combined_budget(monkeypatch):
    items = {'a': {'restaurant': 'First', 'price_minor': 40000},
             'b': {'restaurant': 'First', 'price_minor': 45000},
             'c': {'restaurant': 'Second', 'price_minor': 10000}}

    def search(sessions, request):
        assert request.constraints.min_protein_g is None
        return {'борщ': ['a'], 'салат': ['c', 'a', 'b']}[request.query]

    monkeypatch.setattr(benchmark, 'lexical_search', search)
    graph = benchmark.RulesOnly('example', lambda _: None, sessions=None, model=object(), client=object(),
                                fixture=SimpleNamespace(items=items))
    request = RecommendationCreate(mode='meal_plan', query='борщ и салат')
    assert list(graph.choices(request, {'budget_minor': 85000, 'min_protein_g': 30})) == [['a', 'b']]
    assert list(graph.choices(request, {'budget_minor': 84999})) == []


def measurement(success=True):
    return {'success': success, 'outcome': 'no_matches', 'options': [], 'first_option_relevant': None,
            'milliseconds': 1.0, 'input_tokens': 0, 'output_tokens': 0, 'llm_calls': 0}


def test_incomplete_repeats_do_not_count_as_stable_cases():
    rows = [{'id': key, 'arm': 'B3', **measurement(success)}
            for key, outcomes in [('one', [True, True]), ('two', [True, False]), ('three', [True])]
            for success in outcomes]
    stats = benchmark.summarize(rows, 2)['B3']
    assert stats['complete_cases'] == 2
    assert stats['always_successful'] == stats['inconsistent_success'] == 1
    assert stats['successes'] == 4


async def test_provider_rejection_preserves_progress_and_resumes_at_rejected_arm(tmp_path, monkeypatch):
    attempts = []
    fixture = SimpleNamespace(items={}, restaurants={})

    @asynccontextmanager
    async def services():
        yield (None, None), SimpleNamespace(model_name='fixture'), fixture, None, {'access_token': 'test-only'}

    async def run_arm(method, *args, **kwargs):
        attempts.append(method)
        if len(attempts) == 2:
            return {**measurement(False), 'outcome': 'error', 'status_code': 429}
        return measurement()

    monkeypatch.setenv('LLM_MODEL', 'fixture')
    monkeypatch.setenv('LLM_BASE_URL', 'https://fixture.invalid/v1')
    monkeypatch.setattr(benchmark, 'isolated_services', services)
    monkeypatch.setattr(benchmark, 'create_model', object)
    monkeypatch.setattr(benchmark, 'measure', run_arm)
    args = SimpleNamespace(output=tmp_path / 'report.json', live=True, arms=['B0', 'B1'],
                           case=['exact-01'], repeats=1, workers=1)
    assert not await benchmark.compare(args)
    report = json.loads(args.output.read_text())
    assert [row['arm'] for row in report['results']] == ['B0']
    assert report['provider_failures'][0]['status_code'] == 429
    assert not report['complete']

    assert await benchmark.compare(args)
    assert await benchmark.compare(args)
    report = json.loads(args.output.read_text())
    assert report['complete'] and len(attempts) == 3
    assert [row['arm'] for row in report['results']] == ['B0', 'B1']
    assert attempts[1] == attempts[2] == benchmark.SinglePlanner
    assert 'test-only' not in args.output.read_text()

    args.repeats = 2
    with pytest.raises(ValueError, match='settings'):
        await benchmark.compare(args)
