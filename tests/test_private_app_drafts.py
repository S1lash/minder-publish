"""Exercise private app drafts through the same owner session as the library."""

import io
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from minder_publish.server.app import create_app
from minder_publish.server.app_drafts import AppDrafts
from minder_publish.server.config import Config
from minder_publish.server.repository import Repository
from test_http import publish, sign_in


DRAFTS = "/api/v1/apps/drafts"
ORIGIN = "https://publish.test"


@asynccontextmanager
async def instance(path, mode):
    config = Config(
        data_dir=path,
        base_url=ORIGIN,
        secret="test-only-secret-" * 4,
        testing=True,
        app_hosting_mode=mode,
    )
    app = create_app(config)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            follow_redirects=True,
        ) as client:
            yield app, client


async def test_disabled_creates_no_app_tables_or_routes(tmp_path):
    async with instance(tmp_path, "disabled") as (app, client):
        app.state.auth.bootstrap("owner", "a long test passphrase")
        def assert_stock_markup(response):
            assert response.status_code == 200
            assert '<span class="capacity-percent"' in response.text
            for private_markup in ("applications-view", "create-application", "applications-capacity"):
                assert private_markup not in response.text

        private_assets = (
            "applications.html", "applications.js", "applications.css",
            "applications-capacity.html", "applications-capacity.js", "applications-capacity.css",
            "applications-messages.json", "applications-connection.js",
        )
        for authenticated in (False, True):
            if authenticated:
                owner_headers = await sign_in(client)
            assert_stock_markup(await client.get("/"))
            assert_stock_markup(await client.get("/login?return_to=%2Fapps"))
            session = (await client.get("/api/v1/session")).json()["data"]
            assert session["authenticated"] is authenticated
            assert "application_hosting" not in session
            for asset in private_assets:
                assert (await client.get("/static/" + asset)).status_code == 404
                assert (await client.head("/static/" + asset)).status_code == 404
            legacy = await client.get("/apps", follow_redirects=False)
            assert legacy.status_code == 303 and legacy.headers["location"] == ORIGIN + "/p/apps"

        public_messages = (await client.get("/static/messages.json")).json()
        assert "Application draft access is unavailable." not in public_messages
        assert "Upload build" not in public_messages
        assert public_messages["Manage connected apps and devices"]["en"] == "Manage connected apps and devices"
        capabilities = (await client.get("/api/v1/capabilities")).json()["data"]
        assert capabilities["supported_kinds"] == ["file", "site"]
        assert "application_hosting" not in capabilities
        for endpoint in ("/api/v1/apps", "/api/v1/apps/capacity", "/api/v1/apps/cli/capabilities",
                         "/api/v1/apps/" + "a" * 32 + "/metadata", DRAFTS):
            assert (await client.get(endpoint)).status_code == 404
        assert (await client.post(DRAFTS, headers=owner_headers, json={})).status_code in (404, 405)
        assert (await client.get("/healthz")).status_code == 200
        with sqlite3.connect(app.state.config.db_path) as connection:
            assert not connection.execute(
                """SELECT 1 FROM sqlite_master WHERE name GLOB 'app_draft*'
                   OR name GLOB 'app_deployment*' OR name GLOB 'app_link*' OR name='app_metadata'"""
            ).fetchone()


async def test_enabled_without_runner_reports_catalog_capacity(tmp_path):
    async with instance(tmp_path, "enabled") as (app, client):
        app.state.auth.bootstrap("owner", "a long test passphrase")
        await sign_in(client)
        response = await client.get("/api/v1/apps/capacity")
        assert response.status_code == 200
        assert response.json()["data"] == {
            "runner_available": False, "capacity": {
                "applications": {"used": 0, "limit": app.state.app_drafts.policy["catalog_limit"]},
                **{name: {"used": None, "limit": None}
                   for name in ("slots", "memory_mib", "cpu_millis", "storage_mib")},
            },
        }


async def test_draft_requires_a_supported_persistent_volume_size(tmp_path):
    intent = {"request_id": "a" * 32, "name": "Synthetic volume"}
    async with instance(tmp_path, "enabled") as (app, client):
        app.state.auth.bootstrap("owner", "a long test passphrase")
        headers = await sign_in(client)
        minimum = app.state.app_drafts.policy["minimum_volume_mib"]
        denied = await client.post(DRAFTS, headers=headers, json=intent | {"storage_mib": minimum - 1})
        assert denied.status_code == 400
        accepted = await client.post(DRAFTS, headers=headers, json=intent | {"storage_mib": minimum})
        assert accepted.status_code == 201
        assert accepted.json()["data"]["resources"]["storage_mib"] == minimum


