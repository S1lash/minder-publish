"""Exercise isolated application admission and HTTP forwarding."""

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path

import httpx
import pytest
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Router

from minder_publish.errors import PublishError
from minder_publish.server.app_browser import (
    COOKIE, EXCHANGE_PATH, FORM_COOKIE, LANDING_PATH, AppBrowserGateway, BrowserTickets, ViewerGrant, valid_app_domain,
)
from minder_publish.server.auth import AuthStore
from minder_publish.server.config import Config
from minder_publish.server.static import PackagedStaticFiles


CONTROL = "https://publish.operator.test"
APP_DOMAIN = "appsite.test"
APP = "1" * 32
OTHER = "2" * 32
APP_ORIGIN = f"https://a-{APP}.{APP_DOMAIN}"
OTHER_ORIGIN = f"https://a-{OTHER}.{APP_DOMAIN}"
OPEN = f"{CONTROL}/__mp/apps/{APP}/open"


def test_browser_tickets_are_single_use_app_bound_and_timed():
    now = [0]
    tickets = BrowserTickets(clock=lambda: now[0])
    grant = ViewerGrant("private", 1, "owner-id")
    raw = tickets.issue(APP, grant)
    assert tickets.exchange(OTHER, raw) == (None, None)
    reader, owner = tickets.exchange(APP, raw)
    assert owner == grant
    assert tickets.exchange(APP, raw) == (None, None)
    assert tickets.grant(APP, reader) == grant
    assert tickets.grant(OTHER, reader) is None
    assert not tickets.take_bootstrap(OTHER, reader)
    assert tickets.take_bootstrap(APP, reader)
    assert not tickets.take_bootstrap(APP, reader)
    late, _ = tickets.exchange(APP, tickets.issue(APP, grant))
    now[0] = 60
    assert not tickets.take_bootstrap(APP, late)
    now[0] = 1800
    assert tickets.grant(APP, reader) is None


async def test_only_live_owner_cookie_reaches_exact_app_and_runner(tmp_path):
    config = Config(data_dir=tmp_path, base_url=CONTROL, secret="synthetic-test-secret" * 4)
    auth = AuthStore(config)
    auth.initialize()
    auth.bootstrap("owner", "a synthetic test passphrase")
    raw, _ = auth.login("owner", "a synthetic test passphrase", "127.0.0.1")
    calls = []

    async def fallback(scope, receive, send):
        await PlainTextResponse("control", status_code=404)(scope, receive, send)

    def respond(*args):
        calls.append(args)
        return 201, {
            "Content-Type": "application/json",
            "Set-Cookie": "untrusted=1; Domain=.appsite.test",
            "Location": "//untrusted.invalid/",
            "Access-Control-Allow-Origin": "*",
            "Service-Worker-Allowed": "/",
        }, b'{"count":1}'

    gateway = AppBrowserGateway(
        fallback, domain=APP_DOMAIN, control_origin=CONTROL, auth=auth,
        route=lambda app_id: app_id if app_id == APP else None, respond=respond,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)) as browser:
        assert (await browser.get(APP_ORIGIN + "/count")).status_code == 401
        assert (await browser.get(OPEN)).status_code == 401
        browser.cookies.set(config.owner_cookie, raw, domain="publish.operator.test")
        gate = await browser.get(OPEN)
        assert gate.status_code == 200
        assert f"form-action {APP_ORIGIN}" in gate.headers["content-security-policy"]
        ticket = re.search(r'name="ticket" value="([^"]+)"', gate.text)[1]

        assert (await browser.post(OTHER_ORIGIN + EXCHANGE_PATH,
                                   data={"ticket": ticket}, headers={"Origin": CONTROL})).status_code == 403
        assert (await browser.post(APP_ORIGIN + EXCHANGE_PATH,
                                   data={"ticket": ticket}, headers={"Origin": OTHER_ORIGIN})).status_code == 403
        opened = await browser.post(APP_ORIGIN + EXCHANGE_PATH,
                                    data={"ticket": ticket}, headers={"Origin": CONTROL})
        assert opened.status_code == 303
        assert opened.headers["location"] == LANDING_PATH
        assert opened.headers["set-cookie"].startswith(COOKIE + "=")
        for attribute in ("HttpOnly", "Secure", "Path=/", "SameSite=lax"):
            assert attribute in opened.headers["set-cookie"]
        assert "Domain=" not in opened.headers["set-cookie"]
        assert (await browser.post(APP_ORIGIN + EXCHANGE_PATH,
                                   data={"ticket": ticket}, headers={"Origin": CONTROL})).status_code == 403
        assert (await browser.get(OTHER_ORIGIN + "/count")).status_code == 401
        assert (await browser.post(APP_ORIGIN + "/count", headers={"Origin": OTHER_ORIGIN})).status_code == 403
        assert (await browser.get(APP_ORIGIN + "/worker.js", headers={"Service-Worker": "script"})).status_code == 403
        assert (await browser.get(APP_ORIGIN + "/__mp/anything")).status_code == 404
        assert calls == []

        updated = await browser.post(
            APP_ORIGIN + "/count?v=1",
            headers={"Origin": APP_ORIGIN, "Authorization": "Bearer not-forwarded"},
            json={"value": 1},
        )
        assert (updated.status_code, updated.json()) == (201, {"count": 1})
        assert calls == [(APP, "POST", "/count?v=1", "application/json", b'{"value":1}')]
        assert updated.headers["cache-control"] == "no-store"
        assert not {"set-cookie", "location", "access-control-allow-origin", "service-worker-allowed"} & set(updated.headers)
        auth.logout(raw)
        assert (await browser.get(APP_ORIGIN + "/count")).status_code == 401
        assert len(calls) == 1


