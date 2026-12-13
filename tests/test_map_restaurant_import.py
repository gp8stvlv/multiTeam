from copy import deepcopy
from io import BytesIO

import pymupdf
import pytest

from scripts import import_verified_restaurants as menu_import
from scripts.import_map_restaurants import DEFAULT_BBOX, ROOT, apply_places, bbox_values, extract_places, read_snapshot
from scripts.import_verified_restaurants import find_evidence


def test_overpass_partial_data_are_rejected():
    with pytest.raises(ValueError, match="не вернул полную выборку"):
        extract_places({"elements": [], "remark": "runtime error: query timeout"}, DEFAULT_BBOX, "Москва", 20)
    with pytest.raises(ValueError, match="ограничен областью"):
        bbox_values((55.70, 37.50, 55.78, 37.60), "osm-map")


def test_extraction_deduplicates_a_mapped_building_and_node_but_keeps_separate_branch():
    def node(identifier, lat, lon, **tags):
        return {"type": "node", "id": identifier, "lat": lat, "lon": lon, "tags": tags}

    payload = {"elements": [
        node(1, 55.761, 37.591, amenity="restaurant", name="Кафе Тест", website="javascript:invalid()"),
        node(2, 55.761, 37.591),
        node(3, 55.7611, 37.5911),
        {"type": "way", "id": 40, "nodes": [2, 3], "tags": {"amenity": "restaurant", "name": "Кафе ТЕСТ",
         "addr:street": "Тестовая", "addr:housenumber": "2"}},
        node(4, 55.764, 37.594, amenity="restaurant", name="Кафе Тест"),
        node(5, 55.759, 37.584, amenity="restaurant", name="Другая область"),
    ]}
    places = extract_places(payload, DEFAULT_BBOX, "Москва", 25)
    assert [place["source_id"] for place in places] == ["way/40", "node/4"]
    assert places[0]["restaurant"]["address"] == "Москва, Тестовая, 2"
    assert not places[1]["address_available"]
    assert all(place["restaurant"]["website"] is None for place in places)


def test_apply_rerun_creates_no_duplicates_and_preserves_an_existing_menu():
    path = ROOT / "scripts/menu-data/osm-moscow-patriki.json"
    places = read_snapshot(path)["places"][:3]

    class Catalog:
        rows = [{**deepcopy(places[0]["restaurant"]), "id": "existing", "active_menu_version_id": "menu"}]

        def restaurants(self):
            return self.rows.copy()

        def call(self, method, path, body):
            assert method == "POST" and path == "/restaurants"
            assert body["timezone"] == "Europe/Moscow"
            assert "menu" not in body
            row = {**body, "id": str(len(self.rows)), "active_menu_version_id": None}
            self.rows.append(row)
            return row

    client = Catalog()
    first = apply_places(client, places, "Europe/Moscow")
    second = apply_places(client, places, "Europe/Moscow")
    assert [item["status"] for item in first] == ["existing", "created", "created"]
    assert first[0]["has_published_menu"]
    assert [item["status"] for item in second] == ["existing", "existing", "existing"]
    assert [item["restaurant_id"] for item in first] == [item["restaurant_id"] for item in second]


def test_reviewed_menu_row_needs_matching_name_and_price_on_the_source_page():
    draft_row = {"name": "Суп", "price_minor": 85000, "source_page": 2}
    page = {"id": "old-source", "page_number": 2, "fragment_text": "Суп  880\nСалат  850"}
    wrong_page = {"id": "different-page", "page_number": 3, "fragment_text": "Суп  850"}
    with pytest.raises(RuntimeError, match="Source evidence missing"):
        find_evidence("pdf", draft_row, [page, wrong_page], verify_price=True)
    verified = {**page, "id": "verified", "fragment_text": "Луковый суп  1850\nСуп  850"}
    assert find_evidence("pdf", draft_row, [page, wrong_page, verified], verify_price=True) == "verified"


def test_ocr_variant_requires_review_and_matching_price():
    item = {"name": "Мисо-карамель", "price_minor": 65000, "source_page": 1}
    page = {"id": "reviewed", "page_number": 1, "fragment_text": "Мисокарамель 650"}
    with pytest.raises(RuntimeError, match="Source evidence missing"):
        find_evidence("pdf", item, [page], verify_price=True)
    item["reviewed_ocr_names"] = ["Мисокарамель"]
    assert find_evidence("pdf", item, [page], verify_price=True) == "reviewed"
    with pytest.raises(RuntimeError, match="Source evidence missing"):
        find_evidence("pdf", item, [{**page, "fragment_text": "Мисокарамель 750"}], verify_price=True)


def test_local_admin_settings_support_matching_quotes(tmp_path, monkeypatch):
    monkeypatch.setattr(menu_import, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("NAME='quoted'\nOTHER=\"a=b\"\nUNPAIRED=unmatched'\n")
    assert menu_import.local_settings() == {"NAME": "quoted", "OTHER": "a=b", "UNPAIRED": "unmatched'"}


def test_download_keeps_reviewed_pages_in_their_selected_order(tmp_path, monkeypatch):
    with pymupdf.open() as document:
        for number in range(1, 4):
            document.new_page().insert_text((35, 35), f"Source page {number}")
        content = document.tobytes()

    class Opener:
        calls = 0

        def open(self, request, timeout):
            assert request.full_url == "https://example.com/menu.pdf"
            self.calls += 1
            return BytesIO(content)

    opener = Opener()
    monkeypatch.setattr(menu_import, "build_opener", lambda *args: opener)
    source = {"name": "Restaurant", "source_url": "https://example.com/menu.pdf", "source_kind": "pdf",
              "source_file": "reviewed.pdf", "source_pages": [3, 2]}
    menu_import.download_sources([source], tmp_path)
    menu_import.download_sources([source], tmp_path)
    assert opener.calls == 1
    with pymupdf.open(tmp_path / "reviewed.pdf") as excerpt:
        assert [page.get_text().strip() for page in excerpt] == ["Source page 3", "Source page 2"]


def test_download_rejects_untrusted_source_location(tmp_path):
    source = {"name": "Restaurant", "source_url": "http://example.com/menu.pdf", "source_kind": "pdf",
              "source_file": "reviewed.pdf"}
    with pytest.raises(ValueError, match="Expected an HTTPS source"):
        menu_import.download_sources([source], tmp_path)
    with pytest.raises(RuntimeError, match="must be inside"):
        menu_import.download_sources([{**source, "source_file": "../reviewed.pdf"}], tmp_path)
    assert list(tmp_path.iterdir()) == []
