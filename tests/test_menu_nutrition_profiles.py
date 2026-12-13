import json
import sys
from uuid import uuid4

import pytest

from scripts import estimate_menu_calories as estimates
from scripts.import_verified_restaurants import MOSCOW_MANIFEST, import_one, main
from services.catalog.schemas import DraftItem


@pytest.fixture
def menus():
    return {row["name"]: row for row in json.loads(MOSCOW_MANIFEST.read_text(encoding="utf-8"))}


def test_original_nutrition_report_is_unchanged():
    assert estimates.build() == json.loads(estimates.OUTPUT.read_text(encoding="utf-8"))


def test_partial_coverage_keeps_unknown_values_and_ingredient_status(menus):
    counts = {"estimated": 0, "unknown": 0}
    for restaurant in menus.values():
        portions = estimates.reviewed_portions(restaurant)
        for item in restaurant["items"]:
            fields = portions.get(item["name"], {})
            draft = DraftItem(name=item["name"], draft_key="test", **fields)
            assert not draft.ingredients and not draft.ingredients_complete
            assert not draft.allergens and draft.allergen_info_status == "unknown"
            facts = draft.nutrition
            counts[facts.source] += 1
            if facts.source == "estimated":
                assert facts.basis == "per_portion"
                assert "https://" in facts.method and "FDC " in facts.method
                assert facts.calories_kcal > 0
                assert all(v >= 0 for v in (facts.protein_g, facts.fat_g, facts.carbs_g))
            else:
                assert facts.calories_kcal is facts.protein_g is facts.fat_g is facts.carbs_g is None
    assert counts == {"estimated": 20, "unknown": 215}


def test_menu_weight_and_delivery_reference_are_distinct(menus):
    restaurant = menus["Magritte"]
    restaurant["items"].reverse()
    dessert = estimates.reviewed_portions(restaurant)["Тирамису"]
    assert dessert["portion_weight_g"] == 200
    assert dessert["nutrition"]["calories_kcal"] == 710
    assert "стр. 6" in dessert["nutrition"]["method"]
    bread = estimates.reviewed_portions(menus["Оджахури — Садовая"])["Лаваш из тандыра"]
    assert "portion_weight_g" not in bread
    assert "доставки 110 г" in bread["nutrition"]["method"]
    assert "ID 6177" in bread["nutrition"]["method"]


@pytest.mark.parametrize("field", ["address", "source_url", "price_minor", "portion_weight_g", "name"])
def test_review_is_bound_to_the_branch_menu_and_dish(menus, field):
    restaurant = menus["Magritte"]
    if field in ("address", "source_url"):
        restaurant[field] += " changed"
    else:
        item = next(i for i in restaurant["items"] if i["name"] == "Тирамису")
        item[field] = "другой десерт" if field == "name" else 1
    with pytest.raises(ValueError):
        estimates.reviewed_portions(restaurant)


@pytest.mark.parametrize(("mass", "recipe"), [
    (0, {"bread": 100}), (100, {"bread": 99}), (100, {"bread": -1, "oil": 101}), (100, {"missing": 100}),
])
def test_invalid_recipe_is_rejected(mass, recipe):
    with pytest.raises(ValueError):
        estimates.estimate_components({"name": "test"}, mass, recipe, "test")


@pytest.mark.parametrize("args", [
    ["--draft-only"],
    ["--manifest", str(MOSCOW_MANIFEST)],
    ["--manifest", str(MOSCOW_MANIFEST), "--draft-only", "--download-sources"],
])
def test_cli_rejects_unreviewed_manifests_and_publication(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["import_verified_restaurants.py", "--with-reviewed-nutrition", *args])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert "--with-reviewed-nutrition requires" in capsys.readouterr().err


@pytest.mark.parametrize("enabled", [False, True])
def test_api_draft_only_enriches_opted_in_items(tmp_path, menus, enabled):
    restaurant = menus["Magritte"]
    (tmp_path / restaurant["source_file"]).touch()
    row = {**restaurant, "id": str(uuid4()), "active_menu_version_id": None}

    class Client:
        def upload(self, restaurant_id, kind, path):
            return {"id": "job"}

        def call(self, method, path, body=None):
            if method == "GET" and path == "/menu-imports/job":
                return {"id": "job", "status": "needs_review"}
            if method == "GET" and path == "/menu-imports/job/draft":
                return {"revision": 1}
            if method == "GET" and path == "/menu-imports/job/evidence":
                return [
                    {"id": str(uuid4()), "page_number": item["source_page"],
                     "fragment_text": f"{item['name']} {item['price_minor'] // 100}"}
                    for item in restaurant["items"]
                ]
            assert method == "PUT" and path == "/menu-imports/job/draft"
            self.draft = [DraftItem.model_validate(item) for item in body["items"]]
            return {**body, "revision": 2}

    client = Client()
    result = import_one(client, restaurant, [row], source_dir=tmp_path, draft_only=True, reviewed_nutrition=enabled)
    assert result["revision"] == 2 and result["positions"] == len(restaurant["items"])
    assert sum(item.nutrition.source == "estimated" for item in client.draft) == (5 if enabled else 0)
    assert all(len(item.evidence_ids) == 1 for item in client.draft)
    with pytest.raises(ValueError, match="requires a draft"):
        import_one(client, restaurant, [row], source_dir=tmp_path, reviewed_nutrition=True)