class AccessFixture:
    def __init__(self, mode="link"):
        self.record = {
            "id": APP, "name": "synthetic-demo", "access": mode, "access_version": 1,
            "address_version": 1, "expires_at": None, "paused": False, "retired": False,
            "password_hint": '<em>Sample & clue</em>',
        }
        self.password_attempts = 0
        self.password_limit = 2
        self.previous_name = None
        self.openings = 0

    def lookup(self, name):
        if name == self.previous_name:
            return self.record | {"name": name, "address_version": 2}
        return self.record.copy() if name == self.record["name"] else None

    def lookup_app(self, app_id):
        return self.record.copy() if app_id == self.record["id"] else None

    def admit_opening(self, peer):
        self.openings += 1

    def recheck(self, app_id, access_version, *, access, name=None, address_version=None):
        record = self.lookup_app(app_id) if name is None else self.lookup(name)
        return bool(record and (access_version, access) == (record["access_version"], record["access"])
                    and record["id"] == app_id
                    and (name is None or (name, address_version) == (record["name"], record["address_version"]))
                    and not record["paused"] and not record["retired"]
                    and (record["expires_at"] is None or record["expires_at"] > time.time()))

    def verify_password(self, name, password, peer):
        self.password_attempts += 1
        if self.password_attempts > self.password_limit:
            raise PublishError("rate_limited", 429, retry_after=30)
        return self.lookup(name) if password == "synthetic app password" else None


def named_gateway(tmp_path, mode="link", *, wildcard=True, control=CONTROL, respond=None,
                  record_opening=None, serve_assets=False):
    config = Config(data_dir=tmp_path, base_url=control, secret="synthetic-test-secret" * 4)
    auth = AuthStore(config)
    auth.initialize()
    access = AccessFixture(mode)
    static = None
    if serve_assets:
        web = Path(__file__).parents[1] / "src/minder_publish/server/web"
        static = Router(routes=[Mount("/static", app=PackagedStaticFiles(directory=web))])

    async def fallback(scope, receive, send):
        if static and scope["path"].startswith("/static/"):
            return await static(scope, receive, send)
        await PlainTextResponse("ordinary material")(scope, receive, send)

    def default_response(*args):
        return 200, {"Content-Type": "text/plain"}, b"app payload"

    gateway = AppBrowserGateway(
        fallback, domain=config.control_host if wildcard else APP_DOMAIN, control_origin=control, auth=auth,
        route=lambda app_id: app_id if app_id == APP else None, respond=respond or default_response,
        access=access, record_opening=record_opening,
    )
    return gateway, access


