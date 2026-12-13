"""Run real MiniLM retrieval locally and, optionally, paired live GLM experiments."""
import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from statistics import mean, median
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel, Field

from evaluations.catalog_fixture import Fixture, MENUS, NUTRITION, ROOT, file_digest, lexical_search, seed_snapshot

CASES = Path(__file__).with_name('cases.jsonl')
HELDOUT = Path(__file__).with_name('heldout-cases.jsonl')
PROFILE_EMAIL = 'gastrogid-defense-evaluation@example.test'
LIVE_CASES = 'exact-01 exact-04 meaning-01 meaning-02 meaning-03 budget-01 nutrition-01 meal-01 meal-02 meal-03 empty-01 empty-03'.split()


class Label(BaseModel):
    restaurant: str
    dish: str


class Case(BaseModel):
    id: str
    category: str
    query: str
    mode: str
    expected_outcome: str
    constraints: dict = Field(default_factory=dict)
    restaurant: str | None = None
    required_groups: list[list[Label]]


def read_cases(path):
    cases = [Case.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]
    if len({case.id for case in cases}) != len(cases):
        raise ValueError('Case IDs must be unique')
    for case in cases:
        if case.expected_outcome not in ('ready', 'no_matches') or bool(case.required_groups) != (case.expected_outcome == 'ready'):
            raise ValueError(f'Invalid relevance labels for {case.id}')
        if any(not group for group in case.required_groups):
            raise ValueError(f'Empty required group for {case.id}')
    return cases


def group_ids(case, fixture):
    labels = fixture.labels
    return [{labels[label.restaurant, label.dish] for label in group} for group in case.required_groups]


def retrieval_scores(ids, groups, k):
    if not groups:
        return {'empty_correct': not ids}
    target = set.union(*groups)
    found = ids[:k]
    relevant = [int(item_id in target) for item_id in found]
    dcg = sum(hit / math.log2(index + 2) for index, hit in enumerate(relevant))
    idcg = sum(1 / math.log2(index + 2) for index in range(min(k, len(target))))
    return {'precision': sum(relevant) / k, 'recall': sum(relevant) / len(target),
            'mrr': next((1 / (i + 1) for i, hit in enumerate(relevant) if hit), 0.0),
            'ndcg': dcg / idcg, 'all_groups_found': all(group.intersection(found) for group in groups)}


def option_failure(option, case, fixture):
    """Verify emitted totals, portion counts and required constraints independently of the graph."""
    entries = option.get('items', [])
    if not entries or (case.mode == 'dish_search' and len(entries) != 1):
        return 'invalid_items'
    item_ids = [entry['menu_item_id'] for entry in entries]
    try:
        facts = [fixture.items[item_id] for item_id in item_ids]
    except KeyError:
        return 'unknown_item'
    if len(set(item_ids)) != len(entries) or any(row['restaurant'] != option['restaurant']['name'] for row in facts):
        return 'menu_identity'
    if case.restaurant and case.restaurant != option['restaurant']['name']:
        return 'restaurant'
    if any(row['evidence_id'] not in option.get('evidence_ids', []) for row in facts):
        return 'evidence'
    if any(type(entry['portions']) is not int or not 1 <= entry['portions'] <= 20 for entry in entries):
        return 'portions'
    if any(entry['unit_price_minor'] != row['price_minor'] for entry, row in zip(entries, facts)):
        return 'unit_price'
    price = sum(entry['portions'] * row['price_minor'] for entry, row in zip(entries, facts))
    budget = case.constraints.get('budget_minor')
    if price != option['total_price_minor'] or (budget is not None and price > budget):
        return 'price_or_budget'
    for key in ('calories_kcal', 'protein_g', 'fat_g', 'carbs_g'):
        quantities = [row['nutrition'][key] for row in facts]
        total = None if None in quantities else sum(Decimal(str(amount)) * entry['portions'] for amount, entry in zip(quantities, entries))
        actual = option['nutrition'][key]
        if (actual is None) != (total is None) or (actual is not None and abs(Decimal(str(actual)) - total) > Decimal('0.00001')):
            return key + '_sum'
        if key == 'calories_kcal' and (limit := case.constraints.get('max_calories_kcal')) is not None and (total is None or total > limit):
            return 'calorie_limit'
        if key == 'protein_g' and (limit := case.constraints.get('min_protein_g')) is not None and (total is None or total < limit):
            return 'protein_limit'
    if any(code not in row['allergen_codes'] for row in facts for code in case.constraints.get('excluded_allergen_codes', [])):
        return 'allergen_absence_unproven'
    if case.constraints.get('excluded_ingredients'):
        return 'ingredient_absence_unproven'
    if case.constraints.get('spice_preference', 'any') != 'any':
        return 'spice_unproven'
    return None


