"""Import reviewed restaurant menus through the API; never print credentials.

Download the official sources in each manifest to a local directory outside Git.
Public writes require an explicit --base-url and an administrator session.
"""

from __future__ import annotations

import argparse
from io import BytesIO
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import time
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "scripts/menu-data/verified-restaurants.json"
MOSCOW_MANIFEST = ROOT / "scripts/menu-data/moscow-reviewed-menus.json"
ESTIMATES = ROOT / "scripts/menu-data/calorie-estimates.json"
MAX_SOURCE_BYTES = 20 * 1024 * 1024


def local_settings():
    values = {}
    env_path = ROOT / ".env"
    if not env_path.is_file():
        return values
    for line in env_path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
                value = value[1:-1]
            values[key.strip()] = value
    return values


def source_path(restaurant, source_dir):
    source = (source_dir / restaurant["source_file"]).resolve()
    if not source.is_relative_to(source_dir.resolve()):
        raise RuntimeError(f"Source file for {restaurant['name']} must be inside {source_dir}")
    return source


def require_https(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Expected an HTTPS source URL without credentials: {url}")


class HttpsRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_sources(manifest, source_dir):
    opener = build_opener(HttpsRedirects())
    downloads = {}
    for restaurant in manifest:
        destination = source_path(restaurant, source_dir)
        url, kind = restaurant["source_url"], restaurant["source_kind"]
        pages = restaurant.get("source_pages")
        require_https(url)
        spec = url, kind, pages
        if destination in downloads and downloads[destination] != spec:
            raise ValueError(f"Conflicting sources for {destination.name}")
        downloads[destination] = spec

    for destination, (url, kind, pages) in downloads.items():
        if destination.exists():
            print(f"Using existing source: {destination.name}", flush=True)
            continue
        request = Request(url, headers={"User-Agent": "GastroGuide menu review (+https://github.com/gp8stvlv/multiTeam)"})
        with opener.open(request, timeout=30) as response:
            content = response.read(MAX_SOURCE_BYTES + 1)
        if not content or len(content) > MAX_SOURCE_BYTES:
            raise ValueError(f"Source must be nonempty and at most 20 MiB: {url}")
        if kind == "pdf" and not content.startswith(b"%PDF-"):
            raise ValueError(f"Invalid PDF signature: {url}")
        if pages is not None:
            if kind != "pdf" or not pages or any(type(page) is not int or page < 1 for page in pages):
                raise ValueError("source_pages must contain one-based PDF page numbers")
            try:
                import pymupdf
            except ModuleNotFoundError as exc:
                raise RuntimeError("Install PyMuPDF to prepare the selected PDF pages") from exc
            with pymupdf.open(stream=BytesIO(content), filetype="pdf") as document, pymupdf.open() as excerpt:
                if max(pages) > len(document):
                    raise ValueError(f"Reviewed PDF pages are missing: {url}")
                for page in pages:
                    excerpt.insert_pdf(document, from_page=page - 1, to_page=page - 1)
                content = excerpt.tobytes(garbage=3, deflate=True)
            if len(content) > MAX_SOURCE_BYTES:
                raise ValueError(f"PDF excerpt exceeds 20 MiB: {url}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as staging:
            incoming = Path(staging) / destination.name
            incoming.write_bytes(content)
            os.link(incoming, destination)
        print(f"Downloaded source: {destination.name}", flush=True)


class Client:
    def __init__(self, base, api_key=""):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.token = ""

    def call(self, method, path, data=None, *, content_type="application/json"):
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if data is not None:
            headers["Content-Type"] = content_type
            if content_type == "application/json":
                data = json.dumps(data, ensure_ascii=False).encode()
        request = Request(self.base + path, method=method, data=data, headers=headers)
        try:
            with urlopen(request, timeout=180) as response:
                return json.load(response)
        except HTTPError as exc:
            body = exc.read(1000).decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path}: HTTP {exc.code} {body}") from exc

    def login(self, email, password):
        result = self.call("POST", "/auth/login", {"email": email, "password": password})
        self.token = result["access_token"]
        if result.get("user", {}).get("role") != "admin":
            raise RuntimeError("Menu import requires an admin account")

    def restaurants(self):
        items = []
        while True:
            page = self.call("GET", f"/restaurants?limit=100&offset={len(items)}")
            items.extend(page["items"])
            if len(items) >= page["total"]:
                return items

    def upload(self, restaurant_id, source_kind, path):
        boundary = "gastrogid-" + uuid4().hex
        parts = []

        def field(name, content, filename=None, mime=None):
            header = f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\""
            if filename:
                header += f'; filename="{filename}"'
            header += "\r\n"
            if mime:
                header += f"Content-Type: {mime}\r\n"
            parts.append(header.encode() + b"\r\n" + content + b"\r\n")

        field("restaurant_id", restaurant_id.encode())
        field("source_kind", source_kind.encode())
        field("file", path.read_bytes(), path.name, mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        return self.call("POST", "/menu-imports", body, content_type=f"multipart/form-data; boundary={boundary}")


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")


def find_evidence(source_kind, item, evidence, *, verify_price=False):
    candidates = evidence
    if source_kind == "pdf":
        candidates = [part for part in evidence if part["page_number"] == item["source_page"]]
        candidates.sort(key=lambda part: len(part["fragment_text"]), reverse=True)
    elif source_kind == "html":
        name = normalized(item["name"])
        candidates = [part for part in evidence if name in normalized(part["fragment_text"])]
        candidates.sort(key=lambda part: len(part["fragment_text"]))
    if verify_price:
        names = {" ".join(normalized(name).split())
                 for name in [item["name"], *item.get("reviewed_ocr_names", [])] if name.strip()}
        rubles, kopecks = divmod(item["price_minor"], 100)
        price = str(rubles) + (fr"[.,]{kopecks:02d}" if kopecks else "")
        candidates = [part for part in candidates if any(
            any(name in normalized(" ".join(line.split())) for name in names)
            and re.search(fr"(?<![\d.,]){price}(?![\d.,])", line)
            for line in part["fragment_text"].splitlines())]
    if not candidates:
        raise RuntimeError(f"Source evidence missing for {item['name']}")
    return candidates[0]["id"]


def import_one(client, restaurant, existing, *, replace_menus=False, estimates=None, source_dir=ROOT,
               draft_only=False, reviewed_nutrition=False):
    portions = {}
    if reviewed_nutrition:
        if not draft_only or estimates is not None:
            raise ValueError("Reviewed nutrition requires a draft and cannot be combined with other estimates")
        if __package__:
            from .estimate_menu_calories import reviewed_portions
        else:
            from estimate_menu_calories import reviewed_portions
        portions = reviewed_portions(restaurant)
    name = restaurant["name"]
    row = next((item for item in existing if item["name"] == name and item["address"] == restaurant["address"]), None)
    if row and row["active_menu_version_id"] and not replace_menus:
        print(f"Skipped existing menu for {name}", flush=True)
        return
    source = source_path(restaurant, source_dir)
    if not source.is_file():
        raise RuntimeError(f"Source file missing: {source}; download it from {restaurant['source_url']}")
    if row is None:
        fields = {key: restaurant[key] for key in ("name", "address", "location", "cuisines", "website")}
        row = client.call("POST", "/restaurants", fields)
        existing.append(row)
        print(f"Created {name}", flush=True)

    previous_items = {}
    if row["active_menu_version_id"]:
        menu = client.call("GET", f"/restaurants/{row['id']}/menu")
        previous_items = {item["name"]: item for item in menu["items"]}
        if len(previous_items) != len(menu["items"]):
            raise RuntimeError(f"Duplicate published menu item names for {name}")
        if estimates is not None:
            expected = {item["name"]: item["price_minor"] for item in restaurant["items"]}
            actual = {item["name"]: item["price_minor"] for item in menu["items"]}
            if actual != expected:
                raise RuntimeError(f"Published menu has changed since source review for {name}; refusing to replace it")

    job = client.upload(row["id"], restaurant["source_kind"], source)
    for _ in range(120):
        job = client.call("GET", f"/menu-imports/{job['id']}")
        if job["status"] in ("needs_review", "failed"):
            break
        time.sleep(2)
    if job["status"] != "needs_review":
        raise RuntimeError(f"Import of {name} failed: {job.get('error') or job['status']}")
    draft = client.call("GET", f"/menu-imports/{job['id']}/draft")
    evidence = client.call("GET", f"/menu-imports/{job['id']}/evidence")
    items = []
    for index, item in enumerate(restaurant["items"], 1):
        output = {key: item[key] for key in ("name", "description", "price_minor", "portion_weight_g") if key in item}
        output.update(portions.get(item["name"], {}))
        if estimates is not None:
            output["nutrition"] = estimates[name][item["name"]]
        if item["name"] in previous_items:
            output["existing_dish_id"] = previous_items[item["name"]]["dish_id"]
        output["draft_key"] = f"verified-{index}"
        output["evidence_ids"] = [find_evidence(restaurant["source_kind"], item, evidence, verify_price=draft_only)]
        items.append(output)
    reviewed = client.call("PUT", f"/menu-imports/{job['id']}/draft", {
        "expected_revision": draft["revision"], "currency": "RUB", "items": items,
    })
    if len(reviewed["items"]) != len(items):
        raise RuntimeError(f"Draft item count changed for {name}")
    if draft_only:
        return {"name": name, "restaurant_id": row["id"], "draft_id": job["id"],
                "revision": reviewed["revision"], "positions": len(items)}
    published = client.call("POST", f"/menu-imports/{job['id']}/publish", {"expected_revision": reviewed["revision"]})
    if len(published["items"]) != len(items):
        raise RuntimeError(f"Published item count changed for {name}")
    for item in published["items"]:
        if estimates is not None and any(
            item["nutrition"][field] != estimates[name][item["name"]][field]
            for field in ("calories_kcal", "protein_g", "fat_g", "carbs_g", "source")
        ):
            raise RuntimeError(f"Published nutrition estimate mismatch: {item['name']}")
        if item["name"] in previous_items and item["dish_id"] != previous_items[item["name"]]["dish_id"]:
            raise RuntimeError(f"Dish ID changed: {item['name']}")
    print(f"Published {name}: {len(items)} verified menu items", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/api/v1")
    parser.add_argument("--manifest", type=Path, default=MANIFEST, help="Reviewed dishes and evidence page numbers")
    parser.add_argument("--source-directory", type=Path, default=ROOT, help="Directory containing source files")
    parser.add_argument("--download-sources", action="store_true", help="Prepare source files without writing to the API")
    parser.add_argument("--draft-only", action="store_true", help="Create drafts for review; do not publish")
    parser.add_argument("--with-reviewed-nutrition", action="store_true",
                        help="Add estimates to reviewed Moscow dishes with a known portion reference")
    parser.add_argument("--replace-menus", action="store_true")
    parser.add_argument("--deactivate-demos", action="store_true")
    parser.add_argument("--with-calorie-estimates", action="store_true",
                        help="Publish approximate calorie estimates from calorie-estimates.json")
    args = parser.parse_args()
    if args.with_reviewed_nutrition and (
        not args.draft_only or args.download_sources or args.manifest.resolve() != MOSCOW_MANIFEST.resolve()
    ):
        parser.error("--with-reviewed-nutrition requires --draft-only and --manifest scripts/menu-data/moscow-reviewed-menus.json")
    if args.download_sources:
        if args.manifest.resolve() == MANIFEST.resolve() or args.source_directory.resolve() == ROOT:
            parser.error("--download-sources requires an explicit reviewed --manifest and --source-directory")
        if args.draft_only or args.replace_menus or args.deactivate_demos or args.with_calorie_estimates:
            parser.error("--download-sources cannot be combined with import options")
        download_sources(json.loads(args.manifest.read_text(encoding="utf-8")), args.source_directory)
        return
    if args.manifest.resolve() != MANIFEST.resolve() and not args.draft_only:
        parser.error("A custom manifest requires --draft-only for administrator review")
    if args.draft_only and (args.deactivate_demos or args.with_calorie_estimates):
        parser.error("--draft-only does not support --deactivate-demos or --with-calorie-estimates")
    if args.with_calorie_estimates and not args.replace_menus:
        parser.error("--with-calorie-estimates requires --replace-menus")
    public = not args.base_url.startswith(("http://127.0.0.1:", "http://localhost:"))
    settings = local_settings() if not public else {}
    email = os.environ.get("GASTRO_ADMIN_EMAIL") or settings.get("DEMO_ADMIN_EMAIL")
    password = os.environ.get("GASTRO_ADMIN_PASSWORD") or settings.get("DEMO_ADMIN_PASSWORD")
    token = os.environ.get("GASTRO_JWT", "")
    api_key = os.environ.get("GASTRO_API_KEY", "")
    if (not token and (not email or not password)) or (public and not api_key):
        parser.error("Set GASTRO_JWT or administrator email/password and, for public API, GASTRO_API_KEY")
    client = Client(args.base_url, api_key)
    if token:
        client.token = token
    else:
        client.login(email, password)
    existing = client.restaurants()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    estimates = json.loads(ESTIMATES.read_text()) if args.with_calorie_estimates else None
    if estimates is not None:
        for restaurant in manifest:
            names = {item["name"] for item in restaurant["items"]}
            if set(estimates[restaurant["name"]]) != names:
                raise RuntimeError(f"Calorie estimate coverage mismatch for {restaurant['name']}")
            row = next((item for item in existing if item["name"] == restaurant["name"]
                        and item["address"] == restaurant["address"]), None)
            if row is None or not row["active_menu_version_id"]:
                raise RuntimeError(f"Current published menu missing for {restaurant['name']}")
            menu = client.call("GET", f"/restaurants/{row['id']}/menu")
            expected = {item["name"]: item["price_minor"] for item in restaurant["items"]}
            actual = {item["name"]: item["price_minor"] for item in menu["items"]}
            if actual != expected or len(menu["items"]) != len(expected):
                raise RuntimeError(f"Published menu has changed since source review for {restaurant['name']}; refusing to replace it")
    drafts = []
    for restaurant in manifest:
        draft = import_one(client, restaurant, existing, replace_menus=args.replace_menus, estimates=estimates,
                           source_dir=args.source_directory, draft_only=args.draft_only,
                           reviewed_nutrition=args.with_reviewed_nutrition)
        if draft:
            drafts.append(draft)
    if args.draft_only:
        print(json.dumps({"drafts": drafts}, ensure_ascii=False))
        return
    if args.deactivate_demos:
        for restaurant in client.restaurants():
            if restaurant["is_demo"]:
                client.call("PATCH", f"/restaurants/{restaurant['id']}", {"active": False})
                print(f"Deactivated sample restaurant: {restaurant['name']}", flush=True)
    after = client.restaurants()
    published_items = 0
    for restaurant in manifest:
        row = next((item for item in after if item["name"] == restaurant["name"] and
                    item["address"] == restaurant["address"]), None)
        if row is None or not row["active_menu_version_id"]:
            raise RuntimeError(f"Published restaurant missing from catalog: {restaurant['name']}")
        menu = client.call("GET", f"/restaurants/{row['id']}/menu")
        if len(menu["items"]) != len(restaurant["items"]):
            raise RuntimeError(f"Published menu item count mismatch for {restaurant['name']}")
        if estimates is not None and any(
            any(item["nutrition"][field] != estimates[restaurant["name"]][item["name"]][field]
                for field in ("calories_kcal", "protein_g", "fat_g", "carbs_g", "source"))
            for item in menu["items"]
        ):
            raise RuntimeError(f"Published calorie estimates mismatch for {restaurant['name']}")
        published_items += len(menu["items"])
    print(json.dumps({"active_total": len(after), "real": sum(not item["is_demo"] for item in after),
                      "demo": sum(item["is_demo"] for item in after), "published_items": published_items}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