def test_wildcard_is_bound_to_the_exact_control_suffix():
    assert valid_app_domain("publish.operator.test", "publish.operator.test")
    assert valid_app_domain("publish.operator.test", "publish.operator.test", "wildcard")
    assert not valid_app_domain("operator.test", "publish.operator.test", "wildcard")
    assert not valid_app_domain("anything.operator.test", "publish.operator.test", "wildcard")
    assert not valid_app_domain("publish.operator.test", "publish.operator.test", "independent")
    assert valid_app_domain(APP_DOMAIN, "publish.operator.test", "independent")


async def test_wildcard_short_link_allows_one_use_handoff_and_rechecks_every_request(tmp_path):
    control = CONTROL + ":8443"
    gateway, access = named_gateway(tmp_path, control=control)
    app_origin = f"https://a-{APP}.publish.operator.test:8443"
    other_origin = f"https://a-{OTHER}.publish.operator.test:8443"
    short = control + "/p/synthetic-demo"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)) as browser:
        assert (await browser.get(control + "/p/material")).text == "ordinary material"
        assert (await browser.get(app_origin + "/")).status_code == 401
        assert (await browser.get(other_origin + "/p/synthetic-demo")).status_code == 401
        assert (await browser.get(short, headers={"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Mode": "navigate"})).status_code == 403
        gate = await browser.get(short)
        assert f'action="{app_origin}{EXCHANGE_PATH}"' in gate.text
        assert gate.text.count('class="project-attribution"') == 1
        token = re.search(r'name="ticket" value="([^"]+)"', gate.text)[1]
        assert (await browser.post(other_origin + EXCHANGE_PATH, data={"ticket": token}, headers={"Origin": control})).status_code == 403
        opened = await browser.post(app_origin + EXCHANGE_PATH, data={"ticket": token}, headers={"Origin": control})
        assert opened.status_code == 303
        assert (await browser.post(app_origin + EXCHANGE_PATH, data={"ticket": token}, headers={"Origin": control})).status_code == 403
        navigation = {
            "Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Referer": control + "/",
        }
        assert (await browser.get(app_origin + "/", headers=navigation)).status_code == 403
        bootstrap = await browser.get(app_origin + LANDING_PATH, headers=navigation)
        assert bootstrap.status_code == 200 and "location.replace('/')" in bootstrap.text
        assert bootstrap.text.count('class="project-attribution"') == 1
        assert "script-src 'sha256-" in bootstrap.headers["content-security-policy"]
        assert (await browser.get(app_origin + LANDING_PATH, headers=navigation)).status_code == 403
        landing = await browser.get(app_origin + "/", headers={**navigation, "Sec-Fetch-Site": "same-origin"})
        assert landing.text == "app payload"
        assert (await browser.get(app_origin + "/asset.js", headers={
            "Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "script", "Sec-Fetch-Mode": "no-cors",
        })).status_code == 403
        assert (await browser.get(app_origin + "/asset.js", headers={"Sec-Fetch-Site": "same-origin"})).status_code == 200
        assert (await browser.post(app_origin + "/api/change", headers={"Origin": other_origin})).status_code == 403
        assert (await browser.get(app_origin + "/data")).headers["cross-origin-resource-policy"] == "same-origin"
        access.record["paused"] = True
        assert (await browser.head(app_origin + "/asset.js")).status_code == 401
        access.record.update(paused=False, expires_at=int(time.time()) - 1)
        assert (await browser.get(app_origin + "/data")).status_code == 401
        access.record.update(expires_at=None, access_version=2)
        assert (await browser.get(app_origin + "/")).status_code == 401
        assert access.openings == 1


