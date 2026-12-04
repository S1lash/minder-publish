"""Preserve content-origin paths when the private owner console is installed."""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient

from minder_publish.server import app_release
from minder_publish.server.app import create_app
from minder_publish.server.app_runner_client import RunnerUnavailable
from minder_publish.server.config import Config
from conftest import BrowserClient
from test_http_security import upload_site
from test_private_app_release_integration import RecordedRunner


def console_app(tmp_path, monkeypatch, control, *, runner=RecordedRunner, legacy=()):
    monkeypatch.setattr(app_release, "AppRunnerClient", runner)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    config = tmp_path / "runner.json"
    config.write_text(json.dumps({
        "url": "https://127.0.0.1:8443", "ca_file": "test-ca", "cert_file": "test-cert", "key_file": "test-key",
        "peer_sha256": "0" * 64, "app_domain": "publish.operator.test", "app_origin_mode": "wildcard",
        "staging_dir": str(spool),
    }))
    return create_app(Config(
        data_dir=tmp_path / "data", base_url=control, legacy_hosts=legacy, app_hosting_mode="enabled",
        app_runner_config=config, testing=True, secret="synthetic-private-run" * 4,
    ))


async def test_application_metadata_upgrades_old_catalog_and_preserves_deployment(tmp_path, monkeypatch):
    control = "https://publish.operator.test"
    password = "a synthetic test passphrase"
    intent = {"name": "Original title", "request_id": "1" * 32}
    app = console_app(tmp_path, monkeypatch, control)

    async def sign_in(client):
        login = await client.post("/api/v1/auth/login", headers={"Origin": control},
                                  json={"username": "owner", "password": password})
        assert login.status_code == 200
        return {"Origin": control, "X-CSRF-Token": login.json()["data"]["csrf_token"]}

    async with app.router.lifespan_context(app):
        app.state.auth.bootstrap("owner", password)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=control) as client:
            owner = await sign_in(client)
            draft = await client.post("/api/v1/apps/drafts", headers=owner, json=intent)
            identifier = draft.json()["data"]["id"]
            path = "/api/v1/apps/" + identifier
            assert (await client.patch(path + "/link", headers=owner, json={"name": "original-app"})).status_code == 200
            image = b"synthetic image archive"
            digest = "sha256:" + hashlib.sha256(image).hexdigest()
            staged = await client.put(path + "/images/" + digest, content=image, headers=owner | {
                "Content-Type": "application/octet-stream", "X-Publish-Request-Id": "2" * 32,
            })
            assert staged.status_code == 201
            token = app.state.auth.create_token("synthetic device", "materials:manage")["token"]

        # A pre-migration database has the application and its release, with no metadata table.
        with app.state.core.repository.connect(immediate=True) as connection:
            connection.execute("DROP TABLE IF EXISTS app_metadata")

    app = create_app(app.state.config)
    metadata_path = path + "/metadata"
    updated = {"title": "Сводка", "description": "First line\nSecond line", "metadata_version": 1}
    request = {"title": " Сводка ", "description": updated["description"], "expected_version": 0}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=control) as guest:
            assert (await guest.get(metadata_path)).status_code == 401
            assert (await guest.patch(metadata_path, json=request)).status_code == 401
            device = {"Authorization": "Bearer " + token}
            assert (await guest.get(metadata_path, headers=device)).status_code == 403
            assert (await guest.patch(metadata_path, headers=device, json=request)).status_code == 403

            owner = await sign_in(guest)
            assert (await guest.get(metadata_path)).json()["data"] == {
                "title": "Original title", "description": "", "metadata_version": 0,
            }
            without_csrf = await guest.patch(metadata_path, headers={"Origin": control}, json=request)
            assert without_csrf.status_code == 403
            rejected_origin = await guest.patch(metadata_path, headers=owner | {
                "Origin": "https://a-" + identifier + ".publish.operator.test",
            }, json=request)
            assert rejected_origin.status_code == 403
            for change, field in (({"title": " "}, "title"), ({"description": "\x00"}, "description"),
                                  ({"expected_version": True}, "expected_version")):
                invalid = await guest.patch(metadata_path, headers=owner, json=request | change)
                assert invalid.status_code == 400 and invalid.json()["field"] == field
            limit = app.state.core.policy_settings()["limits"]["summary_characters"]
            oversized = await guest.patch(metadata_path, headers=owner, json=request | {"description": "x" * (limit + 1)})
            assert oversized.status_code == 400 and oversized.json()["limit"] == limit

            before = app.state.app_drafts.deployments.get(identifier)
            assert (await guest.patch(metadata_path, headers=owner, json=request)).json()["data"] == updated
            assert (await guest.patch(metadata_path, headers=owner, json=request)).json()["data"] == updated
            stale = await guest.patch(metadata_path, headers=owner, json=request | {"title": "Another title"})
            assert stale.status_code == 409 and stale.json()["code"] == "app_metadata_changed"
            assert (await guest.get(metadata_path)).json()["data"] == updated
            assert app.state.app_drafts.deployments.get(identifier) == before

            item, = (await guest.get("/api/v1/apps")).json()["data"]["items"]
            assert {key: item[key] for key in updated} == updated
            assert item["name"] == updated["title"]
            assert item["short_url"] == control + "/p/original-app"
            replay = await guest.post("/api/v1/apps/drafts", headers=owner, json=intent)
            assert replay.status_code == 200
            assert replay.json()["data"]["id"] == identifier
            assert replay.json()["data"]["name"] == intent["name"]

    app = create_app(app.state.config)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url=control) as client:
            owner = await sign_in(client)
            assert (await client.get(metadata_path)).json()["data"] == updated
            cleared = await client.patch(metadata_path, headers=owner, json={
                "title": updated["title"], "description": "", "expected_version": 1,
            })
            assert cleared.json()["data"] == updated | {"description": "", "metadata_version": 2}


