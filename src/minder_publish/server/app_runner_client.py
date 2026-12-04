"""Mutually authenticated, pinned transport to the operator-owned app runner."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import os
import re
import ssl
import stat
import time
from dataclasses import asdict
from urllib.parse import urlsplit

from minder_publish.errors import PublishError

from .app_deployments import IDENTIFIER, IMAGE_DIGEST, RESOURCE_FIELDS, LaunchTicket


CAPACITY_FIELDS = ("slots", *RESOURCE_FIELDS)
CONTROL_RESPONSE_LIMIT = 16 * 1024
TRANSFER_CHUNK_BYTES = 64 * 1024
RELAY_HEADER = "x-publish-relayed"
RESPONSE_HEADERS = ("content-type", "location")
MAX_HEADER_VALUE_BYTES = 4096
MAX_TARGET_BYTES = 8192
MAX_CAPACITY_VALUE = 2**63 - 1
SNAPSHOT_TIMEOUT_SECONDS = 5
RUNTIME_SNAPSHOT_REJECTIONS = {(404, "route_not_found"): "app_runner_snapshot_unsupported"}

FENCE_REJECTIONS = {
    (409, "retired_controller"): "app_runtime_conflict",
    (409, "stale_fence"): "app_runtime_conflict",
    (507, "app_catalog_capacity"): "app_catalog_capacity",
}
START_REJECTIONS = FENCE_REJECTIONS | {
    (409, "image_unavailable"): "app_build_unavailable",
    (503, "app_start_failed"): "app_runtime_start_failed",
    (503, "app_unready"): "app_health_check_failed",
    (503, "invalid_executor_target"): "app_runtime_start_failed",
    (507, "runtime_capacity"): "app_runtime_capacity",
}
STOP_REJECTIONS = FENCE_REJECTIONS | {
    (503, "app_stop_failed"): "app_runtime_stop_failed",
}
DELETE_REJECTIONS = FENCE_REJECTIONS | {
    (429, "image_intake_busy"): "app_upload_busy",
    (503, "app_delete_failed"): "app_runtime_delete_failed",
}
UPLOAD_REJECTIONS = {
    (400, "image_size_mismatch"): "app_build_rejected",
    (400, "truncated_request"): "app_build_rejected",
    (408, "request_timeout"): "app_upload_timeout",
    (409, "image_identity_conflict"): "app_build_conflict",
    (409, "image_size_conflict"): "app_build_conflict",
    (413, "image_size_limit"): "app_image_size_limit",
    (413, "request_size_limit"): "app_image_size_limit",
    (422, "image_digest_mismatch"): "app_build_rejected",
    (422, "image_import_failed"): "app_build_rejected",
    (422, "invalid_archive_metadata"): "app_build_rejected",
    (422, "invalid_image_archive"): "app_build_rejected",
    (422, "invalid_layer"): "app_build_rejected",
    (422, "oci_image_required"): "app_build_rejected",
    (422, "single_oci_image_required"): "app_build_rejected",
    (422, "sparse_layer_entry"): "app_build_rejected",
    (429, "image_intake_busy"): "app_upload_busy",
    (507, "engine_capacity"): "app_build_storage_capacity",
    (507, "image_catalog_capacity"): "app_build_catalog_capacity",
    (507, "staging_capacity"): "app_build_storage_capacity",
}
PREIMPORT_REJECTIONS = frozenset({
    "engine_capacity", "image_catalog_capacity", "image_digest_mismatch",
    "image_intake_busy", "image_size_limit", "image_size_mismatch", "invalid_archive_metadata",
    "invalid_image_archive", "invalid_layer", "oci_image_required", "request_size_limit",
    "request_timeout", "single_oci_image_required", "sparse_layer_entry", "staging_capacity",
    "truncated_request",
})


class RunnerUnavailable(ConnectionError):
    """The private runner did not give a response that can authorize anything."""


class BuildRejectedBeforeImport(PublishError):
    """The runner proved it did not attempt to import this upload."""

class AppRunnerClient:
    def __init__(
        self, url, *, ca_file, cert_file, key_file, peer_sha256, timeout_seconds,
        request_limit, response_limit, upload_limit, upload_timeout_seconds=240,
    ):
        try:
            parsed = urlsplit(url)
            self.host = parsed.hostname
            self.port = parsed.port if parsed.port is not None else 443
        except (TypeError, ValueError) as error:
            raise PublishError("invalid_app_runner_url", 503) from error
        if (
            parsed.scheme != "https" or not self.host or not self.port or parsed.path not in ("", "/")
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or not isinstance(url, str)
            or any(not 32 < ord(character) < 127 or character in "\\?#" for character in url)
        ):
            raise PublishError("invalid_app_runner_url", 503)
        if not isinstance(peer_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", peer_sha256) is None:
            raise PublishError("invalid_app_runner_peer", 503)
        if (
            type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0
            or type(upload_timeout_seconds) not in (int, float) or not math.isfinite(upload_timeout_seconds)
            or upload_timeout_seconds <= 0
            or any(type(limit) is not int or limit <= 0 for limit in (request_limit, response_limit, upload_limit))
        ):
            raise PublishError("invalid_app_runner_limits", 503)
        self.peer_sha256 = peer_sha256
        self.timeout_seconds = timeout_seconds
        self.upload_timeout_seconds = upload_timeout_seconds
        self.request_limit = request_limit
        self.response_limit = response_limit
        self.upload_limit = upload_limit
        try:
            self.context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(ca_file))
            self.context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.context.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
        except (OSError, ValueError) as error:
            raise PublishError("app_runner_tls_unavailable", 503) from error

    def ready(self):
        receipt = self._control("GET", "/v1/ready")
        return receipt.keys() == {"ready"} and receipt["ready"] is True

    def capacity(self):
        return self._capacity_receipt(self._control("GET", "/v1/capacity", timeout=SNAPSHOT_TIMEOUT_SECONDS))

    @staticmethod
    def _capacity_receipt(receipt):
        if type(receipt) is not dict:
            raise RunnerUnavailable("Invalid runner capacity receipt.")
        if receipt.keys() != set(CAPACITY_FIELDS) or any(
            type(metric) is not dict or metric.keys() != {"used", "limit"}
            or type(metric["used"]) is not int or metric["used"] < 0
            or type(metric["limit"]) is not int or metric["limit"] <= 0
            for metric in receipt.values()
        ):
            raise RunnerUnavailable("Invalid runner capacity receipt.")
        return receipt

    def runtime_state(self):
        """Read the runner's reservations and exact running tickets as one observation."""
        try:
            receipt = self._control("GET", "/v1/runtime-state", rejections=RUNTIME_SNAPSHOT_REJECTIONS,
                                    timeout=SNAPSHOT_TIMEOUT_SECONDS)
        except PublishError as error:
            if error.code != "app_runner_snapshot_unsupported":
                raise
            return self.capacity(), None
        if receipt.keys() != {"capacity", "running"} or type(receipt["running"]) is not list:
            raise RunnerUnavailable("Invalid runner runtime receipt.")
        capacity = self._capacity_receipt(receipt["capacity"])
        if len(receipt["running"]) > capacity["slots"]["used"]:
            raise RunnerUnavailable("Invalid runner runtime receipt.")
        running = {}
        for row in receipt["running"]:
            if (type(row) is not dict or row.keys() != {"app_id", "controller", "generation", "token", "revision_id", "digest"}
                    or any(type(row[key]) is not str or IDENTIFIER.fullmatch(row[key]) is None
                           for key in ("app_id", "controller", "token", "revision_id"))
                    or type(row["digest"]) is not str or IMAGE_DIGEST.fullmatch(row["digest"]) is None
                    or type(row["generation"]) is not int or not 0 < row["generation"] <= MAX_CAPACITY_VALUE
                    or row["app_id"] in running):
                raise RunnerUnavailable("Invalid runner runtime ticket.")
            running[row["app_id"]] = LaunchTicket(**row)
        return capacity, frozenset(running.values())

    def start(self, ticket, resources):
        payload = asdict(ticket) | {key: resources[key] for key in RESOURCE_FIELDS}
        return self._control("POST", "/v1/start", payload, rejections=START_REJECTIONS)

    def stop(self, fence):
        return self._control("POST", "/v1/stop", asdict(fence), rejections=STOP_REJECTIONS)

    def delete(self, fence, unreferenced_digests):
        payload = asdict(fence) | {"unreferenced_digests": unreferenced_digests}
        return self._control("POST", "/v1/delete", payload, rejections=DELETE_REJECTIONS)

    def health(self, ticket):
        return self._control("POST", "/v1/health", asdict(ticket))

    def upload(self, digest, path, *, size):
        if not isinstance(digest, str) or IMAGE_DIGEST.fullmatch(digest) is None:
            raise PublishError("invalid_app_image_digest", 400, field="digest")
        if type(size) is not int or not 0 < size <= self.upload_limit:
            raise PublishError("app_image_size_limit", 413, limit=self.upload_limit)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise PublishError("app_upload_size_mismatch", 409)
                status, headers, response = self._exchange(
                    "PUT", f"/v1/images/{digest}",
                    {"Content-Type": "application/octet-stream", "Content-Length": str(size)},
                    self._file_chunks(source, size), CONTROL_RESPONSE_LIMIT, timeout=self.upload_timeout_seconds,
                )
        except RunnerUnavailable:
            raise
        except OSError as error:
            raise PublishError("app_upload_unavailable", 503) from error
        receipt = self._json_response(status, headers, response, rejections=UPLOAD_REJECTIONS)
        if (
            receipt.keys() != {"digest", "size", "image"}
            or receipt["digest"] != digest or type(receipt["size"]) is not int or receipt["size"] != size
            or not isinstance(receipt["image"], str) or IMAGE_DIGEST.fullmatch(receipt["image"]) is None
        ):
            raise RunnerUnavailable("Invalid image intake receipt.")
        return receipt

    def request(self, ticket, method, target, content_type, body):
        if method not in ("GET", "POST"):
            raise PublishError("app_http_method", 405)
        if (
            not isinstance(target, str) or not target.startswith("/") or target.startswith("//")
            or len(target) > MAX_TARGET_BYTES or not self._value(target) or any(character in target for character in "#\\")
            or " " in target
        ):
            raise PublishError("app_http_target", 400)
        if not isinstance(body, bytes) or len(body) > self.request_limit:
            raise PublishError("app_http_request_limit", 413, limit=self.request_limit)
        if method == "GET" and body:
            raise PublishError("app_http_body", 400)
        if content_type is not None and not self._bounded_header(content_type):
            raise PublishError("app_http_content_type", 400)
        if IDENTIFIER.fullmatch(ticket.app_id) is None:
            raise RunnerUnavailable("Invalid app route identity.")
        headers = {
            "X-Publish-Controller": ticket.controller,
            "X-Publish-Generation": str(ticket.generation),
            "X-Publish-Token": ticket.token,
            "X-Publish-Revision": ticket.revision_id,
            "X-Publish-Digest": ticket.digest,
        }
        if content_type:
            headers["Content-Type"] = content_type
        if method == "POST":
            headers["Content-Length"] = str(len(body))
        status, response_headers, response = self._exchange(
            method, f"/v1/apps/{ticket.app_id}/http{target}", headers,
            body if method == "POST" else None, self.response_limit,
        )
        if self._header(response_headers, RELAY_HEADER) != "1" or not 200 <= status <= 599:
            raise RunnerUnavailable("App response was not confirmed by the runner.")
        allowed = {}
        for name in RESPONSE_HEADERS:
            value = self._header(response_headers, name)
            if value is not None:
                if not self._bounded_header(value):
                    raise RunnerUnavailable("Invalid app response header.")
                allowed[name] = value
        return status, allowed, response

    def _control(self, method, target, value=None, *, rejections=None, timeout=None):
        body = None if value is None else json.dumps(value, separators=(",", ":")).encode("ascii")
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        timeout = None if timeout is None else min(self.timeout_seconds, timeout)
        status, headers, response = self._exchange(method, target, headers, body, CONTROL_RESPONSE_LIMIT, timeout=timeout)
        return self._json_response(status, headers, response, rejections=rejections)

    def _exchange(self, method, target, headers, body, limit, *, timeout=None):
        operation_timeout = self.timeout_seconds if timeout is None else timeout
        deadline = time.monotonic() + operation_timeout
        connection = http.client.HTTPSConnection(
            self.host, port=self.port, timeout=min(self.timeout_seconds, operation_timeout), context=self.context,
        )
        try:
            connection.connect()
            socket = connection.sock
            peer = socket.getpeercert(binary_form=True)
            if not peer or not hmac.compare_digest(hashlib.sha256(peer).hexdigest(), self.peer_sha256):
                raise RunnerUnavailable("Runner certificate does not match the configured peer.")
            socket.settimeout(self._remaining(deadline))
            if body is not None and not isinstance(body, bytes):
                body = self._bounded_chunks(socket, deadline, body)
            connection.request(method, target, headers=headers, body=body)
            socket.settimeout(self._remaining(deadline))
            with connection.getresponse() as response:
                result_headers = response.getheaders()
                expected = self._response_length(response.status, result_headers, limit)
                payload = bytearray()
                while len(payload) < expected:
                    socket.settimeout(self._remaining(deadline))
                    chunk = response.read1(min(TRANSFER_CHUNK_BYTES, expected - len(payload)))
                    if not chunk:
                        raise RunnerUnavailable("Runner response ended early.")
                    payload.extend(chunk)
                return response.status, result_headers, bytes(payload)
        except RunnerUnavailable:
            raise
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise RunnerUnavailable("Private app runner request failed.") from error
        finally:
            connection.close()

    def _response_length(self, status, headers, limit):
        length = self._header(headers, "content-length")
        if self._header(headers, "transfer-encoding") is not None:
            raise RunnerUnavailable("Runner transfer encoding is unsupported.")
        if status in (204, 304) and length in (None, "0"):
            return 0
        if length is None or len(length) > 19 or not length.isascii() or not length.isdecimal() or int(length) > limit:
            raise RunnerUnavailable("Runner response length is missing or exceeds the limit.")
        return int(length)

    @staticmethod
    def _remaining(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RunnerUnavailable("Private app runner request exceeded the deadline.")
        return remaining

    def _bounded_chunks(self, socket, deadline, chunks):
        for chunk in chunks:
            socket.settimeout(self._remaining(deadline))
            yield chunk

    @staticmethod
    def _file_chunks(source, size):
        remaining = size
        while remaining:
            chunk = source.read(min(TRANSFER_CHUNK_BYTES, remaining))
            if not chunk:
                raise RunnerUnavailable("Staged image ended before the declared size.")
            remaining -= len(chunk)
            yield chunk

    def _json_response(self, status, headers, response, *, rejections=None):
        content_type = self._header(headers, "content-type") or ""
        if content_type.partition(";")[0].strip().lower() != "application/json" or status != 200 and not rejections:
            raise RunnerUnavailable("Runner did not return a control receipt.")
        try:
            result = json.loads(response, object_pairs_hook=self._unique_json)
        except (UnicodeError, ValueError, RecursionError) as error:
            raise RunnerUnavailable("Invalid runner control receipt.") from error
        if type(result) is not dict:
            raise RunnerUnavailable("Invalid runner control receipt.")
        if status != 200:
            raise self._rejection(status, result, rejections)
        return result

    @staticmethod
    def _rejection(status, result, rejections):
        runner_code = result.get("error")
        code = rejections.get((status, runner_code)) if type(runner_code) is str else None
        if code is not None and result.keys() == {"error"}:
            error_type = (
                BuildRejectedBeforeImport if rejections is UPLOAD_REJECTIONS and runner_code in PREIMPORT_REJECTIONS
                else PublishError
            )
            return error_type(code, status)
        if code == "app_runtime_capacity":
            field = result.get("field")
            if field == "storage_mib" and result.keys() == {"error", "field"}:
                return PublishError(code, status, field=field)
            if result.keys() == {"error", "field", "actual", "limit"} and field in CAPACITY_FIELDS:
                actual, limit = result["actual"], result["limit"]
                if type(actual) is type(limit) is int and 0 < limit < actual <= MAX_CAPACITY_VALUE:
                    return PublishError(code, status, field=field, actual=actual, limit=limit)
        return RunnerUnavailable("Invalid or unrecognized runner control rejection.")

    @staticmethod
    def _unique_json(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("Duplicate JSON key.")
        return result

    @staticmethod
    def _header(headers, name):
        values = [value for key, value in headers if key.lower() == name]
        if len(values) > 1:
            raise RunnerUnavailable("Conflicting runner response headers.")
        return values[0] if values else None

    @staticmethod
    def _value(value):
        return value.isascii() and value.isprintable()

    def _bounded_header(self, value):
        return isinstance(value, str) and len(value) <= MAX_HEADER_VALUE_BYTES and self._value(value)