async def test_password_short_link_binds_csrf_grant_and_hint_to_current_policy(tmp_path):
    gateway, access = named_gateway(tmp_path, "password", wildcard=False)
    short = CONTROL + "/p/synthetic-demo"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)) as browser:
        gate = await browser.get(short)
        assert (gate.status_code, gate.text.count("&lt;em&gt;Sample &amp; clue&lt;/em&gt;")) == (200, 1)
        assert "<em>Sample" not in gate.text
        assert FORM_COOKIE + "=" in gate.headers["set-cookie"] and "Domain=" not in gate.headers["set-cookie"]
        csrf = re.search(r'name="csrf" value="([^"]+)"', gate.text)[1]
        form = {"csrf": csrf, "password": "synthetic app password"}
        assert (await browser.post(short, data=form, headers={"Origin": APP_ORIGIN})).status_code == 403
        assert (await browser.post(short, data={**form, "csrf": "wrong"}, headers={"Origin": CONTROL})).status_code == 403
        assert access.password_attempts == 0
        denied = await browser.post(short, data={**form, "password": "wrong"}, headers={"Origin": CONTROL})
        assert denied.status_code == 401 and "Incorrect material password. Try again." in denied.text
        assert "wrong" not in denied.text
        permitted = await browser.post(short, data=form, headers={"Origin": CONTROL})
        assert permitted.status_code == 200
        token = re.search(r'name="ticket" value="([^"]+)"', permitted.text)[1]
        budget = await browser.post(short, data=form, headers={"Origin": CONTROL})
        assert (budget.status_code, budget.headers["retry-after"]) == (429, "30")
        access.record["access_version"] = 2
        assert (await browser.post(APP_ORIGIN + EXCHANGE_PATH, data={"ticket": token}, headers={"Origin": CONTROL})).status_code == 403


async def test_private_short_link_checks_owner_before_runtime_and_closes_owner_assets(tmp_path):
    gateway, access = named_gateway(tmp_path, "private")
    gateway.auth.bootstrap("owner", "a synthetic test passphrase")
    raw, _ = gateway.auth.login("owner", "a synthetic test passphrase", "127.0.0.1")
    calls = []

    def route(app_id):
        calls.append(app_id)
        return app_id == APP

    gateway.route = route
    app_origin = f"https://a-{APP}.publish.operator.test"
    short = CONTROL + "/p/synthetic-demo"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)) as browser:
        sign_in = await browser.get(short)
        assert sign_in.status_code == 404 and "This link is unavailable." in sign_in.text
        assert "Sign in</a>" in sign_in.text
        assert sign_in.text.count('class="project-attribution"') == 1
        assert calls == []
        browser.cookies.set(gateway.auth.config.owner_cookie, raw, domain="publish.operator.test")
        gate = await browser.get(short)
        token = re.search(r'name="ticket" value="([^"]+)"', gate.text)[1]
        accepted = await browser.post(app_origin + EXCHANGE_PATH, data={"ticket": token}, headers={"Origin": CONTROL})
        assert accepted.status_code == 303
        assert (await browser.get(app_origin + "/asset.js")).status_code == 200
        access.record["paused"] = True
        assert (await browser.get(app_origin + "/asset.js")).status_code == 401
        unavailable = await browser.get(OPEN, headers={"Accept": "text/html"})
        assert unavailable.status_code == 503
        assert "Sign in</a>" not in unavailable.text
        assert "Back to the homepage</a>" in unavailable.text
        access.record["paused"] = False
        gateway.auth.logout(raw)
        assert (await browser.get(app_origin + "/asset.js")).status_code == 401


