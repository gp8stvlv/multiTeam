"""Compare four recommendation strategies on a frozen catalog, checkpointing every attempt."""
import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from functools import partial
from itertools import product
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from evaluations.catalog_fixture import MENUS, NUTRITION, file_digest, lexical_search
from evaluations.live import SinglePlanner, measure
from evaluations.run import CASES, checkout_fingerprint, isolated_services, read_cases, summarize_live
from services.catalog.retrieval import explicit_components
from services.catalog.schemas import SearchRequest
from services.recommendations.graph import RecommendationGraph
from services.recommendations.provider import create_model


class RulesOnly(RecommendationGraph):
    """Choose one serving per lexical match, preferring the best combined search ranks."""
    def __init__(self, *args, sessions, fixture, **kwargs):
        super().__init__(*args, **kwargs)
        self.sessions = sessions
        self.items = fixture.items

    def choices(self, request, constraints):
        parts = explicit_components(request.query) if request.mode == 'meal_plan' else ()
        filters = dict(constraints)
        if parts:
            filters['min_protein_g'] = None
        groups = [lexical_search(self.sessions, SearchRequest(query=part, constraints=filters, limit=20))
                  for part in parts or (request.query,)]
        combinations = product(*(enumerate(group) for group in groups))
        for combination in sorted(combinations, key=lambda picks: sum(rank for rank, _ in picks)):
            ids = [item_id for _, item_id in combination]
            facts = [self.items[item_id] for item_id in ids]
            if len(ids) != len(set(ids)) or len({row['restaurant'] for row in facts}) != 1:
                continue
            if constraints.get('budget_minor') is not None:
                if sum(row['price_minor'] for row in facts) > constraints['budget_minor']:
                    continue
            yield ids

    async def run(self, request, previous=None):
        state = {'request': request.model_dump(mode='json'), 'context': previous}
        state.update(await self.context(state))
        state.update(decision={'action': 'finish'}, iterations=8)
        options = []
        for ids in self.choices(request, state['constraints']):
            state['candidates'].update(dict.fromkeys(ids))
            options.append({'items': [{'menu_item_id': item_id, 'portions': 1} for item_id in ids]})
            if len(options) == request.max_options:
                break
        state['plan'] = {'options': options}
        validated = await self.traced('validator', self.validate, state)
        return validated['result']


def summarize(rows, repeats):
    groups = defaultdict(list)
    for row in rows:
        groups[row['arm']].append(row)
    summary = {}
    for arm, group in sorted(groups.items()):
        stats = summarize_live([{'run': row} for row in group], ('run',))['run']
        by_case = defaultdict(list)
        for row in group:
            by_case[row['id']].append(row)
        repeated = [attempts for attempts in by_case.values() if len(attempts) == repeats]
        stats['complete_cases'] = len(repeated)
        stats['always_successful'] = sum(all(run['success'] for run in attempts) for attempts in repeated)
        stats['inconsistent_success'] = sum(len({run['success'] for run in attempts}) > 1 for attempts in repeated)
        stats['first_option_matches'] = sum(bool(row['first_option_relevant']) for row in group)
        stats['responses_with_options'] = sum(bool(row['options']) for row in group)
        summary[arm] = stats
    return summary


def schedule(cases, repeats, arms):
    # Balance which live strategy is run first for each query and repetition.
    for repeat in range(1, repeats + 1):
        for index, case in enumerate(cases):
            offset = (index + repeat - 1) % len(arms)
            for arm in arms[offset:] + arms[:offset]:
                yield repeat, case, arm


def save(path, report):
    report['summary'] = summarize(report['results'], report['settings']['repeats'])
    report['complete'] = len(report['results']) == report['expected_runs']
    checkpoint = path.with_suffix(path.suffix + '.tmp')
    checkpoint.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    checkpoint.replace(path)


def load_report(path, settings):
    if path.exists():
        saved = json.loads(path.read_text(encoding='utf-8'))
        if saved['settings'] != settings:
            raise ValueError('Run settings, data or code changed. Use a new output file.')
        return saved
    return {'started_at_utc': datetime.now(timezone.utc).isoformat(), 'settings': settings,
            'expected_runs': len(settings['arms']) * len(settings['case_ids']) * settings['repeats'],
            'results': [], 'provider_failures': []}


