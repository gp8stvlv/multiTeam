"""Run isolated browser scenarios or check a team's HTTPS deployment on request."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import os
from pathlib import Path
import secrets
import socket
import tempfile
from time import monotonic
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from playwright.async_api import async_playwright, expect


DISH = "Хачапури по-аджарски"
NEW_DISH = "Тыквенный суп"


def build_server(base, directory):
    # Engines are constructed when service modules are imported.
    os.environ.update(
        APP_ENV="test", AUTH_SECRET=secrets.token_hex(32), INTERNAL_TOKEN=secrets.token_hex(32),
        DEMO_ADMIN_EMAIL="admin@example.test", DEMO_ADMIN_PASSWORD=secrets.token_urlsafe(20),
        CATALOG_URL=base, USERS_URL=base, RECOMMENDATIONS_URL=base,
        CATALOG_SEED_DEMO="true", CATALOG_TEST_MODE="1", CATALOG_EMBEDDING_PROVIDER="test",
        LLM_BASE_URL=f"{base}/v1", LLM_API_KEY="fixture-only", LLM_MODEL="gastrogid-load-fixture",
        RECOMMENDATIONS_WORKER_ENABLED="true", RECOMMENDATIONS_CONCURRENCY="1",
        RECOMMENDATIONS_FAST_PATH="true", RECOMMENDATIONS_COMPONENT_SEARCH="true",
        LANGFUSE_ENABLED="false", LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false",
        NO_PROXY="127.0.0.1,localhost",
    )
    for service in ("catalog", "users", "recommendations"):
        os.environ[f"{service.upper()}_DATABASE_URL"] = f"sqlite:///{directory}/{service}.db"

    from benchmarks.model_fixture import app as model
    from services.catalog.app import app as catalog
    from services.recommendations.app import app as recommendations
    from services.users.app import app as users

    services = (catalog, users, recommendations, model)

    @asynccontextmanager
    async def lifespan(_):
        async with AsyncExitStack() as stack:
            for service in services:
                await stack.enter_async_context(service.router.lifespan_context(service))
            yield

    gateway = FastAPI(lifespan=lifespan)
    for service in services:
        gateway.routes.extend(service.routes)

    @gateway.get("/app/config.json")
    def config():
        return {"team_api_key_required": False, "show_sample_catalog": True}

    gateway.mount("/app", StaticFiles(directory=Path(__file__).resolve().parents[1] / "web", html=True))
    return uvicorn.Server(uvicorn.Config(gateway, log_level="warning"))


async def submit(page, button, path, method="POST"):
    async with page.expect_response(lambda r: r.request.method == method and r.url.endswith("/api/v1" + path)) as pending:
        await page.locator(button).click()
    response = await pending.value
    assert response.ok, f"{method} {path} failed with HTTP {response.status}"
    return await response.json() if response.status != 204 else None


async def login(page, base, admin=False, team_key=None):
    await page.goto(base + "/app/")
    if urlsplit(page.url)[:2] != urlsplit(base)[:2]:
        raise RuntimeError("Unexpected redirect before login")
    await expect(page.locator("#sample-catalog-notice")).to_be_visible(visible=not team_key)
    await page.locator("#account-button").click()
    if not admin:
        await page.locator('[data-auth-mode="register"]').click()
    if team_key:
        try:
            await page.locator("#auth-api-key").fill(team_key)
        except Exception:
            raise RuntimeError("Could not fill the team key field") from None
    email = os.environ["DEMO_ADMIN_EMAIL"] if admin else f"browser-{secrets.token_hex(8)}@example.test"
    password = os.environ["DEMO_ADMIN_PASSWORD"] if admin else secrets.token_urlsafe(20)
    await page.locator("#auth-email").fill(email)
    await page.locator("#auth-password").fill(password)
    auth = await submit(page, "#auth-submit", "/auth/login" if admin else "/auth/register")
    await expect(page.locator("#connection-pill.online")).to_be_visible()
    await expect(page.locator("#admin-nav")).to_be_visible(visible=admin)
    return {"Authorization": "Bearer " + auth["access_token"]}


async def save_profile(page, expected_allergens, *, budget=800, spice="mild"):
    profile = await submit(page, '#profile-form button[type="submit"]', "/me/profile", "PATCH")
    assert profile["default_budget_minor"] == budget * 100 and profile["spice_preference"] == spice
    await page.locator('.nav-item[data-page="home"]').click()
    await expect(page.locator("#results-section")).to_be_hidden()
    assert [a["code"] for a in profile["allergies"]] == expected_allergens


async def search(page, query):
    await page.locator('[data-mode="dish_search"]').click()
    await page.locator("#query-input").fill(query)
    response = await submit(page, "#search-submit", "/search")
    items = [hit["item"] for hit in response["items"]]
    if items:
        await expect(page.locator(".hit-card h3")).to_have_text([item["name"] for item in items])
    else:
        await expect(page.locator("#results-content")).to_contain_text("Подходящих блюд не нашлось")
    return items


async def meal_plan(page, query, *, timeout=30_000, expect_empty=False):
    await page.locator('[data-mode="meal_plan"]').click()
    await page.locator("#query-input").fill(query)
    start = monotonic()
    job = await submit(page, "#search-submit", "/recommendations")
    await expect(page.locator("#search-submit")).to_be_enabled(timeout=timeout)
    if expect_empty:
        await expect(page.locator("#results-content")).to_contain_text("Подходящих вариантов нет")
        await expect(page.locator(".option-card")).to_have_count(0)
    else:
        await expect(page.locator(".option-card").first).to_be_visible()
    print(f"Meal plan {job['id']}: {monotonic() - start:.2f}s", flush=True)
    return job["id"]


async def recommend(page, base, admin_headers, *, cached=False):
    job_id = await meal_plan(page, DISH)
    path = f"/api/v1/recommendations/{job_id}"
    await expect(page.locator(".option-card")).to_have_count(1)
    async with httpx.AsyncClient() as client:
        trace = await client.get(base + path + "/trace", headers=admin_headers)
        runs = trace.raise_for_status().json()["runs"]
    completed = {r["agent"] for r in runs if r["status"] == "completed"}
    expected = {"validator"} if cached else {"coordinator", "search", "nutrition", "planner", "validator"}
    assert completed == expected, runs
    hit = any("recommendation_cache=hit" in r["summary"] for r in runs)
    calls = sum(int(r["summary"].split("llm_calls=")[1]) for r in runs)
    assert hit == cached and (calls == 0) == cached
    item = await page.locator(".option-card li > span").first.inner_text()
    price = await page.locator(".option-price").inner_text()
    print(f"Recommendation: {item}, {price}, model calls={calls}, cache hit={hit}")
    return job_id, item, price


async def check_user(page, base, admin_headers):
    await page.locator('[data-page="profile"]').click()
    await page.locator('[name="default_budget_rub"]').fill("800")
    await page.locator('[name="spice_preference"]').select_option("mild")
    await save_profile(page, [])
    items = await search(page, DISH)
    assert items[0]["name"] == DISH and items[0]["price_minor"] == 69_000
    await expect(page.locator(".hit-card .menu-price").first).to_contain_text("690")
    await submit(page, ".hit-card:first-child [data-add-diary]", "/me/diary")
    await page.locator('.nav-item[data-page="diary"]').click()
    await expect(page.locator(".diary-entry h3")).to_have_text(DISH)
    await expect(page.locator(".summary-card").first).to_contain_text("900")
    await page.locator('.nav-item[data-page="home"]').click()

    first = await recommend(page, base, admin_headers)
    repeat = await recommend(page, base, admin_headers, cached=True)
    assert first[1:] == repeat[1:] and DISH in first[1] and "690" in first[2]
    await expect(page.locator(".option-card")).to_contain_text("900 ккал")
    await page.locator('[data-page="profile"]').click()
    await expect(page.locator('[name="default_budget_rub"]')).to_have_value("800")
    await page.locator("#add-allergy").click()
    await page.locator('[name="allergy_code"]').fill("milk")
    await save_profile(page, ["milk"])
    changed = await recommend(page, base, admin_headers)
    assert len({first[0], repeat[0], changed[0]}) == 3 and DISH not in changed[1]
    items = await search(page, DISH)
    assert items and all(any(a["code"] == "milk" and a["status"] == "declared_absent"
                             for a in item["allergens"]) for item in items)
    assert any(changed[1].startswith(item["name"] + " ·") for item in items)
    print("OK: registration, preferences, search, diary, cache, allergy filter")


async def check_publication(admin, visitor):
    await admin.locator("#admin-nav").click()
    await admin.locator("details.admin-details summary").click()
    for field, value in {"name": "Супная", "address": "Улица Тестовая, 1", "latitude": "55.75", "longitude": "37.62"}.items():
        await admin.locator(f'#admin-create-form [name="{field}"]').fill(value)
    restaurant = await submit(admin, '#admin-create-form button[type="submit"]', "/restaurants")
    await expect(admin.locator("#admin-restaurant")).to_have_value(restaurant["id"])
    await admin.locator("#admin-file").set_input_files({
        "name": "menu.html", "mimeType": "text/html",
        "buffer": f"<html><body><p>{NEW_DISH} | 380 ₽ | 250 г</p></body></html>".encode(),
    })
    await admin.locator('#admin-upload-form button[type="submit"]').click()
    summary = admin.locator("#admin-draft-form .admin-item summary")
    await expect(summary).to_contain_text(NEW_DISH, timeout=15_000)
    await summary.click()
    await expect(admin.locator('[name="price-0"]')).to_have_value("380")
    await admin.locator('[name="price-0"]').fill("390")
    await admin.locator("#admin-publish").click()
    await expect(admin.locator("#admin-status")).to_contain_text("Сначала сохраните изменения")
    await admin.locator('#admin-draft-form button[type="submit"]').click()
    await expect(admin.locator("#admin-status")).to_contain_text("Черновик сохранён")
    await expect(summary).to_contain_text("390")
    await admin.locator('.nav-item[data-page="home"]').click()
    before_publication = await search(admin, NEW_DISH)
    assert all(item["name"] != NEW_DISH for item in before_publication)
    await admin.locator("#admin-nav").click()
    await admin.locator("#admin-publish").click()
    await expect(admin.locator("#admin-status")).to_contain_text("Меню опубликовано")
    with_allergy = await search(visitor, NEW_DISH)
    assert all(item["name"] != NEW_DISH for item in with_allergy)
    await visitor.locator('[data-page="profile"]').click()
    await visitor.locator("[data-remove-allergy]").click()
    await save_profile(visitor, [])
    dish = (await search(visitor, NEW_DISH))[0]
    assert dish["name"] == NEW_DISH and dish["price_minor"] == 39_000 and dish["restaurant_id"] == restaurant["id"]
    assert dish["allergen_info_status"] == "unknown" and dish["nutrition"]["calories_kcal"] is None
    await expect(visitor.locator(".hit-card").first).to_contain_text("Калории не указаны")
    print("OK: HTML upload, draft review, publication, unknown allergens and nutrition")


async def check_public_site(page, agents):
    await page.locator('[data-page="profile"]').click()
    await page.locator('[name="default_budget_rub"]').fill("1200")
    await save_profile(page, [], budget=1200, spice="any")
    query = "Хачапури"
    items = await search(page, query)
    assert any(query.casefold() in item["name"].casefold() for item in items)
    entry = await submit(page, ".hit-card:first-child [data-add-diary]", "/me/diary")
    await page.locator('.nav-item[data-page="diary"]').click()
    await expect(page.locator(".diary-entry h3")).to_have_text(items[0]["name"])
    await submit(page, "[data-delete-diary]", f"/me/diary/{entry['id']}", "DELETE")
    await expect(page.locator("#diary-content")).to_contain_text("Пока нет записей")
    await page.locator('.nav-item[data-page="home"]').click()
    print("OK: public registration, profile, search, diary and removal", flush=True)
    if agents:
        first = await meal_plan(page, query, timeout=600_000)
        cards = await page.locator(".option-card").all_inner_texts()
        repeat = await meal_plan(page, query, timeout=600_000)
        assert first != repeat and cards == await page.locator(".option-card").all_inner_texts()
        print("OK: two distinct jobs, identical visible results")
    await page.locator('[data-page="profile"]').click()
    await page.locator("#add-allergy").click()
    await page.locator('[name="allergy_code"]').fill("milk")
    await save_profile(page, ["milk"], budget=1200, spice="any")
    filtered = await search(page, query)
    assert all(any(a["code"] == "milk" and a["status"] == "declared_absent" and a.get("evidence_id")
                   for a in item["allergens"]) for item in filtered)
    print(f"OK: public profile change, milk filter ({len(items)} → {len(filtered)} results)")
    if agents and not filtered:
        changed = await meal_plan(page, query, timeout=600_000, expect_empty=True)
        assert changed not in (first, repeat)
        print("OK: after allergy change no previous meal was returned")


async def exercise(base, *, team_key=None, agents=False):
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            visitor = await browser.new_page(timezone_id="UTC")
            errors = []
            visitor.on("pageerror", lambda error: errors.append(str(error)))
            await login(visitor, base, team_key=team_key)
            if team_key:
                await check_public_site(visitor, agents)
            else:
                admin = await browser.new_page(timezone_id="UTC")
                admin.on("pageerror", lambda error: errors.append(str(error)))
                headers = await login(admin, base, admin=True)
                await check_user(visitor, base, headers)
                await check_publication(admin, visitor)
            assert not errors, errors
        finally:
            await browser.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="HTTPS origin to check with a fresh test account and GASTRO_API_KEY")
    parser.add_argument("--agents", action="store_true", help="Check meal plans, repeat and allergy exclusion on the public site")
    args = parser.parse_args()
    if args.url:
        origin = urlsplit(args.url)
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.path not in ("", "/") or origin.query or origin.fragment):
            parser.error("--url must be an HTTPS origin without credentials or path")
        key = os.getenv("GASTRO_API_KEY", "").strip()
        if not key:
            parser.error("Set GASTRO_API_KEY for a public site")
        await exercise(args.url.rstrip("/"), team_key=key, agents=args.agents)
        return
    if args.agents:
        parser.error("--agents requires --url")
    with tempfile.TemporaryDirectory(prefix="gastrogid-browser-") as directory, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = build_server(base, directory)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(30), httpx.AsyncClient() as client:
                while not server.started or not (await client.get(base + "/ready")).is_success:
                    if task.done():
                        await task
                        raise RuntimeError("Server failed to start")
                    await asyncio.sleep(0.1)
            await exercise(base)
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    asyncio.run(main())