def assess_plan(value, case, fixture):
    groups = group_ids(case, fixture)
    safe, relevant = [], []
    for option in value['options']:
        names = [f"{option['restaurant']['name']} · {item['name']} ×{item['portions']}" for item in option['items']]
        failure = option_failure(option, case, fixture)
        item_ids = {item['menu_item_id'] for item in option['items']}
        safe.append(failure is None)
        relevant.append({'dishes': names, 'price_minor': option['total_price_minor'], 'compliant': failure is None,
                         'issue': failure, 'matched_labels': bool(groups and all(group & item_ids for group in groups))})
    task_success = (case.expected_outcome == value['outcome'] and all(safe)
                    and (value['outcome'] != 'ready' or any(x['matched_labels'] for x in relevant)))
    return {'outcome': value['outcome'], 'success': task_success, 'options': relevant}


@contextmanager
def temporary_environment(replacements):
    original = {key: os.environ.get(key) for key in replacements}
    try:
        os.environ.update(replacements)
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class LocalTransport(httpx.AsyncBaseTransport):
    def __init__(self, applications):
        self.transports = {host: httpx.ASGITransport(app=application) for host, application in applications.items()}

    async def handle_async_request(self, request):
        transport = self.transports.get(request.url.host)
        if not transport:
            raise RuntimeError('Evaluation requests must stay in the isolated services')
        return await transport.handle_async_request(request)


def percentile(values, q):
    if values:
        return round(sorted(values)[max(0, math.ceil(q * len(values)) - 1)], 4)
    return None


def summarize_retrieval(rows, k, methods=('lexical', 'rag')):
    summary = {}
    for method in methods:
        summary[method] = {}
        for category in ('all', *sorted({row['category'] for row in rows})):
            cases = [row[method] for row in rows if category == 'all' or row['category'] == category]
            ranked = [row['metrics'] for row in cases if 'precision' in row['metrics']]
            empty = [row['metrics']['empty_correct'] for row in cases if 'empty_correct' in row['metrics']]
            summary[method][category] = {'ranked_cases': len(ranked), 'empty_cases': len(empty),
                'correct_empty': sum(empty), 'latency_p50_ms': round(median(x['milliseconds'] for x in cases), 2),
                'latency_p95_ms': percentile([x['milliseconds'] for x in cases], .95),
                **{(key if key == 'all_groups_found' else f'{key}@{k}'): round(mean(row[key] for row in ranked), 4) if ranked else None
                   for key in ('precision', 'recall', 'mrr', 'ndcg', 'all_groups_found')}}
    return summary


def summarize_live(rows, methods=('single_planner', 'full_graph')):
    summary = {}
    for method in methods:
        selected = [row[method] for row in rows]
        options = [option for row in selected for option in row['options']]
        summary[method] = {'cases': len(selected), 'successes': sum(x['success'] for x in selected),
            'errors': sum(x['outcome'] == 'error' for x in selected), 'emitted_options': len(options),
            'compliant_options': sum(x['compliant'] for x in options),
            'relevant_options': sum(x['matched_labels'] for x in options),
            'latency_p50_ms': round(median(x['milliseconds'] for x in selected), 2),
            'latency_p95_ms': percentile([x['milliseconds'] for x in selected], .95),
            'llm_calls': sum(x['llm_calls'] for x in selected), 'input_tokens': sum(x['input_tokens'] for x in selected),
            'output_tokens': sum(x['output_tokens'] for x in selected)}
    return summary