async def compare(args):
    cases = read_cases(CASES)
    if args.case:
        requested = set(args.case)
        cases = [case for case in cases if case.id in requested]
        if len(cases) != len(args.case):
            raise ValueError('Use unique case IDs from evaluations/cases.jsonl')
    model = create_model() if args.live else object()
    selected = args.arms or (['B0', 'B1', 'B2', 'B3'] if args.live else ['B0'])
    if len(set(selected)) != len(selected) or (not args.live and selected != ['B0']):
        raise ValueError('Use unique strategies and supply --live for any model runs')
    settings = {'arms': selected, 'case_ids': [case.id for case in cases], 'repeats': args.repeats,
                'cases_sha256': file_digest(CASES), 'menu_sha256': file_digest(MENUS),
                'nutrition_sha256': file_digest(NUTRITION), 'source_tree_sha256': checkout_fingerprint(),
                'workers': args.workers, 'cache_enabled': False, 'max_options': 3,
                'model': os.environ['LLM_MODEL'] if args.live else None,
                'host': urlsplit(os.environ['LLM_BASE_URL']).hostname if args.live else None,
                'temperature': 0.2 if args.live else None,
                'reasoning_effort': os.getenv('LLM_REASONING_EFFORT', 'low') if args.live and
                                    os.environ['LLM_MODEL'].lower().startswith('glm-5.') else None,
                'max_tokens': int(os.getenv('LLM_MAX_TOKENS', '6000')) if args.live else None}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = load_report(args.output, settings)
    done = {(row['repeat'], row['id'], row['arm']) for row in report['results']}
    pending = [(repeat, case, arm) for repeat, case, arm in schedule(cases, args.repeats, selected)
               if (repeat, case.id, arm) not in done]
    if not pending:
        print('All planned runs are already saved.')
        return True

    async with isolated_services() as (database, encoder, fixture, client, user):
        arms = {
            'B0': partial(RulesOnly, sessions=database[1], fixture=fixture),
            'B1': SinglePlanner,
            'B2': partial(RecommendationGraph, fast_path=False, cover_components=False),
            'B3': partial(RecommendationGraph, fast_path=True, cover_components=True),
        }
        report['catalog'] = {'items': len(fixture.items), 'restaurants': len(fixture.restaurants),
                             'embedding_model': encoder.model_name}
        stop = asyncio.Event()
        jobs = iter(pending)

        async def worker():
            while not stop.is_set():
                job = next(jobs, None)
                if job is None:
                    return
                repeat, case, arm = job
                result = await measure(arms[arm], case, fixture, client, user['access_token'], model,
                                       capture_route=True)
                row = {'repeat': repeat, 'id': case.id, 'category': case.category, 'arm': arm, **result}
                if result.get('status_code') in (401, 402, 403, 404, 429):
                    stop.set()
                    report['provider_failures'].append(row)
                else:
                    report['results'].append(row)
                save(args.output, report)
                print(f"{len(report['results'])}/{report['expected_runs']} {case.id} {arm} "
                      f"{result['outcome']} {result['success']} {result['milliseconds']:.0f}ms", flush=True)

        await asyncio.gather(*(worker() for _ in range(args.workers)))
        if stop.is_set():
            print('Provider rejected a request. Fix access or quota and rerun to resume.')
            return False
        return report['complete']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--live', action='store_true', help='Call the configured model for B1–B3')
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--case', action='append')
    parser.add_argument('--arms', nargs='+', choices=('B0', 'B1', 'B2', 'B3'))
    parser.add_argument('--workers', type=int, default=1, choices=range(1, 5))
    parser.add_argument('--repeats', type=int, default=3, choices=range(1, 11))
    args = parser.parse_args()
    if args.live and args.env_file:
        values = dotenv_values(args.env_file)
        for key in ('LLM_MODEL', 'LLM_BASE_URL', 'LLM_API_KEY', 'LLM_MAX_TOKENS', 'LLM_REASONING_EFFORT'):
            if values.get(key):
                os.environ.setdefault(key, values[key])
    if not asyncio.run(compare(args)):
        raise SystemExit(2)


if __name__ == '__main__':
    main()
