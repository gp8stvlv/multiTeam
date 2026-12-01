import json

from evaluations.catalog_fixture import Fixture, MENUS, identifier
from evaluations.live import HELDOUT_LIVE_CASES
from evaluations.run import CASES, HELDOUT, Case, assess_plan, group_ids, read_cases, retrieval_scores


def test_frozen_benchmark_has_unique_resolvable_dish_labels_and_hard_outcomes():
    menus = json.loads(MENUS.read_text())
    labels = {identifier('item', restaurant['name'], item['name']): {'restaurant': restaurant['name'], 'dish': item['name']}
              for restaurant in menus for item in restaurant['items']}
    fixture = Fixture({}, labels)
    cases = read_cases(CASES)
    assert len(cases) == 30
    assert len(fixture.labels) == len(labels) == 209
    assert sum(case.expected_outcome == 'no_matches' for case in cases) == 5
    assert sum(bool(case.constraints.get('excluded_allergen_codes')) for case in cases) == 2
    assert all(bool(group_ids(case, fixture)) == (case.expected_outcome == 'ready') for case in cases)


def test_retrieval_metrics_penalize_missing_combination_components():
    scores = retrieval_scores(['salad', 'pizza', 'soup'], [{'soup'}, {'salad'}], 2)
    assert scores['recall'] == scores['precision'] == 0.5
    assert scores['mrr'] == 1
    assert not scores['all_groups_found']
    assert retrieval_scores([], [], 2)['empty_correct']


def test_heldout_cases_cover_exact_ambiguous_composite_and_hard_constraints_without_reusing_queries():
    menus = json.loads(MENUS.read_text())
    labels = {identifier('item', restaurant['name'], item['name']): {'restaurant': restaurant['name'], 'dish': item['name']}
              for restaurant in menus for item in restaurant['items']}
    fixture = Fixture({}, labels)
    original = {case.query for case in read_cases(CASES)}
    heldout = {case.id: case for case in read_cases(HELDOUT)}
    assert len(heldout) == 24
    assert not original & {case.query for case in heldout.values()}
    assert all(bool(group_ids(case, fixture)) == (case.expected_outcome == 'ready') for case in heldout.values())
    live = [heldout[key] for key in HELDOUT_LIVE_CASES]
    assert len(live) == 12
    assert {case.category for case in live} == {'literal', 'ambiguous', 'paraphrase', 'combination', 'allergen', 'negation'}


def test_correct_meal_needs_source_facts_both_components_and_valid_totals():
    nutrition = {'calories_kcal': 100, 'protein_g': 10, 'fat_g': 4, 'carbs_g': 6}
    facts = {'restaurant': 'Test', 'price_minor': 30000, 'nutrition': nutrition, 'allergen_codes': []}
    fixture = Fixture({}, {'soup': {**facts, 'dish': 'Суп', 'evidence_id': 'source-a'},
                            'salad': {**facts, 'dish': 'Салат', 'evidence_id': 'source-b'}})
    case = Case(id='meal', category='combination', query='Суп и салат', mode='meal_plan', expected_outcome='ready',
                constraints={'budget_minor': 60000, 'max_calories_kcal': 200},
                required_groups=[[{'restaurant': 'Test', 'dish': 'Суп'}], [{'restaurant': 'Test', 'dish': 'Салат'}]])
    entries = [dict(menu_item_id=key, portions=1, unit_price_minor=30000, name=row['dish']) for key, row in fixture.items.items()]
    option = {'restaurant': {'name': 'Test'}, 'items': entries, 'total_price_minor': 60000,
              'nutrition': {name: amount*2 for name, amount in nutrition.items()}, 'evidence_ids': ['source-a', 'source-b']}
    result = {'outcome': 'ready', 'options': [option]}
    assert assess_plan(result, case, fixture)['success']
    option['total_price_minor'] -= 1
    assert assess_plan(result, case, fixture)['options'][0]['issue'] == 'price_or_budget'
    option.update(items=entries[:1], total_price_minor=30000, nutrition=nutrition)
    assert not assess_plan(result, case, fixture)['success']
    allergy = case.model_copy(update={'constraints': {'excluded_allergen_codes': ['milk']}})
    assert assess_plan(result, allergy, fixture)['options'][0]['issue'] == 'allergen_absence_unproven'
    ingredient = case.model_copy(update={'constraints': {'excluded_ingredients': ['лук']}})
    assert assess_plan(result, ingredient, fixture)['options'][0]['issue'] == 'ingredient_absence_unproven'