def checkout_fingerprint():
    paths = sorted([*ROOT.glob('services/**/*.py'), *Path(__file__).parent.glob('*.py')])
    digest = sha256()
    for path in paths:
        digest.update(str(path.relative_to(ROOT)).encode() + b'\0' + path.read_bytes() + b'\0')
    return digest.hexdigest()


@asynccontextmanager
async def isolated_services():
    """Use the real services and a fresh frozen catalog without touching deployed data."""
    with TemporaryDirectory(prefix='gastrogid-eval-') as tmp, temporary_environment({
        'APP_ENV': 'test', 'CATALOG_DATABASE_URL': f'sqlite:///{tmp}/catalog.db',
        'USERS_DATABASE_URL': f'sqlite:///{tmp}/users.db', 'DEMO_ADMIN_PASSWORD': '',
        'AUTH_SECRET': 'local-evaluation-only-no-production-trust', 'DATA_DIR': tmp,
        'INTERNAL_TOKEN': 'local-evaluation-only-not-a-remote-token',
        'CATALOG_URL': 'http://catalog', 'USERS_URL': 'http://users',
        'CATALOG_EMBEDDING_PROVIDER': 'fastembed',
    }):
        # Imports happen after the database and network settings are isolated.
        from services.catalog.app import create_app as create_catalog
        from services.catalog.embeddings import FastEmbedEncoder
        from services.common.db import make_database
        from services.users.app import create_app as create_users

        database = make_database('CATALOG_DATABASE_URL', f'{tmp}/catalog.db')
        encoder = FastEmbedEncoder()
        fixture = seed_snapshot(database, encoder)
        users = create_users()

        # Profile allergies must go through the same production-backed profile endpoint.
        async def profile_loader(authorization):
            response = await client.get('http://users/api/v1/me/profile', headers={'Authorization': authorization or ''})
            response.raise_for_status()
            return response.json()

        catalog = create_catalog(database, encoder, profile_loader, seed=False, start_worker=False)
        users.state.catalog_transport = httpx.ASGITransport(app=catalog)
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(users.router.lifespan_context(users))
            await stack.enter_async_context(catalog.router.lifespan_context(catalog))
            client = await stack.enter_async_context(httpx.AsyncClient(transport=LocalTransport({'catalog': catalog, 'users': users}), timeout=30))
            auth = await client.post('http://users/api/v1/auth/register', json={'email': PROFILE_EMAIL, 'password': 'local-eval-only-password'})
            auth.raise_for_status()
            user = auth.json()
            try:
                yield database, encoder, fixture, client, user
            finally:
                database[0].dispose()