async def test_document_failures_use_the_material_shell_and_prefetch_does_not_open(tmp_path):
    gateway, _ = named_gateway(tmp_path)
    calls = []

    def stopped(app_id):
        calls.append(app_id)
        return None

    gateway.route = stopped
    root = CONTROL + "/p/synthetic-demo"
    document = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    request = {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)) as browser:
        prefetched = await browser.get(root, headers={**document, "Sec-Purpose": "prefetch;prerender"})
        assert prefetched.status_code == 204 and "set-cookie" not in prefetched.headers
        assert not gateway.tickets.handoffs and calls == []

        denied = await browser.get(root, headers={**document, "Cookie": "mp_theme=dark"})
        assert denied.status_code == 404
        assert denied.headers["content-type"].startswith("text/html")
        assert denied.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in denied.headers["content-security-policy"]
        assert '<html lang="en" data-theme="dark">' in denied.text
        assert '<main class="system-card">' in denied.text and 'This link is unavailable.' in denied.text
        assert denied.text.count('class="project-attribution"') == 1
        assert calls == [APP] and "app_unavailable" not in denied.text

        head = await browser.head(root, headers={**document, "Cookie": "mp_theme=dark"})
        assert head.status_code == 404 and not head.content
        assert head.headers["content-length"] == denied.headers["content-length"]
        assert not gateway.tickets.handoffs

        api_denial = await browser.get(root, headers=request)
        assert api_denial.status_code == 403 and api_denial.json()["code"] == "app_navigation_required"


async def test_password_short_addresses_use_owner_opening_preference(tmp_path):
    gateway, access = named_gateway(tmp_path, "password")
    access.previous_name = "previous-demo"
    enabled = True
    gateway.owner_auto_open = lambda: enabled
    auth = gateway.auth
    auth.bootstrap("owner", "a synthetic test passphrase")
    raw, _ = auth.login("owner", "a synthetic test passphrase", "127.0.0.1")
    document = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    names = (access.record["name"], access.previous_name)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway)) as browser:
        for name in names:
            guest = await browser.get(f"{CONTROL}/p/{name}", headers=document)
            assert '<h1>Password-protected</h1>' in guest.text

        browser.cookies.set(auth.config.owner_cookie, raw, domain="publish.operator.test")
        for name in names:
            url = f"{CONTROL}/p/{name}"
            owner = await browser.get(url, headers=document)
            assert 'id="app-handoff"' in owner.text
            token = re.search(r'name="ticket" value="([^"]+)"', owner.text)[1]
            _, grant = gateway.tickets.exchange(APP, token)
            assert grant.owner_session and grant.address_name == name
            assert grant.address_version == access.lookup(name)["address_version"]

        enabled = False
        protected = await browser.get(f"{CONTROL}/p/{names[0]}", headers=document)
        assert '<h1>Password-protected</h1>' in protected.text
        assert 'id="app-handoff"' in (await browser.get(OPEN, headers=document)).text

        enabled = True
        for policy in ({"paused": True}, {"expires_at": int(time.time()) - 1}):
            access.record.update(paused=False, expires_at=None)
            access.record.update(policy)
            blocked = await browser.get(f"{CONTROL}/p/{names[0]}", headers=document)
            assert blocked.status_code == 404 and 'id="app-handoff"' not in blocked.text
            assert "Sign in</a>" not in blocked.text
        access.record.update(paused=False, expires_at=None)
        gateway.route = lambda app_id: None
        gateway.has_route = gateway.route
        pending = await browser.get(f"{CONTROL}/p/{names[1]}", headers=document)
        assert pending.status_code == 404 and 'id="app-handoff"' not in pending.text
        assert '<h1>This link is unavailable.</h1>' in pending.text
        assert "Sign in</a>" not in pending.text
        auth.logout(raw)
        guest = await browser.get(f"{CONTROL}/p/{names[1]}", headers=document)
        assert guest.status_code == 404 and "Sign in</a>" in guest.text
        assert access.password_attempts == 0


