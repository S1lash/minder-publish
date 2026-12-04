import gzip
import hashlib
import http.client
import io
import json
import shutil
import ssl
import subprocess
import tarfile
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from private_runner import (
    RELAY_HEADERS, Intake, PrivateHTTPServer, PrivateRunner, Profile, Rejected, RunnerState, Ticket, tls_context,
)
from runner import AppNotReady, RunnerError
from volume_pool import MIB, VolumeCapacityError, VolumePool
from tls_fixture import CONTROL_HOST, LoopbackHTTPSConnection, local_ca

APP_ID = "1" * 32
CONTROLLER = "2" * 32
REPLACEMENT = "3" * 32
REVISION = "4" * 32
IMAGE = "sha256:" + "a" * 64
PROFILE = {"memory_mib": 128, "cpu_millis": 250, "storage_mib": 24}


def archive(entries):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w") as file:
        for name, body in entries.items():
            member = tarfile.TarInfo(name)
            member.size = len(body)
            file.addfile(member, io.BytesIO(body))
    return result.getvalue()


ARTIFACT = archive({
    "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
    "index.json": b'{"schemaVersion":2}',
    "manifest.json": b'[{"Layers":["blob"]}]',
    "blob": gzip.compress(archive({"data": b"synthetic layer"})),
})
DIGEST = "sha256:" + hashlib.sha256(ARTIFACT).hexdigest()


def fence(generation, *, controller=CONTROLLER):
    return {"app_id": APP_ID, "controller": controller, "generation": generation, "token": f"{generation:032x}"}


def ticket(generation, *, controller=CONTROLLER):
    return {**fence(generation, controller=controller), "revision_id": REVISION, "digest": DIGEST}


