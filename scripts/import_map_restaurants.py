"""Discover mapped restaurants, review a snapshot, then optionally add them to GastroGuide."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BBOX = (55.760, 37.588, 55.765, 37.595)
MAP_API = "https://api.openstreetmap.org/api/0.6/map.json"
OVERPASS_API = "https://overpass-api.de/api/interpreter"
ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0"
ATTRIBUTION_URL = "https://www.openstreetmap.org/copyright"
USER_AGENT = "GastroGuide/0.1 catalog import (+https://github.com/gp8stvlv/multiTeam)"
MAX_PLACES = 100
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
SOURCE_ID = re.compile(r"(?:node|way|relation)/[1-9][0-9]{0,19}\Z")


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


OPENER = build_opener(RejectRedirects)


def request_json(url, *, method="GET", payload=None, headers=None):
    request_headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})}
    data = None
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, headers=request_headers, method=method)
    try:
        with OPENER.open(request, timeout=22) as response:
            content = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        raise RuntimeError(f"{method} {urlsplit(url).path}: HTTP {exc.code}") from None
    if len(content) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Ответ от API слишком большой. Уменьшите область поиска.")
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("API должен вернуть объект JSON.")
    return result


def bbox_values(values, provider):
    if not isinstance(values, (tuple, list)) or len(values) != 4:
        raise ValueError("Область должна содержать юг, запад, север и восток.")
    try:
        south, west, north, east = [float(v) for v in values]
    except (TypeError, ValueError):
        raise ValueError("Координаты области должны быть числовыми.") from None
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise ValueError("Неверные координаты области (south west north east).")
    height, width = north - south, east - west
    max_height, max_width = (0.01, 0.01) if provider == "osm-map" else (0.05, 0.05)
    if height > max_height + 1e-9 or width > max_width + 1e-9:
        raise ValueError(f"Запрос {provider} ограничен областью {max_height} × {max_width} градуса.")
    return south, west, north, east


def source_query(provider, bbox, limit):
    south, west, north, east = bbox_values(bbox, provider)
    if provider == "osm-map":
        return f"{MAP_API}?bbox={west},{south},{east},{north}"
    query = (f'[out:json][timeout:15];nwr["amenity"="restaurant"]["name"]'
             f'({south},{west},{north},{east});out center {limit};')
    return OVERPASS_API + "?" + urlencode({"data": query})


def clean(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def http_url(value):
    value = clean(value, 501)
    if not value or len(value) > 500 or any(character.isspace() for character in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return None


def point(value):
    if not isinstance(value, dict):
        return None
    latitude, longitude = value.get("lat"), value.get("lon")
    if type(latitude) not in (float, int) or type(longitude) not in (float, int):
        return None
    if -90 <= latitude <= 90 and -180 <= longitude <= 180:
        return float(latitude), float(longitude)
    return None


def element_point(element, nodes):
    center = point(element) or point(element.get("center"))
    if center is not None:
        return center
    ids = element.get("nodes", [])
    if not isinstance(ids, list) or not ids or any(type(item) is not int or item not in nodes for item in ids):
        return None
    vertices = [nodes[item] for item in ids]
    return tuple((min(axis) + max(axis)) / 2 for axis in zip(*vertices))


def extract_places(payload, bbox, city, limit):
    elements = payload.get("elements")
    if not isinstance(elements, list) or payload.get("remark"):
        raise ValueError("OpenStreetMap не вернул полную выборку. Попробуйте меньшую область или другой источник.")
    nodes = {e["id"]: coordinates for e in elements if isinstance(e, dict) and e.get("type") == "node"
             and type(e.get("id")) is int and (coordinates := point(e)) is not None}
    south, west, north, east = bbox
    places = []
    for element in elements:
        if not isinstance(element, dict) or not isinstance(tags := element.get("tags"), dict):
            continue
        source_id = f'{element.get("type")}/{element.get("id")}'
        name = clean(tags.get("name:ru") or tags.get("name"), 200)
        if not SOURCE_ID.fullmatch(source_id) or not name or tags.get("amenity") != "restaurant":
            continue
        coordinates = element_point(element, nodes)
        if coordinates is None:
            continue
        lat, lon = coordinates
        if not (south <= lat <= north and west <= lon <= east):
            continue
        locality = clean(tags.get("addr:city"), 100) or city
        street = clean(tags.get("addr:street") or tags.get("addr:place"), 150)
        number = clean(tags.get("addr:housenumber"), 30)
        full_address = clean(tags.get("addr:full"), 500)
        if not full_address and street and number:
            full_address = ", ".join(value for value in (locality, street, number) if value)
        address = full_address or ", ".join(value for value in (locality, "адрес на карте не указан") if value)
        cuisines = clean(tags.get("cuisine"), 400).split(";")
        website = http_url(tags.get("website")) or http_url(tags.get("contact:website"))
        menu_url = http_url(tags.get("menu")) or http_url(tags.get("contact:menu"))
        places.append({
            "source_id": source_id,
            "map_url": "https://www.openstreetmap.org/" + source_id,
            "address_available": bool(full_address),
            "menu_url": menu_url,
            "restaurant": {"name": name, "address": address,
                "location": {"latitude": round(lat, 7), "longitude": round(lon, 7)},
                "cuisines": list(dict.fromkeys(cuisine.strip() for cuisine in cuisines if cuisine.strip()))[:30],
                "website": website,
                "phone": clean(tags.get("contact:phone") or tags.get("phone"), 50) or None},
        })
    places.sort(key=lambda place: (not place["address_available"], place["restaurant"]["name"].casefold(), place["source_id"]))
    selected = []
    for place in places:
        if not any(place["source_id"] == existing["source_id"] or same_restaurant(place, existing["restaurant"])
                   for existing in selected):
            selected.append(place)
            if len(selected) == limit:
                break
    return selected


def normalized(value):
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", text))


def distance_m(a, b):
    lat1, lon1 = math.radians(a["latitude"]), math.radians(a["longitude"])
    lat2, lon2 = math.radians(b["latitude"]), math.radians(b["longitude"])
    half_chord = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 12_742_000 * math.asin(math.sqrt(min(1, half_chord)))


def same_restaurant(place, known):
    incoming = place["restaurant"]
    if normalized(incoming["name"]) != normalized(known["name"]):
        return False
    if place["address_available"] and normalized(incoming["address"]) == normalized(known["address"]):
        return True
    return distance_m(incoming["location"], known["location"]) < 60


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_snapshot(path):
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("Снимок должен занимать не более 1 МБ.")
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1 or snapshot.get("attribution") != ATTRIBUTION:
        raise ValueError("Ожидается снимок OpenStreetMap формата GastroGuide v1.")
    if snapshot.get("provider") not in {"osm-map", "overpass"} or snapshot.get("attribution_url") != ATTRIBUTION_URL:
        raise ValueError("Неверный источник снимка.")
    bounds = bbox_values(snapshot.get("bbox"), snapshot["provider"])
    places = snapshot.get("places")
    if not isinstance(places, list) or len(places) > MAX_PLACES:
        raise ValueError(f"В снимке может быть не более {MAX_PLACES} заведений.")
    seen = set()
    for place in places:
        if not isinstance(place, dict):
            raise ValueError("Некорректная запись в снимке.")
        source_id = place.get("source_id", "")
        restaurant = place.get("restaurant")
        if (not isinstance(source_id, str) or not SOURCE_ID.fullmatch(source_id) or source_id in seen
                or place.get("map_url") != "https://www.openstreetmap.org/" + source_id
                or type(place.get("address_available")) is not bool or not isinstance(restaurant, dict)):
            raise ValueError("Некорректный или повторяющийся источник в снимке.")
        if set(restaurant) != {"name", "address", "location", "cuisines", "website", "phone"}:
            raise ValueError(f"{source_id}: неподдерживаемые поля ресторана.")
        if not all(restaurant[field] and restaurant[field] == clean(restaurant[field], size)
                   for field, size in (("name", 200), ("address", 500))):
            raise ValueError(f"{source_id}: неверное название или адрес.")
        location = restaurant["location"]
        coordinates = point({"lat": location["latitude"], "lon": location["longitude"]}) if (
            isinstance(location, dict) and set(location) == {"latitude", "longitude"}) else None
        south, west, north, east = bounds
        if coordinates is None or not (south <= coordinates[0] <= north and west <= coordinates[1] <= east):
            raise ValueError(f"{source_id}: координаты выходят за границы снимка.")
        if (not isinstance(restaurant["cuisines"], list) or len(restaurant["cuisines"]) > 30
                or any(not isinstance(value, str) or not value or len(value) > 400 for value in restaurant["cuisines"])):
            raise ValueError(f"{source_id}: неверные теги кухни.")
        for url in (restaurant["website"], place.get("menu_url")):
            if url is not None and url != http_url(url):
                raise ValueError(f"{source_id}: неверный URL сайта или меню.")
        if restaurant["phone"] is not None and (not restaurant["phone"] or restaurant["phone"] != clean(restaurant["phone"], 50)):
            raise ValueError(f"{source_id}: неверный телефон.")
        seen.add(source_id)
    return snapshot


class CatalogClient:
    def __init__(self, base_url, *, allow_public):
        parsed = urlsplit(base_url.rstrip("/"))
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (parsed.path != "/api/v1" or parsed.username or parsed.password or parsed.query or parsed.fragment
                or not parsed.hostname or parsed.scheme not in {"http", "https"}):
            raise ValueError("Укажите URL API, например http://127.0.0.1:8080/api/v1.")
        key = os.environ.get("GASTRO_API_KEY")
        if not local and (not allow_public or parsed.scheme != "https" or not key):
            raise ValueError("Внешний сервер требует HTTPS, --allow-public и GASTRO_API_KEY в окружении.")
        self.base_url = base_url.rstrip("/")
        self.headers = {"X-API-Key": key} if key and not local else {}
        self.local = local

    def call(self, method, path, payload=None):
        return request_json(self.base_url + path, method=method, payload=payload, headers=self.headers)

    def login(self):
        settings = {}
        local_env = ROOT / ".env"
        if self.local and local_env.is_file():
            for line in local_env.read_text(encoding="utf-8").splitlines():
                key, _, value = line.strip().partition("=")
                if key in {"DEMO_ADMIN_EMAIL", "DEMO_ADMIN_PASSWORD"}:
                    settings[key] = value.strip().strip("\"'")
        email = os.environ.get("GASTRO_ADMIN_EMAIL") or settings.get("DEMO_ADMIN_EMAIL")
        password = os.environ.get("GASTRO_ADMIN_PASSWORD") or settings.get("DEMO_ADMIN_PASSWORD")
        if not email or not password:
            raise ValueError("Задайте GASTRO_ADMIN_EMAIL и GASTRO_ADMIN_PASSWORD или локальный .env администратора.")
        response = self.call("POST", "/auth/login", {"email": email, "password": password})
        if response.get("user", {}).get("role") != "admin" or not response.get("access_token"):
            raise RuntimeError("Для импорта нужна учётная запись администратора.")
        self.headers["Authorization"] = f'Bearer {response["access_token"]}'

    def restaurants(self):
        offset, items = 0, []
        while offset < 20_000:
            page = self.call("GET", f"/restaurants?limit=100&offset={offset}")
            entries = page["items"]
            items.extend(entries)
            offset += len(entries)
            if offset >= page["total"]:
                return items
            if not entries:
                break
        raise RuntimeError("Не удалось прочитать весь каталог для проверки дублей.")


def apply_places(client, places, restaurant_timezone):
    existing = client.restaurants()
    receipt = []
    for place in places:
        known = next((row for row in existing if same_restaurant(place, row)), None)
        if known is None:
            known = client.call("POST", "/restaurants", {**place["restaurant"], "timezone": restaurant_timezone})
            existing.append(known)
            status = "created"
        else:
            status = "existing"
        receipt.append({"source_id": place["source_id"], "map_url": place["map_url"],
                        "restaurant_id": known["id"], "name": known["name"],
                        "status": status, "has_published_menu": bool(known.get("active_menu_version_id"))})
    return receipt


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover", help="прочитать OpenStreetMap и сохранить выборку без записи в GastroGuide")
    discover.add_argument("--provider", choices=["osm-map", "overpass"], default="osm-map")
    discover.add_argument("--bbox", type=float, nargs=4, metavar=("SOUTH", "WEST", "NORTH", "EAST"), default=DEFAULT_BBOX)
    discover.add_argument("--city", default="Москва")
    discover.add_argument("--limit", type=int, default=25, choices=range(1, MAX_PLACES + 1), metavar="1..100")
    discover.add_argument("--output", type=Path, required=True)
    preview = commands.add_parser("preview", help="офлайн проверить снимок без записи")
    preview.add_argument("snapshot", type=Path)
    apply = commands.add_parser("apply", help="добавить проверенные карточки от имени администратора")
    apply.add_argument("snapshot", type=Path)
    apply.add_argument("--base-url", default="http://127.0.0.1:8080/api/v1")
    apply.add_argument("--allow-public", action="store_true")
    apply.add_argument("--timezone", default="Europe/Moscow")
    apply.add_argument("--receipt", type=Path, help="куда сохранить отчёт о связях OSM с ID в каталоге")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.command == "discover":
        bounds = bbox_values(args.bbox, args.provider)
        payload = request_json(source_query(args.provider, bounds, args.limit))
        places = extract_places(payload, bounds, clean(args.city, 100), args.limit)
        snapshot = {"schema_version": 1, "attribution": ATTRIBUTION, "attribution_url": ATTRIBUTION_URL,
                    "provider": args.provider, "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "bbox": bounds, "places": places}
        save_json(args.output, snapshot)
    else:
        snapshot = read_snapshot(args.snapshot)
        places = snapshot["places"]
    if args.command == "apply":
        try:
            ZoneInfo(args.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Укажите действительный часовой пояс IANA, например Europe/Moscow.") from None
        client = CatalogClient(args.base_url, allow_public=args.allow_public)
        client.login()
        receipt = apply_places(client, places, args.timezone)
        report = {"attribution": ATTRIBUTION, "attribution_url": ATTRIBUTION_URL, "places": receipt}
        if args.receipt:
            save_json(args.receipt, report)
        print(json.dumps({"created": sum(row["status"] == "created" for row in receipt),
                          "existing": sum(row["status"] == "existing" for row in receipt),
                          "with_menu": sum(row["has_published_menu"] for row in receipt), **report}, ensure_ascii=False))
        return
    print(json.dumps({"total": len(places), "with_address": sum(place["address_available"] for place in places),
                      "with_menu_link": sum(bool(place["menu_url"]) for place in places),
                      "names": [place["restaurant"]["name"] for place in places]}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, URLError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None