@pytest.mark.parametrize(("engine", "wildcard", "mode"), [
    ("chromium", True, "password"),
    ("webkit", True, "password"),
    ("chromium", False, "password"),
    ("webkit", False, "password"),
    ("chromium", True, "private"),
    ("webkit", True, "private"),
    ("chromium", True, "link"),
])
def test_browser_short_links_navigate_through_app_redirects(tmp_path, engine, wildcard, mode):
    executable = os.getenv("PUBLISH_APP_BROWSER_" + engine.upper())
    playwright = os.getenv("PUBLISH_APP_BROWSER_PLAYWRIGHT")
    if not executable or not playwright:
        pytest.skip(f"Set disposable {engine} executable and Playwright module paths")
    node, openssl = shutil.which("node"), shutil.which("openssl")
    assert node and openssl
    import uvicorn

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-days", "1",
                    "-subj", "/CN=publish.operator.test", "-out", cert, "-keyout", key],
                   check=True, capture_output=True, timeout=10)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        control = CONTROL + f":{port}"
        openings = []
        landing_requests = []

        def respond(app_id, method, target, content_type, body):
            if target == "/":
                return 302, {"Location": "/start"}, b""
            if target == "/start":
                return 303, {"Location": "/welcome?source=app"}, b""
            if target == "/welcome?source=app":
                return 200, {"Content-Type": "text/html"}, b"<h1>Application</h1>"
            return 200, {"Content-Type": "text/plain"}, b"app payload"

        gateway, access = named_gateway(
            tmp_path, mode, control=control, wildcard=wildcard, respond=respond,
            record_opening=lambda app_id, grant: openings.append((app_id, grant)), serve_assets=True,
        )
        access.previous_name = "previous-demo"
        access.password_limit = 3
        owner_cookie = None
        if mode in {"private", "password"}:
            gateway.auth.bootstrap("owner", "a synthetic test passphrase")
            raw, _ = gateway.auth.login("owner", "a synthetic test passphrase", "127.0.0.1")
            owner_cookie = {"name": gateway.auth.config.owner_cookie, "value": raw}

        async def observe_landing(scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/welcome":
                headers = dict(scope["headers"])
                cookies = SimpleCookie(headers.get(b"cookie", b"").decode("latin1"))
                landing_requests.append((set(cookies), headers.get(b"sec-fetch-site")))
            await gateway(scope, receive, send)

        config = uvicorn.Config(observe_landing, host="127.0.0.1", port=port, log_level="error", access_log=False,
                                ssl_certfile=cert, ssl_keyfile=key, lifespan="off")
        server = uvicorn.Server(config)
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and time.monotonic() < deadline and worker.is_alive():
                time.sleep(.02)
            assert server.started
            scenario = {
                "engine": engine, "executable": executable, "playwright": playwright,
                "port": port, "control": control, "app": gateway._app_origin(APP), "mode": mode,
                "ownerCookie": owner_cookie,
            }
            script = Path(__file__).with_name("private_app_guest_browser.cjs")
            result = subprocess.run([node, str(script)], input=json.dumps(scenario),
                                    capture_output=True, text=True, timeout=55)
            assert result.returncode == 0, result.stderr
            assert access.password_attempts == (3 if mode == "password" else 0)
            addresses = [("previous-demo", 2), ("synthetic-demo", 1)]
            owner_sessions = {"private": [True, True], "password": [False, False, True, True], "link": [False, False]}[mode]
            assert [app_id for app_id, _ in openings] == [APP] * len(owner_sessions)
            assert [(grant.address_name, grant.address_version) for _, grant in openings] == addresses * (len(owner_sessions) // 2)
            assert [bool(grant.owner_session) for _, grant in openings] == owner_sessions
            assert len(landing_requests) == len(owner_sessions) + 1
            for cookies, fetch_site in landing_requests[:-1]:
                assert COOKIE in cookies and gateway.auth.config.owner_cookie not in cookies
                assert fetch_site in (None, b"same-origin")
        finally:
            server.should_exit = True
            worker.join(timeout=5)
