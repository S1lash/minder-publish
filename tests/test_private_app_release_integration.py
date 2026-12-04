"""Check owner operations and browser dispatch through the real private server."""

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, replace
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient

from minder_publish.errors import PublishError
from minder_publish.server import app_release
from minder_publish.server.app import create_app
from minder_publish.server.app_browser import EXCHANGE_PATH
from minder_publish.server.app_drafts import AppDrafts
from minder_publish.server.backup import backup, restore
from minder_publish.server.config import Config
from minder_publish.server.core import Core


CONTROL = "https://publish.operator.test"
API = "/api/v1/apps"
APP_DOMAIN = urlsplit(CONTROL).hostname


class RecordedRunner:
    """Replace the network peer while exercising actual auth, SQLite, and ASGI."""

    landing_status = 200
    delete_busy = False

    def __init__(self, *args, **kwargs):
        self.images = {}
        self.running = {}

    def capacity(self):
        return {
            "slots": {"used": len(self.running), "limit": 2},
            "cpu_millis": {"used": 0, "limit": 1000},
            "memory_mib": {"used": 0, "limit": 2048},
            "storage_mib": {"used": 24, "limit": 1536},
        }

    def runtime_state(self):
        return self.capacity(), frozenset(self.running.values())

    def upload(self, digest, path, *, size):
        payload = path.read_bytes()
        assert len(payload) == size and "sha256:" + hashlib.sha256(payload).hexdigest() == digest
        self.images[digest] = payload

    def stop(self, fence):
        self.running.pop(fence.app_id, None)
        return asdict(fence) | {"stopped": True}

    def delete(self, fence, unreferenced_digests):
        if self.delete_busy:
            raise PublishError("app_upload_busy", 429)
        self.running.pop(fence.app_id, None)
        for digest in unreferenced_digests:
            self.images.pop(digest, None)
        return asdict(fence) | {"deleted": True}

    def start(self, ticket, resources):
        assert ticket.digest in self.images
        slots = self.capacity()["slots"]
        if slots["used"] >= slots["limit"]:
            raise PublishError("app_runtime_capacity", 507, field="slots", actual=slots["used"] + 1, limit=slots["limit"])
        self.running[ticket.app_id] = ticket
        return asdict(ticket) | {"ready": True}

    def health(self, ticket):
        assert self.running[ticket.app_id] == ticket
        return asdict(ticket) | {"ready": True}

    def request(self, ticket, method, target, content_type, body):
        assert self.running[ticket.app_id] == ticket
        if target == "/":
            return 302, {"location": "/home?opening=1"}, b""
        if target == "/home?opening=1":
            return self.landing_status, {"content-type": "text/html; charset=utf-8"}, b"<h1>Ready</h1>"
        return 200, {"content-type": "text/plain"}, self.images[ticket.digest]


