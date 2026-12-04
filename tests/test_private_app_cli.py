"""Exercise the private image commands over their real subprocess HTTP boundary."""

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

APP_ID = "a" * 32
INITIAL_REVISION = "b" * 32
UPDATE_REVISION = "c" * 32
INITIAL_VERSION = "d" * 32
PENDING_VERSION = "e" * 32
APPLIED_VERSION = "f" * 32
REQUEST_ID = "1" * 32
PROFILE_TOKEN = "private-test-only-device-bearer"
IMAGE = b"image-archive-test-data"
DIGEST = "sha256:" + hashlib.sha256(IMAGE).hexdigest()
API = "/api/v1/apps/cli"


@pytest.fixture
def cli_instance(tmp_path):
    observed = []
    state = {
        "current": {"id": INITIAL_REVISION, "digest": "sha256:" + "0" * 64},
        "version": INITIAL_VERSION,
        "state": "running",
        "pending": None,
        "mode": "update",
    }

    def app():
        return {key: state[key] for key in ("state", "version", "current", "pending")} | {
            "id": APP_ID,
            "short_url": base_url + "/p/named-app",
            "upload_limit": state.get("limit", 1000),
        }

    class Server(BaseHTTPRequestHandler):
        def execute(self):
            length = self.headers.get("Content-Length")
            body = self.rfile.read(int(length)) if length else b""
            observed.append((self.command, self.path, dict(self.headers.items()), body))
            if self.headers.get("Authorization") != "Bearer " + PROFILE_TOKEN:
                return self.reply(403, {"code": "unauthorized"})
            if state["mode"] == "disabled":
                return self.reply(303, {})
            if self.path == f"{API}/capabilities":
                return self.reply(200, {"data": {"upload_limit": state.get("limit", 1000)}})
            if self.path == f"{API}/drafts":
                return self.reply(201, {"data": {"id": APP_ID}})
            if self.path in {f"{API}/{APP_ID}", f"{API}/named-app?by=name", f"{API}/{APP_ID}?by=name"} and self.command == "GET":
                if state["mode"] == "oversized":
                    return self.reply(502, {"detail": "x" * (300 * 1024)})
                payload = app()
                if state["mode"] == "mismatch":
                    payload["id"] = "0" * 32
                return self.reply(200, {"data": payload})
            if self.path == f"{API}/{APP_ID}/images/{DIGEST}":
                if self.headers.get("X-Publish-Expected-Version") != state["version"] and state["mode"] == "stale":
                    return self.reply(409, {"code": "app_deployment_stale"})
                if state["mode"] == "submit":
                    state.update(current=None, state="stopped")
                receipt = {"id": UPDATE_REVISION, "digest": DIGEST}
                if state["current"] != receipt:
                    state.update(pending=receipt, version=PENDING_VERSION)
                return self.reply(201, {"data": receipt | {"app": app()}})
            if self.path == f"{API}/{APP_ID}/start":
                state.update(current=state["pending"], pending=None, version=APPLIED_VERSION)
                if state.get("drop_start_response"):
                    self.close_connection = True
                    return
                return self.reply(200, {"data": app()})
            return self.reply(404, {})

        do_GET = do_POST = do_PUT = execute

        def reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        base_url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            image_path = tmp_path / "image.tar"
            image_path.write_bytes(IMAGE)
            config_dir = tmp_path / "config"
            config_dir.mkdir(mode=0o700)
            token_file = config_dir / "device.token"
            token_file.write_text(PROFILE_TOKEN)
            token_file.chmod(0o600)
            config = config_dir / "config.json"
            config.write_text(json.dumps({
                "default_instance": "test",
                "instances": {"test": {"base_url": base_url, "token_file": "device.token"}},
            }))
            config.chmod(0o600)
            env = {
                name: value for name, value in os.environ.items()
                if not name.startswith("MINDER_PUBLISH_")
            }
            env.update(
                MINDER_PUBLISH_CONFIG_DIR=str(config_dir),
                PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                NO_PROXY="127.0.0.1",
            )

            def cli(*args):
                process = subprocess.run(
                    [sys.executable, "-m", "minder_publish.client.cli", *map(str, args)],
                    capture_output=True, text=True, timeout=20, env=env,
                )
                assert PROFILE_TOKEN not in process.stdout + process.stderr
                return process

            yield cli, image_path, base_url, state, observed
        finally:
            server.shutdown()
            thread.join()


def test_disabled_instance_reports_application_unavailability_without_upload(cli_instance):
    cli, image, _, state, observed = cli_instance
    state["mode"] = "disabled"
    result = cli("app", "submit", image, "--name", "Test app", "--json")
    assert result.returncode != 0
    assert json.loads(result.stdout)["error"]["code"] == "app_hosting_unavailable"
    assert [request[:2] for request in observed] == [("GET", f"{API}/capabilities")]