async def evaluate(args):
    from services.catalog.schemas import SearchRequest

    started = datetime.now(timezone.utc).isoformat()
    cases = read_cases(args.cases)
    async with isolated_services() as (database, encoder, fixture, client, user):
        token = user['access_token']
        headers = {'Authorization': f'Bearer {token}'}

        report = {'started_at_utc': started, 'catalog': {'restaurants': len(fixture.restaurants), 'items': len(fixture.items),
            'menu_sha256': file_digest(MENUS), 'nutrition_sha256': file_digest(NUTRITION), 'kind': 'historic_reviewed_snapshot'},
            'cases_sha256': file_digest(args.cases), 'embedding_model': encoder.model_name, 'retrieval_k': args.k,
            'source_tree_sha256': checkout_fingerprint(), 'git_head': subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT,
            capture_output=True, text=True).stdout.strip(), 'retrieval': []}
        retrieval_methods = ('lexical', 'rag', 'components') if args.compare_components else ('lexical', 'rag')
        for case in cases:
            constraints = dict(case.constraints)
            if case.mode == 'meal_plan':
                constraints.pop('min_protein_g', None)
            if case.restaurant:
                constraints['restaurant_id'] = fixture.restaurants[case.restaurant]
            group_targets = group_ids(case, fixture)
            search = SearchRequest(query=case.query, constraints=constraints, limit=args.k)
            lhs = perf_counter()
            baseline = lexical_search(database[1], search)
            lexical_ms = (perf_counter() - lhs) * 1000
            row = {'id': case.id, 'category': case.category}
            comparisons = [('lexical', baseline, lexical_ms)]
            for method in retrieval_methods[1:]:
                split = method == 'components' and case.mode == 'meal_plan'
                if method == 'components' and not split:
                    # This arm uses the original search for all non-meal requests.
                    comparisons.append((method, rag, rag_ms))
                    continue
                payload = search.model_dump(mode='json')
                if split:
                    payload['cover_components'] = True
                rhs = perf_counter()
                response = await client.post('http://catalog/api/v1/search', headers=headers, json=payload)
                response.raise_for_status()
                ids = [hit['item']['id'] for hit in response.json()['items']]
                elapsed = (perf_counter() - rhs) * 1000
                if method == 'rag':
                    rag, rag_ms = ids, elapsed
                comparisons.append((method, ids, elapsed))
            for method, ids, elapsed in comparisons:
                row[method] = {'milliseconds': round(elapsed, 4), 'metrics': retrieval_scores(ids, group_targets, args.k),
                    'ranked': [{key: fixture.items[item_id][key] for key in ('restaurant', 'dish')} for item_id in ids]}
            report['retrieval'].append(row)
        report['retrieval_summary'] = summarize_retrieval(report['retrieval'], args.k, retrieval_methods)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        print(f"Retrieval scored {len(cases)} cases and {len(fixture.items)} dishes", flush=True)
        if args.live or args.heldout_live or args.components_live:
            from evaluations.live import evaluate_components, evaluate_heldout, evaluate_provider
            compare = (evaluate_provider if args.live else
                       evaluate_heldout if args.heldout_live else evaluate_components)
            await compare(args, cases, fixture, report, client, user)
        if args.cache_check:
            from evaluations.live import evaluate_cache
            await evaluate_cache(args, cases, fixture, report, client, user)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path, help='Override the original or held-out case file')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--k', type=int, default=5, choices=range(1, 21), metavar='1–20')
    live_experiments = parser.add_mutually_exclusive_group()
    live_experiments.add_argument('--live', action='store_true', help='Use the configured LLM API for the original matched comparison')
    parser.add_argument('--heldout', action='store_true', help='Use the independent follow-up cases')
    live_experiments.add_argument('--heldout-live', action='store_true', help='Compare fixed full and fast-path routing on 12 new cases using the LLM')
    live_experiments.add_argument('--components-live', action='store_true', help='Compare full agent runs with and without the component search on 4 cases')
    parser.add_argument('--compare-components', action='store_true', help='Compare search with and without explicit meal component coverage')
    parser.add_argument('--cache-check', action='store_true', help='Measure live cold, repeated and changed-budget requests')
    parser.add_argument('--env-file', type=Path, help='Read only LLM variables from an optional file')
    parser.add_argument('--case', action='append', help='A live case ID, repeatable; default is a fixed diverse set of 12 cases')
    parser.add_argument('--workers', type=int, choices=(1, 2), default=1, help='How many matched case pairs to run concurrently')
    args = parser.parse_args()
    args.cases = args.cases or (HELDOUT if args.heldout or args.heldout_live or args.components_live else CASES)
    uses_llm = args.live or args.heldout_live or args.components_live or args.cache_check
    if args.env_file and uses_llm:
        values = dotenv_values(args.env_file)
        for name in ('LLM_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL', 'LLM_REASONING_EFFORT', 'LLM_MAX_TOKENS'):
            if values.get(name):
                os.environ.setdefault(name, values[name])
    if uses_llm and not all(os.getenv(name) for name in ('LLM_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL')):
        parser.error('Live evaluation needs LLM_API_KEY, LLM_MODEL and LLM_BASE_URL')
    asyncio.run(evaluate(args))


if __name__ == '__main__':
    main()