@pytest.mark.parametrize("runner_mode", ("simulated", "staging"))
async def test_configured_private_profile_dispatches_two_distinct_apps(tmp_path, monkeypatch, runner_mode):
    staging = runner_mode == "staging"
    uploads = tmp_path / "spool"
    uploads.mkdir(mode=0o700)
    cfg_file = tmp_path / "runner.json"
    if staging:
        location = os.getenv("PUBLISH_SYNTHETIC_RUNNER_FIXTURES")
        if not location:
            pytest.skip("Supply the isolated synthetic runner and fixtures")
        fixtures = Path(location)
        settings = json.loads((fixtures / "runner.json").read_text())
        assert urlsplit(settings["url"]).hostname == "127.0.0.1", "Use the dedicated staging tunnel"
    else:
        monkeypatch.setattr(app_release, "AppRunnerClient", RecordedRunner)
        settings = {
            "url": "https://127.0.0.1:8443", "ca_file": "test-ca", "cert_file": "test-cert",
            "key_file": "test-key", "peer_sha256": "0" * 64,
        }
    cfg_file.write_text(json.dumps(settings | {
        "app_domain": APP_DOMAIN, "app_origin_mode": "wildcard", "staging_dir": str(uploads),
    }))
    app = create_app(Config(
        data_dir=tmp_path / "data", base_url=CONTROL, app_hosting_mode="enabled",
        app_runner_config=cfg_file, testing=True, secret="synthetic-private-run" * 4,
    ))
    async with app.router.lifespan_context(app):
        app.state.auth.bootstrap("owner", "an ephemeral test phrase")
        async with AsyncClient(transport=ASGITransport(app=app)) as browser:
            signed_in = await browser.post(
                CONTROL + "/api/v1/auth/login", json={"username": "owner", "password": "an ephemeral test phrase"},
                headers={"Origin": CONTROL},
            )
            assert signed_in.status_code == 200
            raw = browser.cookies.get(app.state.config.owner_cookie)
            headers = {"Origin": CONTROL, "X-CSRF-Token": app.state.auth.csrf(raw)}

            async def draft(key, name, storage=0):
                planned = await browser.post(
                    CONTROL + API + "/drafts",
                    json={"request_id": key * 32, "name": name, "storage_mib": storage}, headers=headers,
                )
                assert planned.status_code == 201
                return planned.json()["data"]["id"]

            async def stage(app_id, key, payload, base=None):
                request_headers = headers | {"Content-Type": "application/octet-stream", "X-Publish-Request-Id": key * 32}
                if isinstance(payload, Path):
                    with payload.open("rb") as archive:
                        digest = "sha256:" + hashlib.file_digest(archive, "sha256").hexdigest()
                    request_headers["Content-Length"] = str(payload.stat().st_size)

                    async def image_bytes():
                        with payload.open("rb") as archive:
                            while block := archive.read(512 * 1024):
                                yield block

                    content = image_bytes()
                else:
                    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
                    content = payload
                if base:
                    request_headers["X-Publish-Expected-Version"] = base
                staged = await browser.put(
                    CONTROL + API + f"/{app_id}/images/{digest}", content=content, headers=request_headers,
                )
                assert staged.status_code == 201, staged.text
                return staged.json()["data"]

            async def request_start(app_id, release, expected_version):
                return await browser.post(
                    CONTROL + API + f"/{app_id}/start", headers=headers,
                    json={"revision_id": release["id"], "digest": release["digest"], "expected_version": expected_version},
                )

            async def start(app_id, release):
                started = await request_start(app_id, release, release["app"]["version"])
                assert started.status_code == 200, started.text
                return started.json()["data"]

            async def accept_opening(client, item, handoff):
                assert handoff.status_code == 200
                ticket = re.search(r'name="ticket" value="([^"]+)"', handoff.text)[1]
                origin = f"https://a-{item['id']}.{APP_DOMAIN}"
                accepted = await client.post(origin + EXCHANGE_PATH, headers={"Origin": CONTROL}, data={"ticket": ticket})
                assert accepted.status_code == 303
                return origin

            async def open_app(item):
                return await accept_opening(browser, item, await browser.get(item["open_url"]))

            async def openings(identifier):
                catalog = await browser.get(CONTROL + API)
                assert catalog.status_code == 200, catalog.text
                return next(item["openings"] for item in catalog.json()["data"]["items"] if item["id"] == identifier)

            def statistics_url(identifier):
                return CONTROL + API + f"/{identifier}/statistics"

            first = await draft("a", "Text stats")
            second = await draft("b", "Counter", 24)
            catalog = (await browser.get(CONTROL + API)).json()["data"]
            assert {item["id"] for item in catalog["drafts"]} == {first, second}
            assert not catalog["items"]
            assert (await browser.get(statistics_url(first))).status_code == 404
            link_config = await browser.patch(
                CONTROL + API + f"/{second}/link", headers=headers,
                json={
                    "name": "counter-probe", "access": "password", "password": "synthetic test phrase",
                    "expires_at": int(time.time()) + 3600,
                },
            )
            assert link_config.status_code == 200, link_config.text
            document = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "X-Request-ID": "test-gate"}

            async def denied_share(client, url):
                response = await client.get(url, headers=document)
                assert response.status_code == 404
                assert "<h1>This link is unavailable.</h1>" in response.text
                assert 'rel="canonical"' not in response.text
                assert 'property="og:' not in response.text and 'name="twitter:' not in response.text
                assert "set-cookie" not in response.headers
                path = urlsplit(url).path
                assert f'href="{CONTROL}/login?return_to={quote(path, safe="")}"' in response.text
                return response

            app_a = await start(first, await stage(first, "c", fixtures / "text-stats.tar" if staging else b"text service"))
            async with AsyncClient(transport=ASGITransport(app=app)) as guest:
                root = CONTROL + "/p/"
                await denied_share(guest, root + "counter-probe")
                missing_url = root + "unknown-demo"
                missing = await denied_share(guest, missing_url)
                only_me = await denied_share(guest, app_a["short_url"])
                private_name = urlsplit(app_a["short_url"]).path.removeprefix("/p/")
                assert only_me.text.replace(private_name, "unknown-demo") == missing.text
                assert dict(only_me.headers) | {"content-length": missing.headers["content-length"]} == dict(missing.headers)
            app_b = await start(second, await stage(second, "d", fixtures / "counter.tar" if staging else b"counter service"))
            assert app_b["short_url"] == CONTROL + "/p/counter-probe"
            origin_a, origin_b = await open_app(app_a), await open_app(app_b)
            third = await draft("8", "Capacity check")
            build = await stage(third, "9", fixtures / "text-stats.tar" if staging else b"text service")
            refused = await request_start(third, build, build["app"]["version"])
            assert refused.status_code == 507, refused.text
            problem = refused.json()
            assert (problem["code"], problem["field"], problem["actual"], problem["limit"]) == (
                "app_runtime_capacity", "slots", 3, 2,
            )
            catalog = (await browser.get(CONTROL + API)).json()["data"]["items"]
            pending = next(item for item in catalog if item["id"] == third)
            assert pending["state"] == "stopped" and pending["current"] is None
            assert pending["pending"]["id"] == build["id"]
            assert pending["last_failure"]["code"] == "app_runtime_capacity"
            assert (await browser.get(origin_a + "/healthz")).status_code == 200

            async def retry_after_slot_freed():
                stale = await request_start(third, build, build["app"]["version"])
                assert stale.status_code == 409 and stale.json()["code"] == "app_deployment_stale"
                retried = await request_start(third, build, pending["version"])
                assert retried.status_code == 200, retried.text
                app_c = retried.json()["data"]
                assert app_c["short_url"] == pending["short_url"] and app_c["current"]["id"] == build["id"]
                assert app_c["last_failure"] is None
                origin_c = await open_app(app_c)
                assert (await browser.get(origin_c + "/healthz")).status_code == 200
                stopped = await browser.post(CONTROL + API + f"/{third}/stop", headers=headers)
                assert stopped.status_code == 200 and stopped.json()["data"]["state"] == "stopped"

            async def delete_app(app_id, *, busy=False):
                response = await browser.get(CONTROL + API)
                catalog = response.json()["data"]
                item = next(item for item in catalog["items"] if item["id"] == app_id)
                target = CONTROL + API + f"/{app_id}"
                delete_headers = headers | {"X-Publish-Expected-Version": item["version"]}
                unauthorized = await browser.delete(target)
                assert unauthorized.status_code == 403 and unauthorized.json()["code"] == "csrf_rejected"
                if busy:
                    monkeypatch.setattr(RecordedRunner, "delete_busy", True)
                    drafts = app.state.app_drafts
                    totals = drafts.statistics.totals

                    def remove_during_catalog_read(identifiers, *, connection=None):
                        assert app_id in identifiers
                        assert drafts.removals.begin(app_id, item["version"], lambda _: None)
                        return totals(identifiers, connection=connection)

                    with monkeypatch.context() as overlap:
                        overlap.setattr(drafts.statistics, "totals", remove_during_catalog_read)
                        observed = (await browser.get(CONTROL + API)).json()["data"]
                    prior = next(listed for listed in observed["items"] if listed["id"] == app_id)
                    assert prior["short_url"] == item["short_url"] and prior["openings"] == item["openings"]
                    assert not observed["deletions"]
                removed = await browser.delete(target, headers=delete_headers)
                assert removed.status_code == (202 if busy else 200), removed.text
                assert removed.json()["data"] == {"id": app_id, "status": "deleting" if busy else "deleted"}
                catalog = (await browser.get(CONTROL + API)).json()["data"]
                assert all(listed["id"] != app_id for listed in catalog["items"])
                assert any(deletion["id"] == app_id for deletion in catalog["deletions"]) is busy
                assert (await browser.get(item["short_url"])).status_code == 404
                if busy:
                    monkeypatch.setattr(RecordedRunner, "delete_busy", False)
                repeated = await browser.delete(target, headers=delete_headers)
                assert repeated.status_code == 200 and repeated.json()["data"]["status"] == "deleted"
                catalog = (await browser.get(CONTROL + API)).json()["data"]
                assert all(deletion["id"] != app_id for deletion in catalog["deletions"])

            zero = await openings(first)
            assert zero["owner"] == zero["guests"] == 0
            assert zero["started_at"].endswith("Z")
            async with AsyncClient(transport=ASGITransport(app=app)) as guest:
                assert (await guest.get(CONTROL + API)).status_code == 401
                assert (await guest.get(statistics_url(first))).status_code == 401
                assert (await guest.get(origin_b + "/count")).status_code == 401
                page = await guest.get(app_b["short_url"])
                csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
                handoff = await guest.post(app_b["short_url"], headers={"Origin": CONTROL}, data={
                    "csrf": csrf, "password": "synthetic test phrase",
                })
                assert await accept_opening(guest, app_b, handoff) == origin_b
                assert (await guest.get(origin_b + "/count")).status_code == 200
                assert (await guest.get(origin_a + "/healthz")).status_code == 401
                if not staging:
                    followed = await guest.get(origin_b + "/", headers=document, follow_redirects=True)
                    assert followed.status_code == 200
            if staging:
                reported = await browser.post(origin_a + "/stats", headers={"Origin": origin_a},
                                              content=b"one two\nthree\n")
                assert reported.status_code == 200, reported.text
                assert reported.json() == {"version": "v1", "characters": 14, "words": 3, "lines": 2}
                counted = await browser.post(origin_b + "/count", headers={"Origin": origin_b}, content=b"")
                assert counted.status_code == 200, counted.text
                assert counted.json() == {"version": "v1", "count": 1}
                revised = await stage(second, "e", fixtures / "counter-v2.tar", base=app_b["version"])
                updated = await start(second, revised)
                assert updated["open_url"] == app_b["open_url"]
                assert updated["short_url"] == app_b["short_url"]
                assert (await browser.get(origin_b + "/count")).json() == {"version": "v2", "count": 1}
                assert (await browser.post(CONTROL + API + f"/{second}/stop", headers=headers)).status_code == 200
                assert (await browser.get(origin_b + "/count")).status_code == 503
                assert (await browser.get(origin_a + "/healthz")).json() == {"status": "ok", "version": "v1"}
                await retry_after_slot_freed()
                await delete_app(third)
                assert (await browser.get(origin_a + "/healthz")).json() == {"status": "ok", "version": "v1"}
                await delete_app(second)
                assert (await browser.get(CONTROL + API)).json()["data"]["usage"]["capacity"]["storage_mib"]["used"] == 0
                await delete_app(first)
                return
            assert (await browser.head(origin_a + "/", headers=document)).status_code == 302
            assert (await browser.get(origin_a + "/", headers=document | {"Sec-Purpose": "prefetch"})).status_code == 302
            assert (await browser.get(origin_a + "/", headers=document | {"Range": "bytes=0-9"})).status_code == 302
            assert (await browser.get(origin_a + "/", headers={"Sec-Fetch-Mode": "cors"})).status_code == 302
            assert await openings(first) == zero
            assert (await browser.get(origin_a + "/", headers=document)).status_code == 302
            assert await openings(first) == zero
            landing = origin_a + "/home?opening=1"
            responses = await asyncio.gather(*(browser.get(landing, headers=document) for _ in range(3)))
            assert all(response.status_code == 200 for response in responses)
            assert await openings(first) == zero | {"owner": 1}
            assert (await browser.get(origin_a + "/", headers=document, follow_redirects=True)).status_code == 200
            assert await openings(first) == zero | {"owner": 1}
            guest_total = await openings(second)
            assert guest_total["owner"] == 0 and guest_total["guests"] == 1

            for enabled in (False, True):
                saved = await browser.patch(CONTROL + "/api/v1/settings", headers=headers,
                                            json={"defaults": {"owner_auto_open": enabled}})
                assert saved.status_code == 200
                handoff = await browser.get(app_b["short_url"])
                assert ('<h1>Password-protected</h1>' in handoff.text) is not enabled
            assert await accept_opening(browser, app_b, handoff) == origin_b
            assert (await browser.get(origin_b + "/", headers=document, follow_redirects=True)).status_code == 200
            assert await openings(second) == guest_total | {"owner": 1}

            token = app.state.auth.create_token("Test CLI", "materials:manage")["token"]
            bearer = {"Authorization": f"Bearer {token}"}
            owner_stats, guest_stats = statistics_url(first), statistics_url(second)
            for method in ("GET", "PATCH", "DELETE"):
                result = await browser.request(method, owner_stats, headers=bearer)
                assert result.status_code == 403 and result.json()["code"] == "owner_required"
            for days in (7, 30, 90):
                result = await browser.get(guest_stats, params={"days": days})
                assert result.status_code == 200
                data = result.json()["data"]
                assert data["timezone"] == "UTC" and len(data["daily"]) == len(data["owner"]["daily"]) == days
                assert data["total"] == data["owner"]["total"] == 1
                assert data["period_total"] == data["owner"]["period_total"] == 1
                assert data["last_opened"].endswith("Z") and data["owner"]["last_opened"].endswith("Z")
            assert (await browser.get(guest_stats, params={"days": 8})).json()["code"] == "invalid_statistics_period"
            for invalid, code in (({"owner_counts": 0}, "invalid_boolean"), ({"counts": False}, "invalid_fields")):
                assert (await browser.patch(guest_stats, json=invalid, headers=headers)).json()["code"] == code
            assert (await browser.patch(guest_stats, json={"guest_counts": False})).json()["code"] == "csrf_rejected"
            assert (await browser.delete(owner_stats)).json()["code"] == "csrf_rejected"
            result = await browser.patch(guest_stats, json={"guest_counts": False}, headers=headers)
            paused = result.json()["data"]
            assert result.status_code == 200 and paused["total"] == 1
            assert paused["enabled"] is False and paused["owner"]["enabled"] is True

            await open_app(app_a)
            monkeypatch.setattr(RecordedRunner, "landing_status", 503)
            assert (await browser.get(origin_a + "/", headers=document, follow_redirects=True)).status_code == 503
            monkeypatch.setattr(RecordedRunner, "landing_status", 200)
            assert (await browser.get(landing, headers=document)).status_code == 200
            assert await openings(first) == zero | {"owner": 1}
            assert (await browser.get(origin_a + "/report")).text == "text service"
            assert (await browser.get(origin_b + "/count")).text == "counter service"
            archive_read = False
            rejected_archive = b"a stale test archive"
            rejected_digest = 'sha256:' + hashlib.sha256(rejected_archive).hexdigest()

            async def unread_archive():
                nonlocal archive_read
                archive_read = True
                yield rejected_archive

            denied = await browser.put(CONTROL + API + f"/{first}/images/{rejected_digest}",
                content=unread_archive(), headers=headers | {"Content-Type": "application/octet-stream",
                    "X-Publish-Request-Id": "f" * 32, "X-Publish-Expected-Version": "0" * 32})
            assert denied.status_code == 409 and denied.json()["code"] == "app_deployment_stale"
            assert not archive_read
            candidate = await stage(first, "e", b"updated report", base=app_a["version"])
            assert (await browser.get(origin_a + "/report")).text == "text service"
            newer = await start(first, candidate)
            assert newer["open_url"] == app_a["open_url"]
            assert newer["short_url"] == app_a["short_url"]
            assert await openings(first) == zero | {"owner": 1}
            assert (await browser.get(origin_a + "/report")).text == "updated report"
            assert (await browser.post(CONTROL + API + f"/{second}/stop", headers=headers)).status_code == 200
            assert (await browser.get(origin_b + "/count")).status_code == 503
            assert (await browser.get(origin_a + "/report")).text == "updated report"
            assert (await browser.get(guest_stats)).json()["data"] == paused
            await retry_after_slot_freed()
            await delete_app(third, busy=True)
            assert (await browser.get(origin_a + "/report")).text == "updated report"

            recent_interval = app.state.core.config.operations["owner_recent_auth_seconds"]
            with app.state.auth.connection(write=True) as connection:
                connection.execute("UPDATE auth_sessions SET authenticated_at=?", (time.time() - recent_interval - 1,))
            result = await browser.delete(owner_stats, headers=headers)
            assert result.status_code == 403 and result.json()["code"] == "reauthentication_required"
            assert (await browser.post(CONTROL + "/api/v1/auth/reauth", headers=headers,
                                       json={"password": "an ephemeral test phrase"})).status_code == 200
            assert (await browser.delete(owner_stats, headers=headers)).json()["data"] == {"cleared": True}
            reset_state = (await browser.get(owner_stats)).json()["data"]
            for audience in (reset_state, reset_state["owner"]):
                assert audience["total"] == audience["period_total"] == 0 and audience["last_opened"] is None
                assert audience["enabled"] and audience["started_at"] >= zero["started_at"]
            reset_openings = await openings(first)

    maintenance = replace(app.state.config, app_hosting_mode="disabled", app_runner_config=None)
    archive = tmp_path / "app-openings.tar"
    backup(maintenance, archive)
    restored = replace(maintenance, data_dir=tmp_path / "restored")
    restore(restored, archive)
    recovered = Core(restored).initialize()
    try:
        drafts = AppDrafts(recovered.repository, core=recovered)
        drafts.initialize()
        assert drafts.statistics.totals([first, second]) == {
            first: reset_openings, second: guest_total | {"owner": 1},
        }
        assert drafts.statistics.read(first) == reset_state
        assert drafts.statistics.read(second) == paused
    finally:
        recovered.close()