async def test_application_console_path_preserves_existing_material_routes(tmp_path, monkeypatch):
    control = "https://publish.operator.test"
    legacy = "old.operator.test"
    app = console_app(tmp_path, monkeypatch, control, legacy=(legacy,))
    async with app.router.lifespan_context(app):
        app.state.auth.bootstrap("owner", "a synthetic test passphrase")
        async with AsyncClient(transport=ASGITransport(app=app), base_url=control, follow_redirects=True) as raw:
            browser = BrowserClient(raw)
            marker = "<html>Existing site route</html>"
            material, _ = await upload_site(app, browser, entry="index.html", html=marker, supports_link_names=True)
            opening = await browser.get(material["stable_url"])
            assert marker in opening.text
            origin = urlsplit(str(opening.url))
            assert origin.hostname.startswith("r-")
            response = await raw.get(f"{origin.scheme}://{origin.netloc}/apps", headers={"Accept": "text/html"},
                                     follow_redirects=False)
            assert (response.status_code, response.text) == (200, marker)
            response = await raw.get(f"https://{legacy}/apps", follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == f"{control}/p/apps"
            response = await raw.get("/apps", follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == "/login?return_to=%2Fapps"
            login = await raw.post("/api/v1/auth/login", headers={"Origin": control},
                                   json={"username": "owner", "password": "a synthetic test passphrase"})
            assert login.status_code == 200
            owner = raw.cookies.get(app.state.config.owner_cookie)
            csrf = app.state.auth.csrf(owner)
            app_origin = "https://a-" + "1" * 32 + ".publish.operator.test"
            sibling = await raw.post("/api/v1/apps/drafts", headers={"Origin": app_origin, "X-CSRF-Token": csrf},
                                     json={"name": "Draft", "request_id": "1" * 32})
            assert sibling.status_code == 403 and sibling.json()["code"] == "csrf_rejected"
            own_origin = await raw.post("/api/v1/apps/drafts", headers={"Origin": control, "X-CSRF-Token": csrf},
                                        json={"name": "Draft", "request_id": "1" * 32})
            assert own_origin.status_code == 201
            identifier = own_origin.json()["data"]["id"]
            owner_headers = {"Origin": control, "X-CSRF-Token": csrf}
            path = "/api/v1/apps/" + identifier
            assert (await raw.patch(path + "/link", headers=owner_headers, json={"name": "initial-app"})).status_code == 200
            image = b"synthetic image archive"
            digest = "sha256:" + hashlib.sha256(image).hexdigest()
            staged = await raw.put(path + "/images/" + digest, content=image, headers=owner_headers | {
                "Content-Type": "application/octet-stream", "X-Publish-Request-Id": "2" * 32,
            })
            assert staged.status_code == 201
            revision = staged.json()["data"]["id"]
            renamed = await raw.patch(path + "/address", headers=owner_headers, json={
                "name": "current-app", "keep_previous": False, "expected_name": "initial-app",
            })
            assert renamed.status_code == 200

    disabled = create_app(replace(app.state.config, app_hosting_mode="disabled", app_runner_config=None))
    async with disabled.router.lifespan_context(disabled):
        async with AsyncClient(transport=ASGITransport(app=disabled), base_url=control, follow_redirects=True) as raw:
            browser = BrowserClient(raw)
            assert marker in (await browser.get(material["stable_url"])).text
            response = await raw.get(f"https://{legacy}/apps", follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == f"{control}/p/apps"
            assert 'id="applications-view"' not in (await raw.get("/")).text
            request = {"headers": {"Accept": "text/html"}, "follow_redirects": False}
            assert (await raw.get("/p/initial-app", **request)).status_code == 404
            assert (await raw.get("/p/current-app", **request)).status_code == 404
            origin = f"https://a-{identifier}.publish.operator.test"
            assert (await raw.get(origin + "/", follow_redirects=False)).status_code >= 400

    restored = create_app(app.state.config)
    async with restored.router.lifespan_context(restored):
        async with AsyncClient(transport=ASGITransport(app=restored), base_url=control) as raw:
            assert (await raw.post("/api/v1/auth/login", headers={"Origin": control},
                                   json={"username": "owner", "password": "a synthetic test passphrase"})).status_code == 200
            catalog = (await raw.get("/api/v1/apps")).json()["data"]
            item, = catalog["items"]
            assert item["id"] == identifier and item["pending"]["id"] == revision
            assert item["short_url"] == control + "/p/current-app" and item["link"]["access"] == "private"
            assert catalog["drafts"] == []
            assert (await raw.get("/p/initial-app", headers={"Accept": "text/html"})).status_code == 404


async def test_capacity_is_owner_only_and_catalog_survives_runner_outage(tmp_path, monkeypatch):
    control = "https://publish.operator.test"
    runner_calls = []

    class CapacityRunner(RecordedRunner):
        def capacity(self):
            runner_calls.append(None)
            if len(runner_calls) > 1:
                raise RunnerUnavailable("Synthetic runner interruption")
            return super().capacity()

    app = console_app(tmp_path, monkeypatch, control, runner=CapacityRunner)
    async with app.router.lifespan_context(app):
        app.state.auth.bootstrap("owner", "a synthetic test passphrase")
        async with AsyncClient(transport=ASGITransport(app=app), base_url=control) as raw:
            capacity_path = "/api/v1/apps/capacity"
            assert (await raw.get(capacity_path)).status_code == 401
            token = app.state.auth.create_token("Management device", "materials:manage")["token"]
            denied = await raw.get(capacity_path, headers={"Authorization": "Bearer " + token})
            assert denied.status_code == 403
            assert runner_calls == []
            login = await raw.post("/api/v1/auth/login", headers={"Origin": control},
                                   json={"username": "owner", "password": "a synthetic test passphrase"})
            assert login.status_code == 200
            owner = raw.cookies.get(app.state.config.owner_cookie)
            headers = {"Origin": control, "X-CSRF-Token": app.state.auth.csrf(owner)}

            async def draft(request_id):
                response = await raw.post("/api/v1/apps/drafts", headers=headers,
                                          json={"name": "Draft", "request_id": request_id * 32})
                assert response.status_code == 201
                return response.json()["data"]["id"]

            await draft("a")
            cancelled = await draft("b")
            promoted = await draft("c")
            app.state.app_drafts.deployments.stage(
                promoted, "d" * 32, "sha256:" + "e" * 64, lambda _: None, expected_version=None,
            )
            assert (await raw.delete("/api/v1/apps/drafts/" + cancelled, headers=headers)).status_code == 200
            result = await raw.get(capacity_path)
            assert result.status_code == 200
            assert "no-store" in result.headers["cache-control"]
            applications = {"used": 2, "limit": app.state.app_drafts.policy["catalog_limit"]}
            metrics = RecordedRunner().capacity()
            assert result.json()["data"] == {"runner_available": True, "capacity": {"applications": applications} | metrics}
            catalog = (await raw.get("/api/v1/apps")).json()["data"]
            assert catalog["usage"]["runner_available"] is False
            assert len(runner_calls) == 2
            drafts = app.state.app_drafts
            then = drafts.clock() + drafts.policy["draft_ttl_seconds"] + 1
            monkeypatch.setattr(drafts, "clock", lambda: then)
            result = await raw.get(capacity_path)
            assert result.status_code == 200
            assert result.json()["data"] == {
                "runner_available": False,
                "capacity": {"applications": applications | {"used": 1}} | {
                    name: {"used": None, "limit": None} for name in metrics
                },
            }


async def test_application_catalog_matches_runner_after_restart(tmp_path, monkeypatch):
    control = "https://publish.operator.test"
    instances = []

    class RestartingRunner(RecordedRunner):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            instances.append(self)

    app = console_app(tmp_path, monkeypatch, control, runner=RestartingRunner)
    runner, = instances
    async with app.router.lifespan_context(app):
        app.state.auth.bootstrap("owner", "a synthetic test passphrase")
        async with AsyncClient(transport=ASGITransport(app=app), base_url=control) as raw:
            login = await raw.post("/api/v1/auth/login", headers={"Origin": control},
                                   json={"username": "owner", "password": "a synthetic test passphrase"})
            headers = {"Origin": control, "X-CSRF-Token": login.json()["data"]["csrf_token"]}
            deploy = app.state.app_drafts.deployments
            async def run(number):
                response = await raw.post("/api/v1/apps/drafts", headers=headers, json={
                    "name": f"Application {number}", "request_id": str(number) * 32,
                })
                app_id = response.json()["data"]["id"]
                revision, _ = deploy.stage(app_id, "d" * 32, "sha256:" + "e" * 64, lambda _: None, expected_version=None)
                state, fence = deploy.runtime_intent(app_id)
                assert state == "draining"
                deploy.confirm_stopped(fence)
                fence = deploy.begin(app_id, revision["id"], revision["digest"], lambda _: None,
                                     expected_version=deploy.get(app_id)["version"])
                ticket = deploy.launch(fence)
                assert deploy.confirm_ready(ticket, application_ready=True, gateway_ready=True)
                runner.running[app_id] = ticket
                return app_id, revision

            first, first_revision = await run(1)
            second, _ = await run(2)
            runner.running.clear()  # Executor restarted independently and fenced its workloads.
            third, third_revision = await run(3)
            before = (await raw.get("/api/v1/apps")).json()["data"]
            assert before["usage"]["capacity"]["slots"] == {"used": 1, "limit": 2}
            by_id = {item["id"]: item for item in before["items"]}
            assert [by_id[key]["state"] for key in (first, second, third)] == ["draining", "draining", "running"]
            assert by_id[first]["current"]["id"] == first_revision["id"]
            assert by_id[third]["current"]["id"] == third_revision["id"]
            assert "runtime_unverified" not in by_id[third]
            assert all("token" not in item for item in by_id.values())

            def unavailable():
                raise RunnerUnavailable("Synthetic runner interruption")

            runner.runtime_state = unavailable
            offline = (await raw.get("/api/v1/apps")).json()["data"]
            assert offline["usage"]["runner_available"] is False
            assert next(item for item in offline["items"] if item["id"] == third)["runtime_unverified"] is True
            assert deploy.route(third) == runner.running[third]


def test_chromium_owner_console_upload_details_and_launch(tmp_path, monkeypatch):
    chromium = os.getenv("PUBLISH_APP_BROWSER_CHROMIUM")
    playwright = os.getenv("PUBLISH_APP_BROWSER_PLAYWRIGHT")
    if not chromium or not playwright:
        pytest.skip("Set disposable Chromium executable and Playwright module paths")
    node, openssl = shutil.which("node"), shutil.which("openssl")
    assert node and openssl
    import uvicorn

    class RetriedRunner(RecordedRunner):
        attempts = 0

        def upload(self, *args, **kwargs):
            type(self).attempts += 1
            if self.attempts == 1:
                raise RunnerUnavailable("Synthetic upload interruption")
            return super().upload(*args, **kwargs)

        def request(self, ticket, method, target, content_type, body):
            if target == "/":
                assert self.running[ticket.app_id] == ticket
                return 200, {"content-type": "text/html; charset=utf-8"}, b"<h1>Ready</h1>"
            return super().request(ticket, method, target, content_type, body)

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=publish.operator.test", "-out", cert, "-keyout", key],
                   check=True, capture_output=True, timeout=10)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        control = f"https://publish.operator.test:{port}"
        app = console_app(tmp_path, monkeypatch, control, runner=RetriedRunner)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False,
                                ssl_certfile=cert, ssl_keyfile=key)
        server = uvicorn.Server(config)
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and time.monotonic() < deadline and worker.is_alive():
                time.sleep(.02)
            assert server.started
            app.state.auth.bootstrap("owner", "a synthetic test passphrase")
            result = subprocess.run([node, "-e", r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
(async () => {
    const browser = await chromium.launch({executablePath: process.argv[1], headless: true, timeout: 25000,
        args: ['--no-proxy-server', '--host-resolver-rules=MAP *.operator.test 127.0.0.1']});
    try {
        const context = await browser.newContext({ignoreHTTPSErrors: true});
        const page = await context.newPage();
        page.setDefaultTimeout(10000);
        page.on('pageerror', error => console.error(error));
        const root = process.argv[3];
        const drafts = [], uploads = [], starts = [];
        const statisticRequests = [];
        page.on('request', request => {
            const path = new URL(request.url()).pathname;
            if (request.method() === 'POST' && path === '/api/v1/apps/drafts') drafts.push(request.postDataJSON());
            if (request.method() === 'POST' && path.endsWith('/start')) starts.push(request.postDataJSON());
            if (path.endsWith('/statistics')) statisticRequests.push([request.method(), new URL(request.url()).search]);
            if (request.method() === 'PUT' && path.includes('/images/')) {
                uploads.push([path, request.headers()['x-publish-request-id']]);
            }
        });
        await page.goto(root + '/apps');
        assert.equal(new URL(page.url()).pathname, '/login');
        assert.equal(new URL(page.url()).searchParams.get('return_to'), '/apps');
        await page.goto(root + '/login');
        await page.getByLabel('Username').fill('owner');
        await page.getByLabel('Password', {exact: true}).fill('a synthetic test passphrase');
        await Promise.all([page.waitForURL(root + '/'), page.getByRole('button', {name: 'Sign in'}).click()]);
        const appsView = page.getByRole('navigation', {name: 'Library views'}).getByRole('link', {name: 'Applications'});
        await appsView.click();
        await page.waitForURL(root + '/apps');
        await appsView.and(page.locator('[aria-current=page]')).waitFor();
        await page.getByRole('button', {name: 'Upload build'}).click().catch(async error => { throw new Error(error.message + '\n' + await page.locator('body').innerText()); });
        const creation = page.locator('#app-stage-dialog');
        await creation.getByRole('combobox', {name: /^Access /}).click();
        await creation.getByRole('option', {name: /^Password-protected/}).click();
        await creation.getByRole('button', {name: 'Generate strong password'}).click();
        assert.ok((await creation.getByLabel('Password', {exact: true}).inputValue()).length >= 20);
        await creation.getByRole('button', {name: 'Show password', exact: true}).click();
        assert.equal(await creation.getByLabel('Password', {exact: true}).getAttribute('type'), 'text');
        await creation.getByRole('button', {name: 'Hide password', exact: true}).click();
        assert.equal(await creation.getByLabel('Hours', {exact: true}).inputValue(), '24');
        await creation.getByRole('combobox', {name: /^Access /}).click();
        await creation.getByRole('option', {name: /^Only me/}).click();
        await page.getByLabel('Name', {exact: true}).fill('Console fixture');
        await page.getByLabel('Short link', {exact: true}).fill('console-fixture');
        await page.getByLabel('CPU (millicores)').fill('300');
        await page.getByLabel('Memory (MiB)').fill('192');
        await page.getByLabel('Build archive').setInputFiles({name: 'fixture.tar', mimeType: 'application/octet-stream',
            buffer: Buffer.from('synthetic image fixture')});
        const stage = page.locator('#app-stage-dialog').getByRole('button', {name: 'Upload build'});
        await stage.click();
        await page.getByRole('alert').filter({hasText: 'Publish could not reach the application runner.'}).waitFor().catch(async error => { throw new Error(error.message + '\nINVALID ' + JSON.stringify(await page.locator('#app-image :invalid').evaluateAll(nodes => nodes.map(n => [n.name, n.value, n.validationMessage]))) + '\n' + await creation.innerText()); });
        await stage.click();
        const card = page.locator('.apps-card', {hasText: 'Console fixture'});
        await card.waitFor();
        assert.equal(await card.getByRole('button', {name: 'Copy link: Console fixture'}).count(), 1);
        await card.getByRole('button', {name: 'Review: Console fixture'}).click();
        const details = page.locator('#app-details-dialog');
        await details.getByText('Build pending review', {exact: true}).waitFor();
        assert.equal(starts.length, 0);
        assert.equal(await details.getByRole('tab', {name: 'Releases'}).getAttribute('aria-selected'), 'true');
        assert.equal(drafts.length, 1);
        const selectedAppId = new URL(uploads[0][0], root).pathname.split('/')[4];
        await details.getByRole('button', {name: 'Upload new build', exact: true}).click();
        const stageDialog = page.locator('#app-stage-dialog');
        const appChoice = stageDialog.getByLabel('Application', {exact: true});
        assert.equal(await appChoice.isDisabled(), true);
        await appChoice.evaluate(select => { select.add(new Option('Other app', 'other-app')); select.value = 'other-app'; });
        await stageDialog.getByLabel('Build archive').setInputFiles({name: 'other.tar', mimeType: 'application/octet-stream', buffer: Buffer.from('another fixture')});
        let contextualTarget;
        await page.route(url => url.pathname.includes('/images/'), async route => {
            contextualTarget = new URL(route.request().url()).pathname;
            await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({data: {}})});
        }, {times: 1});
        await stageDialog.getByRole('button', {name: 'Upload build', exact: true}).click();
        await stageDialog.waitFor({state: 'hidden'});
        assert.ok(contextualTarget.includes('/apps/' + selectedAppId + '/images/'));
        await details.getByRole('button', {name: 'Close', exact: true}).last().click();
        await page.getByRole('button', {name: 'Upload build', exact: true}).click();
        assert.equal(await appChoice.isEnabled(), true);
        await stageDialog.getByRole('button', {name: 'Cancel'}).click();
        await card.getByRole('button', {name: 'Review: Console fixture'}).click();
        assert.equal(uploads.length, 3);
        assert.deepEqual(uploads[0], uploads[1]);
        await details.getByRole('tab', {name: 'Overview'}).click();
        const overview = details.locator('#app-pane-overview');
        await overview.getByRole('heading', {name: 'Resources'}).waitFor();
        await overview.getByText('300', {exact: true}).waitFor();
        await overview.getByText('192', {exact: true}).waitFor();
        const dimensions = await details.boundingBox();
        await details.getByRole('tab', {name: 'Access'}).click();
        assert.deepEqual(await details.boundingBox(), dimensions);
        assert.equal(await details.getByRole('link', {name: root + '/p/console-fixture'}).getAttribute('href'), root + '/p/console-fixture');
        await details.getByRole('combobox', {name: /^Access /}).click();
        await details.getByRole('option', {name: /^Password-protected/}).click();
        const accessPassword = details.getByLabel('Password', {exact: true});
        await accessPassword.fill('a synthetic app password');
        await details.getByRole('button', {name: 'Show password', exact: true}).click();
        assert.equal(await accessPassword.getAttribute('type'), 'text');
        await details.getByRole('button', {name: 'Hide password', exact: true}).click();
        assert.equal(await accessPassword.getAttribute('type'), 'password');
        await details.getByRole('tab', {name: 'Overview'}).click();
        const editLink = overview.getByRole('button', {name: 'Edit link', exact: true});
        const linkEditor = page.getByRole('dialog', {name: 'Edit link', exact: true});
        await editLink.click();
        await linkEditor.getByLabel('Link name', {exact: true}).fill('console-renamed');
        assert.equal(await linkEditor.locator('output').textContent(), root + '/p/console-renamed');
        await linkEditor.getByLabel('Keep previous address active').check();
        await linkEditor.getByText('Link previews in chats', {exact: true}).click();
        await linkEditor.getByRole('combobox', {name: /^New address/}).click();
        await linkEditor.getByRole('option', {name: 'Off', exact: true}).click();
        await linkEditor.getByRole('button', {name: 'Save', exact: true}).click();
        await linkEditor.getByRole('status').filter({hasText: 'Link saved.'}).waitFor();
        const history = linkEditor.getByRole('region', {name: 'Previous links'});
        await history.getByText(root + '/p/console-fixture', {exact: true}).waitFor();
        await linkEditor.getByRole('combobox', {name: /^Previous address console-fixture/}).click();
        await linkEditor.getByRole('option', {name: 'Off', exact: true}).click();
        await linkEditor.getByRole('status').filter({hasText: 'Link preview setting saved.'}).waitFor();
        await history.getByRole('button', {name: 'Disable console-fixture', exact: true}).click();
        await history.getByRole('group', {name: 'Disable previous link?'}).getByRole('button', {name: 'Disable link', exact: true}).click();
        await linkEditor.getByRole('status').filter({hasText: 'Previous link disabled.'}).waitFor();
        await history.waitFor({state: 'hidden'});
        await context.grantPermissions(['clipboard-read', 'clipboard-write'], {origin: root});
        await linkEditor.getByRole('button', {name: 'Copy new link', exact: true}).click();
        await linkEditor.getByRole('status').filter({hasText: 'Copied.'}).waitFor();
        assert.equal(await page.evaluate(() => navigator.clipboard.readText()), root + '/p/console-renamed');
        await linkEditor.getByRole('button', {name: 'Close', exact: true}).click();
        assert.equal(await editLink.evaluate(button => button === document.activeElement), true);
        await editLink.click();
        await linkEditor.getByText('Link previews in chats', {exact: true}).click();
        await linkEditor.getByRole('combobox', {name: /^Current address/}).click();
        await linkEditor.getByRole('option', {name: 'On', exact: true}).click();
        await linkEditor.getByRole('button', {name: 'Save', exact: true}).click();
        await linkEditor.waitFor({state: 'hidden'});
        await details.getByText('Link preview setting saved.', {exact: true}).waitFor();
        assert.equal(await editLink.evaluate(button => button === document.activeElement), true);
        await details.getByRole('tab', {name: 'Access'}).click();
        assert.equal(await details.getByLabel('Password', {exact: true}).inputValue(), 'a synthetic app password');
        assert.equal(await details.getByRole('link', {name: root + '/p/console-renamed'}).getAttribute('href'), root + '/p/console-renamed');
        await details.getByLabel('Password hint (public)').fill('Synthetic hint');
        await details.getByRole('button', {name: 'Save'}).click();
        await details.getByRole('alert').filter({hasText: 'Choose an explicit expiry'}).waitFor();
        await details.getByRole('combobox', {name: /^Expiry /}).click();
        await details.getByRole('option', {name: 'No expiry', exact: true}).click();
        await details.getByRole('button', {name: 'Save'}).click();
        await page.waitForFunction(() => document.querySelector('[form=app-access-form]')?.getAttribute('aria-disabled') !== 'true');
        await details.getByRole('button', {name: 'Pause access', exact: true}).click();
        await details.getByRole('button', {name: 'Resume access', exact: true}).waitFor();
        await details.getByRole('button', {name: 'Resume access', exact: true}).click();
        await details.getByRole('button', {name: 'Pause access', exact: true}).waitFor();
        await details.getByLabel('Password', {exact: true}).fill('a rotated app password');
        await details.getByRole('button', {name: 'Save'}).click();
        await page.waitForFunction(() => document.querySelector('[form=app-access-form]')?.getAttribute('aria-disabled') !== 'true');
        await details.getByRole('tabpanel', {name: 'Access'}).getByText('Opens when running', {exact: true}).waitFor();
        await details.getByRole('button', {name: 'Close', exact: true}).last().click();
        await card.getByText('Ready to start', {exact: true}).waitFor();
        await card.getByRole('button', {name: 'Copy link: Console fixture'}).click();
        await page.getByText('Link copied.', {exact: true}).waitFor();
        assert.equal(await page.evaluate(() => navigator.clipboard.readText()), root + '/p/console-renamed');
        assert.equal(await card.locator('.access-badge').getByText('Password-protected', {exact: true}).count(), 1);
        await card.getByText('No expiry', {exact: true}).waitFor();
        await card.getByRole('button', {name: 'Review: Console fixture'}).click();
        const digest = await details.locator('code').textContent();
        await details.getByRole('button', {name: 'Approve and start'}).click();
        await details.getByText('Last applied release', {exact: true}).waitFor();
        assert.equal(starts.length, 1);
        assert.equal(starts[0].digest, digest);
        await details.getByRole('button', {name: 'Close', exact: true}).last().click();
        const launch = card.getByRole('link', {name: 'Open application: Console fixture'});
        const opening = await context.newPage();
        opening.setDefaultTimeout(10000);
        await opening.goto(await launch.getAttribute('href'));
        await opening.getByRole('heading', {name: 'Ready', exact: true}).waitFor();
        await opening.reload();
        await opening.getByRole('heading', {name: 'Ready', exact: true}).waitFor();
        await opening.close();
        await card.locator('.material-title').click();
        await page.route(url => url.pathname.endsWith('/statistics') && url.search === '?days=30', route => route.fulfill({
            status: 503, contentType: 'application/json', body: JSON.stringify({detail: 'Temporary statistics error'}),
        }), {times: 1});
        await overview.getByRole('button', {name: 'View opening history'}).click();
        const statisticsTab = details.getByRole('tab', {name: 'Statistics'});
        assert.equal(await statisticsTab.getAttribute('aria-selected'), 'true');
        assert.equal(await statisticsTab.evaluate(tab => tab === document.activeElement), true);
        assert.deepEqual(await details.boundingBox(), dimensions);
        const statistics = details.locator('#app-pane-statistics');
        await statistics.getByRole('alert').filter({hasText: 'Could not load statistics.'}).waitFor();
        assert.doesNotMatch(await statistics.innerText(), /Temporary statistics error/);
        await statistics.getByRole('button', {name: 'Retry'}).click();
        await statistics.getByRole('img', {name: 'Daily openings, UTC'}).waitFor();
        assert.equal(await statistics.getByRole('button', {name: '30 days', exact: true}).getAttribute('aria-pressed'), 'true');
        const totals = statistics.locator('.statistics-totals');
        assert.match(await totals.innerText(), /Guests\s+0\s+You\s+1/);
        await statistics.getByRole('button', {name: '7 days', exact: true}).click();
        await statistics.locator('[data-statistics-days="7"][aria-pressed="true"]').waitFor();
        await statistics.getByRole('group', {name: 'Audience'}).getByRole('button', {name: 'You', exact: true}).click();
        await statistics.getByRole('img', {name: 'Your daily openings, UTC'}).waitFor();
        await statistics.getByLabel('Count my openings').uncheck();
        await statistics.getByText('Collection is paused for this application.', {exact: false}).waitFor();
        assert.equal(await statistics.getByLabel('Count my openings').evaluate(input => input === document.activeElement), true);
        await statistics.getByRole('button', {name: 'Clear all statistics', exact: true}).click();
        const confirmation = page.getByRole('dialog', {name: 'Clear all statistics'});
        await confirmation.getByRole('button', {name: 'Clear all statistics', exact: true}).click();
        await statistics.getByText('Total since collection started: 0', {exact: false}).waitFor();
        assert.equal(await statistics.getByLabel('Count my openings').isChecked(), false);
        assert.equal(await statistics.getByRole('button', {name: 'Clear all statistics', exact: true}).evaluate(button => button === document.activeElement), true);
        assert(statisticRequests.some(([method, query]) => method === 'GET' && query === '?days=7'));
        assert(statisticRequests.some(([method]) => method === 'PATCH'));
        assert(statisticRequests.some(([method]) => method === 'DELETE'));
        await statisticsTab.press('Home');
        assert.equal(await details.getByRole('tab', {name: 'Overview'}).getAttribute('aria-selected'), 'true');
        assert.match(await overview.locator('.material-opening-counts').innerText(), /Guests\s+0\s+You\s+0/);
        await details.getByRole('button', {name: 'Close', exact: true}).last().click();
        await card.getByRole('button', {name: 'Opening statistics · 0', exact: true}).waitFor();
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1;});
""", chromium, playwright, control], capture_output=True, text=True, timeout=75)
            assert result.returncode == 0, result.stderr
            assert RetriedRunner.attempts == 2
            link = app.state.app_drafts.links.lookup("console-renamed")
            assert (link["access"], link["paused"], link["expires_at"], link["password_hint"]) == (
                "password", False, None, "Synthetic hint",
            )
            assert app.state.app_drafts.links.lookup("console-fixture")["retired"]
        finally:
            server.should_exit = True
            worker.join(timeout=5)


def test_chromium_cli_intake_and_release_approval():
    chromium = os.getenv("PUBLISH_APP_BROWSER_CHROMIUM")
    playwright = os.getenv("PUBLISH_APP_BROWSER_PLAYWRIGHT")
    if not chromium or not playwright:
        pytest.skip("Set disposable Chromium executable and Playwright module paths")
    node = shutil.which("node")
    assert node
    from pathlib import Path

    script = Path(__file__).with_name("private_app_console_cli.cjs")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=75)
    assert result.returncode == 0, result.stderr
