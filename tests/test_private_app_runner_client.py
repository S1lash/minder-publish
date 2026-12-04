"""Real loopback mTLS with synthetic leaves and a bounded mock runner protocol."""

import hashlib
import ipaddress
import json
import ssl
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from minder_publish.errors import PublishError
from minder_publish.server.app_deployments import LaunchTicket
from minder_publish.server.app_runner_client import AppRunnerClient, RunnerUnavailable


def certificate(name, *, issuer=None, issuer_key=None, usage=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    instant = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer.subject if issuer else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(instant - timedelta(days=1))
        .not_valid_after(instant + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if issuer:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False,
        )
    else:
        builder = builder.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True,
        )
    if usage:
        builder = builder.add_extension(x509.ExtendedKeyUsage([usage]), critical=True)
    if usage == ExtendedKeyUsageOID.SERVER_AUTH:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False,
        )
    return builder.sign(issuer_key or key, hashes.SHA256()), key


@pytest.fixture
def transport(tmp_path):
    ca, ca_key = certificate("synthetic test CA")
    server_cert, server_key = certificate(
        "test runner", issuer=ca, issuer_key=ca_key, usage=ExtendedKeyUsageOID.SERVER_AUTH,
    )
    client_cert, client_key = certificate(
        "test Publish controller", issuer=ca, issuer_key=ca_key, usage=ExtendedKeyUsageOID.CLIENT_AUTH,
    )
    for name, value in (("ca", ca), ("server", server_cert), ("client", client_cert)):
        (tmp_path / f"{name}.pem").write_bytes(value.public_bytes(serialization.Encoding.PEM))
    for name, value in (("server", server_key), ("client", client_key)):
        (tmp_path / f"{name}.key").write_bytes(value.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ))
    received = []
    reply = [None]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle(self):
            try:
                super().handle()
            except ConnectionResetError:
                # A client that rejects the server pin closes before sending HTTP.
                pass

        def exchange(self):
            assert self.connection.getpeercert(binary_form=True) == client_cert.public_bytes(serialization.Encoding.DER)
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            received.append((self.command, self.path, dict(self.headers), body))
            if reply[0] is not None:
                status, headers, payload = reply[0]
            elif self.path.startswith("/v1/images/"):
                receipt = {
                    "digest": self.path.rsplit("/", 1)[1], "size": len(body), "image": "sha256:" + "b" * 64,
                }
                status, headers, payload = 200, {"Content-Type": "application/json"}, json.dumps(receipt).encode()
            else:
                status, headers, payload = 200, {"Content-Type": "application/json"}, b'{"ready":true}'
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            if "Content-Length" not in headers and status != 204:
                self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = exchange

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tmp_path / "server.pem", tmp_path / "server.key")
        context.load_verify_locations(cafile=tmp_path / "ca.pem")
        context.verify_mode = ssl.CERT_REQUIRED
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        options = {
            "ca_file": tmp_path / "ca.pem",
            "cert_file": tmp_path / "client.pem",
            "key_file": tmp_path / "client.key",
            "peer_sha256": server_cert.fingerprint(hashes.SHA256()).hex(),
            "timeout_seconds": 3,
            "request_limit": 16,
            "response_limit": 32,
            "upload_limit": 200_000,
        }
        endpoint = f"https://127.0.0.1:{server.server_port}"
        try:
            yield endpoint, options, received, reply
        finally:
            server.shutdown()
            thread.join(timeout=3)


def ticket():
    return LaunchTicket("a" * 32, "b" * 32, 3, "c" * 32, "d" * 32, "sha256:" + "e" * 64)


def test_pinned_mtls_and_exact_streamed_upload(tmp_path, transport):
    endpoint, options, received, _ = transport
    client = AppRunnerClient(endpoint, **options)
    assert client.ready()
    path = tmp_path / "staged-image"
    archive = b"synthetic archive bytes" * 5000
    path.write_bytes(archive)
    digest = "sha256:" + hashlib.sha256(archive).hexdigest()
    assert client.upload(digest, path, size=len(archive)) == {
        "digest": digest, "size": len(archive), "image": "sha256:" + "b" * 64,
    }
    method, target, headers, body = received[-1]
    assert (method, target, body) == ("PUT", f"/v1/images/{digest}", archive)
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Length"] == str(len(archive))
    assert "Transfer-Encoding" not in headers