def test_submit_sends_exact_archive_and_stages_without_starting(cli_instance):
    cli, image, base_url, state, observed = cli_instance
    state["mode"] = "submit"
    process = cli("app", "submit", image, "--name", "Test app", "--memory-mib", "128", "--request-id", REQUEST_ID)
    assert process.returncode == 0, process.stderr
    assert process.stdout.strip() == base_url + "/apps"
    assert [request[:2] for request in observed] == [
        ("GET", f"{API}/capabilities"),
        ("POST", f"{API}/drafts"),
        ("PUT", f"{API}/{APP_ID}/images/{DIGEST}"),
    ]
    assert json.loads(observed[1][3]) == {"name": "Test app", "memory_mib": 128, "request_id": REQUEST_ID}
    headers, body = observed[2][2:]
    assert headers["Content-Length"] == str(len(IMAGE))
    assert "Transfer-Encoding" not in headers
    assert headers["X-Publish-Request-Id"] == REQUEST_ID
    assert "X-Publish-Expected-Version" not in headers
    assert body == IMAGE


def test_update_reconciles_lost_start_reply_and_explicit_replay(cli_instance):
    cli, image, base_url, state, observed = cli_instance
    state["drop_start_response"] = True
    link = base_url + "/p/named-app"
    args = ("app", "update", link, image, "--yes", "--request-id", REQUEST_ID)
    first = cli("--json", *args)
    assert first.returncode == 0, first.stderr
    result = json.loads(first.stdout)["data"]
    assert result["short_url"] == link
    assert result["current"]["digest"] == DIGEST
    assert result["request_id"] == REQUEST_ID
    assert observed[0][:2] == ("GET", f"{API}/named-app?by=name")
    assert observed[1][2]["X-Publish-Expected-Version"] == INITIAL_VERSION
    assert json.loads(observed[2][3]) == {
        "revision_id": UPDATE_REVISION, "digest": DIGEST, "expected_version": PENDING_VERSION,
    }
    assert observed[3][:2] == ("GET", f"{API}/{APP_ID}")
    replay = cli(*args, "--expected-version", INITIAL_VERSION, "--json")
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout)["data"] == result
    assert observed[-1][2]["X-Publish-Expected-Version"] == INITIAL_VERSION
    assert len([entry for entry in observed if entry[1].endswith("/start")]) == 1


def test_update_requires_explicit_confirmation_and_same_instance_reference(cli_instance):
    cli, image, base_url, _, observed = cli_instance
    denied = cli("app", "update", APP_ID, image, "--json")
    assert denied.returncode
    assert json.loads(denied.stdout)["error"]["code"] == "app_update_confirmation_required"
    for url in ("https://other.test/p/named-app", base_url + "/p/named-app?"):
        invalid = cli("app", "status", url, "--json")
        assert invalid.returncode
        assert json.loads(invalid.stdout)["error"]["code"] == "invalid_app_id"
    assert observed == []
    valid = cli("app", "status", base_url + "/p/named%2Dapp", "--json")
    assert valid.returncode == 0
    assert json.loads(valid.stdout)["data"]["id"] == APP_ID


def test_upload_and_error_response_are_bounded(cli_instance):
    cli, image, _, state, observed = cli_instance
    state["limit"] = len(IMAGE) - 1
    rejected = cli("app", "submit", image, "--name", "Test app", "--json")
    assert rejected.returncode == 6
    assert json.loads(rejected.stdout)["error"]["code"] == "body_too_large"
    assert len(observed) == 1
    state["mode"] = "oversized"
    rejected = cli("app", "status", APP_ID, "--json")
    assert rejected.returncode
    assert json.loads(rejected.stdout)["error"]["code"] == "invalid_response"


def test_hex_short_name_keeps_name_lookup_but_bare_id_checks_identity(cli_instance):
    cli, _, base_url, state, observed = cli_instance
    state["mode"] = "mismatch"
    by_name = cli("app", "status", base_url + "/p/" + APP_ID, "--json")
    assert by_name.returncode == 0
    assert json.loads(by_name.stdout)["data"]["id"] == "0" * 32
    assert observed[0][:2] == ("GET", f"{API}/{APP_ID}?by=name")
    by_id = cli("app", "status", APP_ID, "--json")
    assert by_id.returncode
    assert json.loads(by_id.stdout)["error"]["code"] == "invalid_response"
    assert observed[1][:2] == ("GET", f"{API}/{APP_ID}")


def test_stale_update_uses_the_original_version_and_does_not_start(cli_instance):
    cli, image, base_url, state, observed = cli_instance
    state.update(mode="stale", version=PENDING_VERSION)
    rejected = cli(
        "app", "update", base_url + "/p/named-app", image, "--yes", "--json",
        "--request-id", REQUEST_ID, "--expected-version", INITIAL_VERSION,
    )
    assert rejected.returncode == 5
    error = json.loads(rejected.stdout)["error"]
    assert error["code"] == "app_deployment_stale"
    assert "Run app status" in error["action"]
    assert "current version and a new request ID" in error["action"]
    assert INITIAL_VERSION not in error["action"]
    assert len(observed) == 2
    assert observed[1][2]["X-Publish-Expected-Version"] == INITIAL_VERSION