async def test_owner_draft_survives_restart_and_is_idempotent(tmp_path):
    intent = {"request_id": "a" * 32, "name": "Synthetic report"}
    async with instance(tmp_path, "enabled") as (app, client):
        app.state.auth.bootstrap("owner", "a long test passphrase")
        owner_headers = await sign_in(client)

        assert (await client.post(DRAFTS, json=intent)).status_code == 403
        token = app.state.auth.create_token("materials management", "materials:manage")["token"]
        device = {"Authorization": "Bearer " + token}
        assert (await client.post(DRAFTS, content=b"{", headers=device)).status_code == 403
        assert (await client.get(DRAFTS, headers=device)).status_code == 403

        created = await client.post(DRAFTS, json=intent, headers=owner_headers)
        assert created.status_code == 201
        draft = created.json()["data"]
        assert draft["state"] == "draft"
        assert draft["resources"] == {"cpu_millis": 250, "memory_mib": 256, "storage_mib": 0}
        assert "stable_url" not in draft
        mismatch = await client.post(DRAFTS, json=intent | {"name": "Different"}, headers=owner_headers)
        assert mismatch.status_code == 409
        assert (await client.get("/healthz")).status_code == 200
        file, _ = await publish(app, client)
        assert file["kind"] == "file"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as site:
            site.writestr("index.html", "<h1>Static result</h1>")
        site, _ = await publish(app, client, kind="site", body=archive.getvalue(), filename="site.zip")
        assert site["kind"] == "site"

    async with instance(tmp_path, "enabled") as (app, client):
        owner_headers = await sign_in(client)
        repeated = await client.post(DRAFTS, json=intent, headers=owner_headers)
        assert repeated.status_code == 200
        assert repeated.json()["data"] == draft
        catalog = (await client.get(DRAFTS)).json()["data"]
        assert catalog["items"] == [draft]
        assert catalog["runner_status"] == "unavailable"
        cancelled = await client.delete(f"{DRAFTS}/{draft['id']}", headers=owner_headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["data"]["state"] == "cancelled"
        assert (await client.post(DRAFTS, json=intent, headers=owner_headers)).json()["data"]["state"] == "cancelled"

    async with instance(tmp_path, "disabled") as (app, client):
        await sign_in(client)
        assert (await client.get(DRAFTS)).status_code == 404
        library = (await client.get("/api/v1/publications")).json()["data"]
        assert {item["id"] for item in library["items"]} == {file["id"], site["id"]}


async def test_broken_optional_schema_does_not_stop_publication(tmp_path):
    async with instance(tmp_path, "disabled") as (app, _):
        app.state.auth.bootstrap("owner", "a long test passphrase")
        with sqlite3.connect(app.state.config.db_path) as connection:
            connection.execute("CREATE TABLE app_draft (id TEXT PRIMARY KEY)")

    async with instance(tmp_path, "enabled") as (app, client):
        await sign_in(client)
        assert (await client.get(DRAFTS)).status_code == 503
        assert (await client.get("/healthz")).status_code == 200
        material, _ = await publish(app, client)
        assert material["kind"] == "file"


def test_concurrent_drafts_reserve_single_catalog_slot_and_expiry_releases_it(tmp_path):
    from minder_publish.errors import PublishError

    repository = Repository(tmp_path / "instance.sqlite")
    repository.initialize()
    instant = [1000]
    catalog = AppDrafts(repository, clock=lambda: instant[0])
    catalog.policy["catalog_limit"] = 1
    catalog.initialize()

    def authorize(connection):
        assert connection.in_transaction

    def create(number):
        try:
            return catalog.plan({"request_id": f"{number:032x}", "name": "Report"}, authorize)
        except PublishError as error:
            assert error.code == "app_catalog_full"
            return None

    with ThreadPoolExecutor(max_workers=2) as tasks:
        accepted = [draft for draft in tasks.map(create, (1, 2)) if draft]
    assert len(accepted) == 1 and accepted[0][1]
    assert catalog.catalog()["items"] == [accepted[0][0]]
    instant[0] = accepted[0][0]["expires_at"]
    assert create(3)[1]



def test_chromium_public_materials_when_application_hosting_is_disabled(tmp_path, monkeypatch):
    if not os.getenv("PUBLISH_APP_BROWSER_CHROMIUM") or not os.getenv("PUBLISH_APP_BROWSER_PLAYWRIGHT"):
        pytest.skip("Set disposable Chromium executable and Playwright module paths")
    node = shutil.which("node")
    assert node
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        root = f"http://publish.localhost:{port}"
        monkeypatch.setenv("PUBLISH_APP_HOSTING", "disabled")
        monkeypatch.setenv("PUBLISH_BASE_URL", root)
        monkeypatch.setenv("PUBLISH_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("PUBLISH_SECRET", "isolated-off-profile-browser-test-" * 2)
        app = create_app(Config.from_env())
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
        server = uvicorn.Server(config)
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and time.monotonic() < deadline and worker.is_alive():
                time.sleep(.02)
            assert server.started
            app.state.auth.bootstrap("owner", "a long test passphrase")
            script = Path(__file__).with_name("public_materials_browser.cjs")
            result = subprocess.run([node, str(script), root], capture_output=True, text=True, timeout=75)
            assert result.returncode == 0, result.stderr
        finally:
            server.should_exit = True
            worker.join(timeout=5)