def test_capacity_requires_an_exact_receipt_over_pinned_mtls(transport):
    endpoint, options, received, reply = transport
    client = AppRunnerClient(endpoint, **options)
    metrics = {name: {"used": 0, "limit": 1} for name in ("slots", "cpu_millis", "memory_mib", "storage_mib")}
    reply[0] = 200, {"Content-Type": "application/json"}, json.dumps(metrics).encode()
    assert client.capacity() == metrics
    method, path, _, body = received[-1]
    assert (method, path, body) == ("GET", "/v1/capacity", b"")

    for malformed in (
        metrics | {"slots": {"used": True, "limit": 2}},
        metrics | {"storage_mib": {"used": 1, "limit": 0}},
        metrics | {"cpu_millis": {"used": -1, "limit": 2}},
        metrics | {"unexpected": None},
    ):
        reply[0] = 200, {"Content-Type": "application/json"}, json.dumps(malformed).encode()
        with pytest.raises(RunnerUnavailable, match="capacity receipt"):
            client.capacity()


def test_runtime_state_validates_the_complete_runner_observation(transport, monkeypatch):
    endpoint, options, received, reply = transport
    client = AppRunnerClient(endpoint, **options)
    ticket = LaunchTicket("1" * 32, "2" * 32, 3, "4" * 32, "5" * 32, "sha256:" + "6" * 64)
    metrics = {name: {"used": 1, "limit": 2} for name in ("slots", "cpu_millis", "memory_mib", "storage_mib")}
    row = asdict(ticket)
    receipt = {"capacity": metrics, "running": [row]}
    headers = {"Content-Type": "application/json"}
    reply[0] = 200, headers, json.dumps(receipt).encode()
    assert client.runtime_state() == (metrics, {ticket})
    method, path, _, body = received[-1]
    assert (method, path, body) == ("GET", "/v1/runtime-state", b"")

    for malformed in (
        receipt | {"capacity": []},
        receipt | {"capacity": metrics | {"slots": {"used": 0, "limit": 2}}},
        receipt | {"running": [row, row | {"generation": 4}]},
        receipt | {"running": [row | {"generation": True}]},
        receipt | {"running": [row | {"token": "incomplete"}]},
    ):
        reply[0] = 200, headers, json.dumps(malformed).encode()
        with pytest.raises(RunnerUnavailable):
            client.runtime_state()

    reply[0] = 404, headers, b'{"error":"route_not_found"}'
    monkeypatch.setattr(client, "capacity", lambda: metrics)
    assert client.runtime_state() == (metrics, None)
    reply[0] = 503, headers, b'{"error":"runner_unavailable"}'
    with pytest.raises(RunnerUnavailable):
        client.runtime_state()


@pytest.mark.parametrize(("rejection", "field", "actual", "limit"), (
    ({"error": "runtime_capacity"}, None, None, None),
    ({"error": "runtime_capacity", "field": "slots", "actual": 3, "limit": 2}, "slots", 3, 2),
    ({"error": "runtime_capacity", "field": "cpu_millis", "actual": 1250, "limit": 1000},
     "cpu_millis", 1250, 1000),
    ({"error": "runtime_capacity", "field": "memory_mib", "actual": 2304, "limit": 2048},
     "memory_mib", 2304, 2048),
    ({"error": "runtime_capacity", "field": "storage_mib"}, "storage_mib", None, None),
))
def test_start_distinguishes_legacy_and_structured_capacity_from_runner_outage(
    transport, rejection, field, actual, limit,
):
    endpoint, options, _, reply = transport
    reply[0] = 507, {"Content-Type": "application/json"}, json.dumps(rejection).encode()
    with pytest.raises(PublishError) as failure:
        AppRunnerClient(endpoint, **options).start(
            ticket(), {"cpu_millis": 250, "memory_mib": 128, "storage_mib": 0},
        )
    error = failure.value
    assert (error.code, error.status, error.field, error.actual, error.limit) == (
        "app_runtime_capacity", 507, field, actual, limit,
    )


def test_rejections_validate_status_operation_and_the_entire_envelope(transport):
    endpoint, options, _, reply = transport
    client = AppRunnerClient(endpoint, **options)
    resources = {"cpu_millis": 250, "memory_mib": 128, "storage_mib": 0}
    for status, body in (
        (503, b'{"error":"runner_unavailable"}'),
        (503, b'{"error":"runtime_capacity"}'),
        (507, b'{"error":"runtime_capacity","detail":"secret runner output"}'),
        (507, b'{"error":"runtime_capacity","error":"runtime_capacity"}'),
        (507, b'{"error":"runtime_capacity","field":"slots","actual":false,"limit":2}'),
        (507, b'{"error":"runtime_capacity","field":"slots","actual":2,"limit":2}'),
        (507, b'{"error":"runtime_capacity","field":"secret","actual":3,"limit":2}'),
        (507, b'{"error":"runtime_capacity","field":"cpu_millis"}'),
        (507, b'{"error":"runtime_capacity","field":"slots","actual":9223372036854775808,"limit":2}'),
        (422, b'{"error":"invalid_image_archive"}'),
    ):
        reply[0] = status, {"Content-Type": "application/json"}, body
        with pytest.raises(RunnerUnavailable) as failure:
            client.start(ticket(), resources)
        assert "secret" not in str(failure.value)

    reply[0] = 507, {"Content-Type": "application/json"}, b'{"error":"runtime_capacity"}'
    with pytest.raises(RunnerUnavailable):
        client.stop(ticket())


