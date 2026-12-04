"""Exercise CLI admission, exact owner consent and recovery on real control state."""

import hashlib
import json
import secrets
import time

from httpx import ASGITransport, AsyncClient

from minder_publish.server import app_release
from minder_publish.server.app import create_app
from minder_publish.server.app_runner_client import RunnerUnavailable
from minder_publish.server.config import Config
from test_private_app_release_integration import API, APP_DOMAIN, CONTROL, RecordedRunner


class RecoverableRunner(RecordedRunner):
    def start(self, ticket, resources):
        if self.images[ticket.digest] == b"unready":
            raise RunnerUnavailable("Synthetic readiness failure.")
        return super().start(ticket, resources)


async def test_scoped_cli_intake_first_approval_stable_update_and_owner_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(app_release, "AppRunnerClient", RecoverableRunner)
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    config = tmp_path / "runner.json"
    config.write_text(json.dumps({
        "app_domain": APP_DOMAIN, "app_origin_mode": "wildcard", "staging_dir": str(staging),
        "url": "https://127.0.0.1:8443", "ca_file": "ca", "cert_file": "cert",
        "key_file": "key", "peer_sha256": "0" * 64,
    }))
    app = create_app(Config(data_dir=tmp_path / "data", base_url=CONTROL, app_hosting_mode="enabled",
                            app_runner_config=config, testing=True, secret="synthetic-cli-owner-and-device" * 2))
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url=CONTROL,
    ) as owner, AsyncClient(transport=ASGITransport(app=app), base_url=CONTROL) as cli:
        app.state.auth.bootstrap("owner", "synthetic owner test phrase")
        signed_in = await owner.post("/api/v1/auth/login", headers={"Origin": CONTROL},
                                     json={"username": "owner", "password": "synthetic owner test phrase"})
        browser = {"Origin": CONTROL, "X-CSRF-Token": signed_in.json()["data"]["csrf_token"]}
        device = app.state.auth.create_token("test CLI", "materials:manage")
        other = app.state.auth.create_token("other device", "materials:manage")
        cli.headers["Authorization"] = "Bearer " + device["token"]
        assert (await cli.get("/static/applications.js")).status_code == 404
        assert (await owner.get("/static/applications.js")).status_code == 200
        cli_api = API + "/cli"
        intake = API + "/intake/" + device["id"]
        intent = {"request_id": secrets.token_hex(16), "name": "Decision log", "storage_mib": 24}
        assert (await cli.post(cli_api + "/drafts", json=intent)).status_code == 403
        assert (await cli.put(intake, json={})).status_code == 403
        assert (await owner.put(intake, json={}, headers=browser)).status_code == 200
        drafted = await cli.post(cli_api + "/drafts", json=intent)
        assert drafted.status_code == 201, drafted.text
        app_id = drafted.json()["data"]["id"]
        assert (await cli.post(cli_api + "/drafts", json=intent)).json()["data"]["id"] == app_id
        assert (await owner.post(API + "/drafts", json=intent, headers=browser)).status_code == 409

        async def upload(payload, base=None, operation=None):
            digest = "sha256:" + hashlib.sha256(payload).hexdigest()
            headers = {"Content-Type": "application/octet-stream",
                       "X-Publish-Request-Id": operation or secrets.token_hex(16)}
            if base:
                headers["X-Publish-Expected-Version"] = base
            response = await cli.put(f"{cli_api}/{app_id}/images/{digest}", content=payload, headers=headers)
            assert response.status_code in (200, 201), response.text
            return response.json()["data"]

        def selection(staged):
            return {"revision_id": staged["id"], "digest": staged["digest"],
                    "expected_version": staged["app"]["version"]}

        key = secrets.token_hex(16)
        staged = await upload(b"baseline", operation=key)
        assert (await upload(b"baseline", operation=key))["id"] == staged["id"]
        initial = staged["app"]
        assert initial["state"] == "stopped" and initial["short_url"]
        assert (await cli.post(f"{cli_api}/{app_id}/start", json=selection(staged))).status_code == 403
        assert (await cli.get(f"{cli_api}/{app_id}", headers={"Authorization": "Bearer " + other["token"]})).status_code == 404
        assert (await owner.delete(intake, headers=browser)).status_code == 200

        approved = await owner.post(f"{API}/{app_id}/start", headers=browser,
                                    json=selection(staged) | {"allow_updates_until": int(time.time()) + 600})
        assert approved.status_code == 200, approved.text
        active = approved.json()["data"]
        assert active["delegate"] == device["id"]
        changed = await upload(b"healthy update", active["version"])
        launched = await cli.post(f"{cli_api}/{app_id}/start", json=selection(changed))
        assert launched.status_code == 200, launched.text
        active = launched.json()["data"]
        assert active["short_url"] == initial["short_url"]
        assert active["current"]["id"] == changed["id"]

        failed = await upload(b"unready", active["version"])
        assert (await cli.post(f"{cli_api}/{app_id}/start", json=selection(failed))).status_code == 503
        stopped = (await cli.get(f"{cli_api}/{app_id}")).json()["data"]
        assert stopped["state"] == "stopped" and stopped["last_failure"]["code"] == "app_runner_unavailable"
        assert stopped["current"]["id"] == changed["id"]
        assert (await cli.post(f"{cli_api}/{app_id}/start", json=selection(failed))).status_code == 403
        restored = await owner.post(f"{API}/{app_id}/start", headers=browser, json={
            "revision_id": changed["id"], "digest": changed["digest"], "expected_version": stopped["version"],
        })
        assert restored.status_code == 200, restored.text
        assert restored.json()["data"]["short_url"] == initial["short_url"]
        assert restored.json()["data"]["last_failure"] is None
        assert (await owner.post(f"{API}/{app_id}/delegation/revoke", headers=browser)).status_code == 200
        assert (await cli.get(f"{cli_api}/{app_id}")).status_code == 404
        assert (await cli.post(f"{cli_api}/{app_id}/start", json=selection(changed))).status_code == 403