class SyntheticApp(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/truncated":
            return self.reply(200, b"partial", length=99)
        if self.path == "/missing?which=item":
            return self.reply(404, b"missing")
        self.reply(200, b"ok")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.reply(201, body)

    def reply(self, status, body, *, length=None):
        self.send_response(status)
        self.send_header("Content-Length", str(length if length is not None else len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Set-Cookie", "inside-sandbox=1")
        self.end_headers()
        self.wfile.write(body)


class SandboxFixture:
    def __init__(self, target, volumes):
        self.target = target
        self.volumes = volumes
        self.imports = 0
        self.calls = []
        self.removed_images = set()

    def import_image(self, path, *, before_load):
        if Path(path).read_bytes() != ARTIFACT:
            raise AssertionError("Unexpected artifact received by the sandbox")
        before_load({IMAGE}, {IMAGE} if self.verify_image(IMAGE) else set())
        self.imports += 1
        self.removed_images.discard(IMAGE)
        return IMAGE

    def verify_image(self, image):
        return self.imports > 0 and image == IMAGE and image not in self.removed_images

    def start(self, app_id, image, profile):
        self.calls.append(("start", app_id, image, profile.storage_mib))
        return self.target

    def stop(self, app_id, storage_mib):
        self.calls.append(("stop", app_id, storage_mib))

    def recover(self, workloads):
        self.calls.append(("recover", [row["app_id"] for row in workloads]))

    def purge(self, app_id):
        self.calls.append(("purge", app_id))

    def remove_image(self, image):
        self.removed_images.add(image)


class PrivateRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("openssl") is None:
            raise unittest.SkipTest("OpenSSL is needed to make disposable TLS credentials")
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        root = Path(temporary.name)
        cls.ca, _ = local_ca(root)
        cls.context = tls_context(root / "server.pem", root / "server-key.pem", cls.ca)
        extensions = root / "client.ext"
        extensions.write_text("basicConstraints=critical,CA:FALSE\nextendedKeyUsage=clientAuth\n")
        cls.clients = {}
        for name in ("allowed", "different"):
            certificate, key, request = (root / f"{name}.{suffix}" for suffix in ("pem", "key", "csr"))
            for command in (
                ["req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}",
                 "-out", request, "-keyout", key],
                ["x509", "-req", "-in", request, "-CA", cls.ca, "-CAkey", root / "ca-key.pem", "-CAcreateserial",
                 "-days", "1", "-extfile", extensions, "-out", certificate],
            ):
                subprocess.run(["openssl", *command], check=True, capture_output=True, timeout=15)
            ctx = ssl.create_default_context(cafile=str(cls.ca))
            ctx.load_cert_chain(certificate, key)
            cls.clients[name] = ctx
            if name == "allowed":
                cls.pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate.read_text())).hexdigest()
        cls.clients["missing"] = ssl.create_default_context(cafile=str(cls.ca))

    def listener(self, server):
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        app_port = self.listener(ThreadingHTTPServer(("127.0.0.1", 0), SyntheticApp))
        pool_root = self.root.resolve()
        with patch.object(VolumePool, "_verify_pool"), patch.object(VolumePool, "_require_private_directory"):
            volumes = VolumePool(pool_root, budget_mib=48, reserve_mib=24)
        self.sandbox = SandboxFixture(f"http://127.0.0.1:{app_port}", volumes)
        self.intake = Intake(self.root, self.root, len(ARTIFACT) * 2, 0, lambda: None)
        self.runner = self.open_runner()
        self.server = PrivateHTTPServer(("127.0.0.1", 0), self.runner, self.context, self.pin)
        self.port = self.listener(self.server)

    def open_runner(self, *, slots=1):
        return PrivateRunner(RunnerState(self.root / "runner.db"), self.sandbox, self.intake,
                             slots=slots, memory_mib=128, cpu_millis=250, max_apps=2, max_images=3)

    def call(self, method, path, body=None, *, headers=None, client="allowed"):
        headers = dict(headers or {})
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        with closing(LoopbackHTTPSConnection(CONTROL_HOST, self.port, self.clients[client])) as connection:
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                contents = response.read()
                if response.getheader("Content-Type") == "application/json":
                    contents = json.loads(contents)
                return response.status, contents, dict(response.headers)

    def upload(self, *, digest=DIGEST, data=ARTIFACT):
        return self.call("PUT", f"/v1/images/{digest}", data, headers={"Content-Type": "application/octet-stream"})

    def relay(self, method, path, identity, body=None):
        headers = {name: str(identity[key]) for key, name in RELAY_HEADERS.items()}
        return self.call(method, f"/v1/apps/{APP_ID}/http{path}", body, headers=headers)

    def test_only_the_pinned_ca_signed_client_reaches_http(self):
        self.assertEqual(self.call("GET", "/v1/ready")[:2], (200, {"ready": True}))
        for client in ("missing", "different"):
            with self.subTest(client=client), self.assertRaises((OSError, http.client.HTTPException)):
                self.call("GET", "/v1/ready", client=client)
        self.assertEqual(self.sandbox.imports, 0)

    def test_capacity_counts_transitions_and_retains_detached_volume(self):
        self.assertEqual(self.upload()[0], 200)
        original_start, original_stop = self.sandbox.start, self.sandbox.stop
        image = self.sandbox.volumes.images / f"{APP_ID}.ext4"
        busy = {
            "slots": {"used": 1, "limit": 1}, "memory_mib": {"used": 128, "limit": 128},
            "cpu_millis": {"used": 250, "limit": 250}, "storage_mib": {"used": 24, "limit": 48},
        }
        idle = {name: metric | {"used": 0} for name, metric in busy.items()}
        retained = idle | {"storage_mib": busy["storage_mib"]}

        def assert_runtime(capacity, running):
            self.assertEqual(self.call("GET", "/v1/capacity")[:2], (200, capacity))
            self.assertEqual(self.call("GET", "/v1/runtime-state")[:2], (200, {
                "capacity": capacity, "running": running,
            }))

        def start(app_id, digest, profile):
            # The committed intent is visible before a backing image exists.
            assert_runtime(busy, [])
            image.touch()
            return original_start(app_id, digest, profile)

        def stop(app_id, storage_mib):
            # Capacity remains held until stop has completed successfully.
            assert_runtime(busy, [])
            return original_stop(app_id, storage_mib)

        with (patch.object(self.sandbox.volumes, "_verify_pool"),
              patch.object(self.sandbox.volumes, "_verify_image", return_value=24 * MIB),
              patch.object(self.sandbox, "start", side_effect=start),
              patch.object(self.sandbox, "stop", side_effect=stop)):
            assert_runtime(idle, [])
            self.assertEqual(self.call("POST", "/v1/start", {**ticket(1), **PROFILE})[0], 200)
            assert_runtime(busy, [ticket(1)])
            self.assertEqual(self.call("POST", "/v1/stop", fence(2))[0], 200)
            assert_runtime(retained, [])
            self.assertEqual(self.open_runner().capacity(), retained)
            for path in ("/v1/capacity", "/v1/runtime-state"):
                for client in ("missing", "different"):
                    with self.subTest(path=path, client=client), self.assertRaises((OSError, http.client.HTTPException)):
                        self.call("GET", path, client=client)

    def test_image_digest_and_immutable_id_are_separate_and_retry_is_safe(self):
        self.assertEqual(self.upload(data=ARTIFACT + b"altered")[0], 422)
        self.assertEqual(self.sandbox.imports, 0)
        expected = {"digest": DIGEST, "size": len(ARTIFACT), "image": IMAGE}
        self.assertEqual(self.upload()[:2], (200, expected))
        self.assertEqual(self.upload()[:2], (200, expected))
        self.assertEqual(self.sandbox.imports, 1)
        self.assertFalse(list(self.root.glob("incoming-*.tar")))

    def test_archive_and_expanded_layer_limits_apply_before_import(self):
        self.assertEqual(self.call("PUT", f"/v1/images/{DIGEST}", headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(ARTIFACT) * 3),
        })[:2], (413, {"error": "request_size_limit"}))
        with patch("private_runner.LAYER_BYTES", 100):
            self.assertEqual(self.upload()[:2], (507, {"error": "engine_capacity"}))
        self.assertEqual(self.sandbox.imports, 0)
        self.assertFalse(list(self.root.glob("incoming-*.tar")))

    def test_fenced_start_relay_stop_and_replacement(self):
        self.assertEqual(self.upload()[0], 200)
        self.assertEqual(self.call("POST", "/v1/stop", fence(1))[:2], (200, {**fence(1), "stopped": True}))
        self.assertEqual(self.call("POST", "/v1/start", {**ticket(1), **PROFILE})[0], 409)
        first = ticket(2)
        for _ in range(2):
            self.assertEqual(self.call("POST", "/v1/start", {**first, **PROFILE})[:2], (200, {**first, "ready": True}))
        self.assertEqual(self.sandbox.calls.count(("start", APP_ID, IMAGE, 24)), 1)
        self.assertEqual(self.call("POST", "/v1/health", first)[:2], (200, {**first, "ready": True}))
        self.assertEqual(self.call("POST", "/v1/start", {**first, **PROFILE, "app_id": "5" * 32})[:2],
                         (507, {"error": "runtime_capacity", "field": "slots", "actual": 2, "limit": 1}))
        status, body, headers = self.relay("GET", "/missing?which=item", first)
        self.assertEqual((status, body, headers["X-Publish-Relayed"]), (404, b"missing", "1"))
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.relay("POST", "/write", first, bytes(range(256)))[:2], (201, bytes(range(256))))
        status, body, headers = self.relay("GET", "/truncated", first)
        self.assertEqual((status, body), (502, {"error": "truncated_app_response"}))
        self.assertNotIn("X-Publish-Relayed", headers)
        second_stop = fence(3, controller=REPLACEMENT)
        self.assertEqual(self.call("POST", "/v1/stop", second_stop)[0], 200)
        self.assertEqual(self.relay("GET", "/", first)[0], 409)
        self.assertEqual(self.call("POST", "/v1/stop", fence(9))[0], 409)
        self.assertEqual(self.call("POST", "/v1/start", {**ticket(4, controller=REPLACEMENT), **PROFILE})[0], 200)
        self.assertIn(("stop", APP_ID, 24), self.sandbox.calls)

    def test_capacity_denials_select_real_limiting_resources_and_leave_relays_running(self):
        self.runner.slots, self.runner.memory_mib, self.runner.cpu_millis, self.runner.max_apps = 2, 256, 500, 3
        self.assertEqual(self.upload()[0], 200)
        first = {**ticket(1), **PROFILE}
        second = {**first, "app_id": "5" * 32}
        third = {**first, "app_id": "6" * 32}
        for start in (first, second):
            self.assertEqual(self.call("POST", "/v1/start", start)[0], 200)
        self.assertEqual(self.call("POST", "/v1/start", third)[:2],
                         (507, {"error": "runtime_capacity", "field": "slots", "actual": 3, "limit": 2}))
        self.assertEqual(self.relay("GET", "/", ticket(1))[:2], (200, b"ok"))
        self.assertEqual(self.call("POST", "/v1/stop", {**fence(2), "app_id": second["app_id"]})[0], 200)
        self.assertEqual(self.call("POST", "/v1/start", third | {"memory_mib": 129})[:2],
                         (507, {"error": "runtime_capacity", "field": "memory_mib", "actual": 257, "limit": 256}))
        self.assertEqual(self.call("POST", "/v1/start", third | {"cpu_millis": 251})[:2],
                         (507, {"error": "runtime_capacity", "field": "cpu_millis", "actual": 501, "limit": 500}))
        self.assertEqual(self.call("POST", "/v1/start", third)[0], 200)

    def test_concurrent_starts_compete_for_the_last_slot(self):
        self.assertEqual(self.upload()[0], 200)
        requests = ({**ticket(1), **PROFILE}, {**ticket(1), **PROFILE, "app_id": "5" * 32})
        ready = threading.Barrier(len(requests))

        def start(payload):
            ready.wait(timeout=5)
            return self.call("POST", "/v1/start", payload)

        with ThreadPoolExecutor(max_workers=len(requests)) as executor:
            replies = list(executor.map(start, requests))
        self.assertEqual(sorted(reply[0] for reply in replies), [200, 507])
        rejected = next(reply for reply in replies if reply[0] == 507)
        self.assertEqual(rejected[1], {"error": "runtime_capacity", "field": "slots", "actual": 2, "limit": 1})
        with patch.object(self.sandbox.volumes, "_verify_pool"):
            status, capacity, _ = self.call("GET", "/v1/capacity")
        self.assertEqual(status, 200)
        self.assertEqual(capacity["slots"], {"used": 1, "limit": 1})
        self.assertEqual(sum(call[0] == "start" for call in self.sandbox.calls), 1)

    def test_disk_and_launch_failures_return_only_safe_operation_codes(self):
        self.assertEqual(self.upload()[0], 200)
        for generation, exception, expected in (
            (1, VolumeCapacityError(actual=72, limit=48),
             (507, {"error": "runtime_capacity", "field": "storage_mib", "actual": 72, "limit": 48})),
            (3, VolumeCapacityError(), (507, {"error": "runtime_capacity", "field": "storage_mib"})),
            (5, AppNotReady("sensitive captured application output"), (503, {"error": "app_unready"})),
            (7, RunnerError("sensitive executor diagnostics"), (503, {"error": "app_start_failed"})),
        ):
            with self.subTest(generation=generation), patch.object(self.sandbox, "start", side_effect=exception):
                self.assertEqual(self.call("POST", "/v1/start", {**ticket(generation), **PROFILE})[:2], expected)
                self.assertNotIn(APP_ID, self.runner.routes)
                self.assertEqual(self.call("POST", "/v1/stop", fence(generation + 1))[0], 200)

    def test_restart_requires_fresh_fence_and_recovers_the_writer(self):
        pool_check = patch.object(self.sandbox.volumes, "_verify_pool")
        pool_check.start()
        self.addCleanup(pool_check.stop)
        self.server.runner = self.open_runner(slots=2)
        self.assertEqual(self.upload()[0], 200)
        profile = {"memory_mib": 32, "cpu_millis": 100, "storage_mib": 0}
        earlier = ticket(2)
        later = ticket(2) | {"app_id": "f" * 32}
        for original in (later, earlier):
            self.assertEqual(self.call("POST", "/v1/start", original | profile)[0], 200)
        status, snapshot, _ = self.call("GET", "/v1/runtime-state")
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["capacity"]["slots"], {"used": 2, "limit": 2})
        self.assertEqual(snapshot["running"], [earlier, later])

        replacement = self.server.runner = self.open_runner(slots=2)
        recoveries = [set(call[1]) for call in self.sandbox.calls if call[0] == "recover"]
        self.assertIn({earlier["app_id"], later["app_id"]}, recoveries)
        self.assertFalse(replacement.routes)
        with self.assertRaises(Rejected) as failure:
            replacement.start(Ticket.parse(earlier), Profile.parse(profile))
        self.assertEqual(failure.exception.code, "stale_fence")
        stopped = {name: metric | {"used": 0} for name, metric in snapshot["capacity"].items()}
        self.assertEqual(self.call("GET", "/v1/runtime-state")[:2], (200, {"capacity": stopped, "running": []}))

        fresh = ticket(3)
        self.assertEqual(self.call("POST", "/v1/start", fresh | profile)[0], 200)
        status, snapshot, _ = self.call("GET", "/v1/runtime-state")
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["capacity"]["slots"], {"used": 1, "limit": 2})
        self.assertEqual(snapshot["running"], [fresh])

    def test_deletion_fences_running_app_releases_catalog_and_retains_shared_images(self):
        other_id = "e" * 32
        later_id = "f" * 32
        alias_digest = "sha256:" + "b" * 64
        profile = {"memory_mib": 32, "cpu_millis": 100, "storage_mib": 0}
        self.server.runner = self.open_runner(slots=2)
        self.assertEqual(self.upload()[0], 200)
        with self.runner.state.connect() as db:
            db.execute("INSERT INTO image VALUES (?,?,?)", (alias_digest, len(ARTIFACT), IMAGE))
        first = ticket(1)
        other = ticket(1) | {"app_id": other_id, "digest": alias_digest}
        for app in (first, other):
            self.assertEqual(self.call("POST", "/v1/start", app | profile)[0], 200)

        request = fence(2) | {"unreferenced_digests": [DIGEST]}
        for client in ("missing", "different"):
            with self.subTest(client=client), self.assertRaises((OSError, http.client.HTTPException)):
                self.call("POST", "/v1/delete", request, client=client)
        self.assertEqual(self.call("POST", "/v1/delete", request | {"generation": 1})[:2],
                         (409, {"error": "stale_fence"}))
        self.assertEqual(self.call("POST", "/v1/delete", request)[:2],
                         (200, fence(2) | {"deleted": True}))
        self.assertEqual(self.sandbox.calls.count(("purge", APP_ID)), 1)
        self.assertEqual(self.sandbox.removed_images, set())
        self.assertEqual(self.relay("GET", "/", first)[0], 409)
        self.assertEqual(self.call("POST", "/v1/health", other)[:2], (200, other | {"ready": True}))
        with self.runner.state.connect() as db:
            self.assertEqual([row["digest"] for row in db.execute("SELECT digest FROM image")], [alias_digest])
        self.assertEqual(self.call("POST", "/v1/start", ticket(3) | profile)[:2], (409, {"error": "app_deleted"}))
        self.assertEqual(self.call("POST", "/v1/stop", fence(3))[:2], (409, {"error": "app_deleted"}))
        self.assertEqual(self.call("POST", "/v1/start", other | profile | {"app_id": later_id})[0], 200)

        self.server.runner = self.open_runner(slots=2)
        self.assertEqual(self.call("POST", "/v1/delete", request)[:2],
                         (200, fence(2) | {"deleted": True}))
        self.assertEqual(self.sandbox.calls.count(("purge", APP_ID)), 1)
        self.assertEqual(self.call("POST", "/v1/start", ticket(4) | profile)[:2], (409, {"error": "app_deleted"}))

    def test_failed_purge_is_retried_after_restart_and_only_completed_once(self):
        self.assertEqual(self.upload()[0], 200)
        self.assertEqual(self.call("POST", "/v1/start", ticket(1) | PROFILE)[0], 200)
        request = fence(2) | {"unreferenced_digests": [DIGEST]}
        with patch.object(self.sandbox, "purge", side_effect=RunnerError("private diagnostics")):
            self.assertEqual(self.call("POST", "/v1/delete", request)[:2],
                             (503, {"error": "app_delete_failed"}))
        self.assertEqual(self.relay("GET", "/", ticket(1))[0], 409)
        with patch.object(self.sandbox.volumes, "_verify_pool"):
            self.assertEqual(self.call("GET", "/v1/capacity")[1]["slots"], {"used": 1, "limit": 1})
        self.assertEqual(self.sandbox.removed_images, set())
        self.server.runner = self.open_runner()
        resumed = fence(3, controller=REPLACEMENT) | {"unreferenced_digests": [DIGEST]}
        self.assertEqual(self.call("POST", "/v1/delete", resumed)[:2],
                         (200, fence(3, controller=REPLACEMENT) | {"deleted": True}))
        self.assertEqual(self.sandbox.removed_images, {IMAGE})
        self.assertEqual(self.call("POST", "/v1/delete", request)[0], 409)
        self.assertEqual(self.call("POST", "/v1/delete", resumed)[0], 200)
        self.assertEqual(self.sandbox.calls.count(("purge", APP_ID)), 1)
        self.assertEqual(self.upload()[0], 200)
        self.assertTrue(self.sandbox.verify_image(IMAGE))
        self.assertEqual(self.call("POST", "/v1/delete", resumed)[0], 200)
        self.assertTrue(self.sandbox.verify_image(IMAGE))

    def test_deletion_cleans_partial_image_load_after_restart_and_protects_managed_aliases(self):
        alias_digest = "sha256:" + "b" * 64
        unmanaged_image = "sha256:" + "c" * 64
        pending_image = "sha256:" + "d" * 64
        with self.runner.state.connect() as db:
            db.execute("INSERT INTO image VALUES (?,?,?)", (alias_digest, len(ARTIFACT), IMAGE))

        def interrupted_import(path, *, before_load=None):
            self.assertEqual(Path(path).read_bytes(), ARTIFACT)
            if before_load is not None:
                before_load({IMAGE, unmanaged_image, pending_image}, {IMAGE, unmanaged_image})
            raise RunnerError("the service lost its response after writing image metadata")

        with patch.object(self.sandbox, "import_image", side_effect=interrupted_import):
            self.assertEqual(self.upload()[:2], (422, {"error": "image_import_failed"}))
        self.server.runner = self.open_runner()
        discard = fence(1) | {"unreferenced_digests": [DIGEST]}
        self.assertEqual(self.call("POST", "/v1/delete", discard)[:2], (200, fence(1) | {"deleted": True}))
        self.assertEqual(self.sandbox.removed_images, {pending_image})
        selector = fence(1) | {"app_id": "e" * 32, "unreferenced_digests": [alias_digest]}
        self.assertEqual(self.call("POST", "/v1/delete", selector)[0], 200)
        self.assertEqual(self.sandbox.removed_images, {pending_image, IMAGE})

    def test_deletion_validates_digest_list_and_accepts_the_full_history_bound(self):
        for invalid in (None, [DIGEST, DIGEST], ["not a digest"], ["sha256:" + f"{n:064x}" for n in range(257)]):
            with self.subTest(value=type(invalid), size=len(invalid) if invalid is not None else None):
                self.assertEqual(self.call("POST", "/v1/delete", fence(1) | {"unreferenced_digests": invalid})[:2],
                                 (400, {"error": "invalid_digests"}))
        full = ["sha256:" + f"{n:064x}" for n in range(256)]
        self.assertEqual(self.call("POST", "/v1/delete", fence(1) | {"unreferenced_digests": full})[:2],
                         (200, fence(1) | {"deleted": True}))

    def test_deletion_serializes_intake_and_rechecks_shared_digest_on_retry(self):
        request = fence(2) | {"unreferenced_digests": [DIGEST]}
        self.assertEqual(self.upload()[0], 200)
        self.assertEqual(self.call("POST", "/v1/start", ticket(1) | PROFILE)[0], 200)
        with self.intake.exclusive():
            self.assertEqual(self.call("POST", "/v1/delete", request)[:2],
                             (429, {"error": "image_intake_busy"}))
        self.assertEqual(self.relay("GET", "/", ticket(1))[0], 200)

        with patch.object(self.sandbox, "remove_image", side_effect=RunnerError("GC interrupted")):
            self.assertEqual(self.call("POST", "/v1/delete", request)[:2],
                             (503, {"error": "app_delete_failed"}))
        self.assertEqual(self.relay("GET", "/", ticket(1))[0], 409)
        other = ticket(1) | {"app_id": "f" * 32}
        self.assertEqual(self.call("POST", "/v1/start", other | PROFILE)[0], 200)
        self.assertEqual(self.call("POST", "/v1/delete", request)[:2], (503, {"error": "app_delete_failed"}))
        repaired = request | {"unreferenced_digests": []}
        self.assertEqual(self.call("POST", "/v1/delete", repaired)[:2],
                         (200, fence(2) | {"deleted": True}))
        self.assertEqual(self.sandbox.removed_images, set())
        self.assertEqual(self.call("POST", "/v1/health", other)[0], 200)


if __name__ == "__main__":
    unittest.main()