def test_known_build_and_runtime_failures_cross_only_the_matching_control_route(tmp_path, transport):
    endpoint, options, _, reply = transport
    client = AppRunnerClient(endpoint, **options)
    launch = ticket()
    resources = {"cpu_millis": 250, "memory_mib": 128, "storage_mib": 0}
    path = tmp_path / "synthetic-image"
    path.write_bytes(b"synthetic fixture")
    failures = (
        (lambda: client.start(launch, resources), 409, "image_unavailable", "app_build_unavailable"),
        (lambda: client.start(launch, resources), 503, "app_unready", "app_health_check_failed"),
        (lambda: client.start(launch, resources), 503, "app_start_failed", "app_runtime_start_failed"),
        (lambda: client.stop(launch), 503, "app_stop_failed", "app_runtime_stop_failed"),
        (lambda: client.stop(launch), 409, "stale_fence", "app_runtime_conflict"),
        (lambda: client.stop(launch), 507, "app_catalog_capacity", "app_catalog_capacity"),
        (lambda: client.upload(launch.digest, path, size=path.stat().st_size),
         422, "invalid_image_archive", "app_build_rejected"),
        (lambda: client.upload(launch.digest, path, size=path.stat().st_size),
         507, "staging_capacity", "app_build_storage_capacity"),
        (lambda: client.upload(launch.digest, path, size=path.stat().st_size),
         507, "image_catalog_capacity", "app_build_catalog_capacity"),
        (lambda: client.upload(launch.digest, path, size=path.stat().st_size),
         408, "request_timeout", "app_upload_timeout"),
    )
    for operation, status, code, expected in failures:
        reply[0] = status, {"Content-Type": "application/json"}, json.dumps({"error": code}).encode()
        with pytest.raises(PublishError) as failure:
            operation()
        assert (failure.value.status, failure.value.code) == (status, expected)


def test_pin_mismatch_sends_no_command_or_uploaded_bytes(tmp_path, transport):
    endpoint, options, received, _ = transport
    client = AppRunnerClient(endpoint, **(options | {"peer_sha256": "0" * 64}))
    path = tmp_path / "staged-image"
    path.write_bytes(b"secret synthetic archive")
    with pytest.raises(RunnerUnavailable, match="configured peer"):
        client.upload(ticket().digest, path, size=path.stat().st_size)
    assert received == []


def test_proxy_keeps_app_status_and_only_allowlisted_headers(transport):
    endpoint, options, received, reply = transport
    client = AppRunnerClient(endpoint, **options)
    result = b'{"error":"synthetic"}'
    reply[0] = 500, {
        "Content-Type": "application/json", "X-Publish-Relayed": "1", "Set-Cookie": "hidden",
    }, result
    intent = ticket()
    assert client.request(intent, "POST", "/report?a=1", "application/json", b"{}") == (
        500, {"content-type": "application/json"}, result,
    )
    method, target, headers, body = received[-1]
    assert (method, target, body) == ("POST", f"/v1/apps/{intent.app_id}/http/report?a=1", b"{}")
    assert headers["X-Publish-Controller"] == intent.controller
    assert headers["X-Publish-Generation"] == str(intent.generation)
    assert headers["X-Publish-Digest"] == intent.digest
    assert "Authorization" not in headers and "Cookie" not in headers
    reply[0] = 500, {"Content-Type": "application/json"}, result
    with pytest.raises(RunnerUnavailable, match="not confirmed"):
        client.request(intent, "GET", "/", None, b"")
    reply[0] = 204, {"X-Publish-Relayed": "1"}, b""
    assert client.request(intent, "GET", "/", None, b"") == (204, {}, b"")


def test_strict_limits_and_duplicate_control_keys_are_rejected(transport):
    endpoint, options, received, reply = transport
    client = AppRunnerClient(endpoint, **options)
    with pytest.raises(PublishError, match="app http request limit"):
        client.request(ticket(), "POST", "/", None, b"z" * 17)
    with pytest.raises(PublishError, match="app http target"):
        client.request(ticket(), "GET", "//example.invalid", None, b"")
    assert received == []
    reply[0] = 200, {"X-Publish-Relayed": "1", "Content-Length": "33"}, b""
    with pytest.raises(RunnerUnavailable, match="response length"):
        client.request(ticket(), "GET", "/", None, b"")
    reply[0] = 200, {"Content-Type": "application/json"}, b'{"ready":true,"ready":true}'
    with pytest.raises(RunnerUnavailable, match="control receipt"):
        client.health(ticket())
    assert json.loads(received[-1][-1]) == asdict(ticket())
