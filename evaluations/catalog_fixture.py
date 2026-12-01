"""Rebuild the historical reviewed catalog without the original uploads or production DB."""
from dataclasses import dataclass
from hashlib import sha256
from html import escape
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from services.catalog.core import filter_item, index_pending, initialize
from services.catalog.models import DishRow, EvidenceRow, ImportRow, MenuItemRow, MenuVersionRow, RestaurantRow
from services.catalog.retrieval import lexical_signals
from services.catalog.schemas import NutritionFacts

ROOT = Path(__file__).resolve().parents[1]
MENUS = ROOT / 'scripts/menu-data/verified-restaurants.json'
NUTRITION = ROOT / 'scripts/menu-data/calorie-estimates.json'


def identifier(*parts):
    return str(uuid5(NAMESPACE_URL, ':'.join(('gastrogid-evaluation-v1', *parts))))


def file_digest(path):
    return sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class Fixture:
    restaurants: dict[str, str]
    items: dict[str, dict]

    @property
    def labels(self):
        return {(item['restaurant'], item['dish']): key for key, item in self.items.items()}


def seed_snapshot(database, encoder):
    """Preserve source URLs/prices and mark reconstructed evidence and estimated nutrition."""
    menus = json.loads(MENUS.read_text())
    estimates = json.loads(NUTRITION.read_text())
    restaurants, items = {}, {}
    engine, session_factory = database
    initialize(engine)
    with session_factory() as session:
        for data in menus:
            name, url = data['name'], data['source_url']
            restaurant_id = identifier('restaurant', name)
            import_id, menu_id = identifier('import', name), identifier('menu', name)
            restaurants[name] = restaurant_id
            session.add(RestaurantRow(id=restaurant_id, name=name, address=data['address'],
                latitude=data['location']['latitude'], longitude=data['location']['longitude'],
                cuisines=data['cuisines'], website=data['website'], active=True, is_demo=False,
                active_menu_version_id=menu_id))
            session.flush()
            source_rows = [f"<p>{escape(item['name'])} · {item['price_minor']/100:g} ₽</p>" for item in data['items']]
            archive = ('<html><body><h1>Reviewed menu snapshot for evaluation</h1>' + ''.join(source_rows) + '</body></html>').encode()
            session.add(ImportRow(id=import_id, restaurant_id=restaurant_id, source_kind='html',
                filename='evaluation-reviewed-menu.html', content_type='text/html', file_bytes=archive,
                status='published', progress_percent=100, revision=1, currency='RUB', published_menu_version_id=menu_id))
            session.flush()
            session.add(MenuVersionRow(id=menu_id, restaurant_id=restaurant_id, import_id=import_id, version=1,
                status='published', currency='RUB'))
            session.flush()
            for item in data['items']:
                dish_name = item['name']
                item_id, dish_id, evidence_id = (identifier(key, name, dish_name) for key in ('item', 'dish', 'evidence'))
                facts = NutritionFacts.model_validate(estimates.get(name, {}).get(dish_name, {})).model_dump(mode='json')
                session.add(DishRow(id=dish_id, restaurant_id=restaurant_id, name=dish_name, description=item.get('description')))
                session.flush()
                session.add(MenuItemRow(id=item_id, dish_id=dish_id, restaurant_id=restaurant_id, menu_version_id=menu_id,
                    name=dish_name, description=item.get('description'), portion_weight_g=item.get('portion_weight_g'),
                    ingredients=[], ingredients_complete=False, allergens=[], allergen_info_status='unknown', tags=[],
                    price_minor=item['price_minor'], currency='RUB', nutrition=facts, evidence_ids=[evidence_id], is_demo=False))
                session.flush()
                session.add(EvidenceRow(id=evidence_id, menu_item_id=item_id, import_id=import_id, restaurant_id=restaurant_id,
                    source_kind=data['source_kind'], source_reference=url, page_number=item.get('source_page'),
                    fragment_text=f"{dish_name}; {item['price_minor'] / 100:g} ₽", is_demo=False))
                items[item_id] = dict(restaurant=name, dish=dish_name, price_minor=item['price_minor'],
                                      nutrition=facts, evidence_id=evidence_id, allergen_codes=[])
        session.commit()
    index_pending(session_factory, encoder)
    return Fixture(restaurants, items)


def lexical_search(session_factory, search_request):
    """Same eligible universe, ranked only by the production name/tag bonus."""
    with session_factory() as session:
        rows = session.execute(select(MenuItemRow, RestaurantRow).join(RestaurantRow)
            .where(RestaurantRow.active.is_(True), MenuItemRow.menu_version_id == RestaurantRow.active_menu_version_id)).all()
        ranked = []
        for item, restaurant in rows:
            if filter_item(item, restaurant, search_request.constraints):
                score, _ = lexical_signals(search_request.query, item)
                if score > 0:
                    ranked.append((score, item.id))
        ranked.sort(key=lambda row: (-row[0], row[1]))
        return [item_id for _, item_id in ranked[:search_request.limit]]
