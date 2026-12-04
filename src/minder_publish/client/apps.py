"""Private image application commands for a configured device."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from .api import IDENTIFIER, PublishClient
from .config import validate_base_url
from .errors import ClientError

APP_IDENTIFIER = re.compile(r"[a-f0-9]{32}")
APP_API = "apps/cli"
BLOCK_SIZE = 1024 * 1024
RESPONSE_LIMIT = 256 * 1024
MUTATION_RESPONSE_SECONDS = 300


def _invalid_response():
    return ClientError("invalid_response", "The instance returned invalid application data.", status=502)


def _valid_id(value):
    return isinstance(value, str) and APP_IDENTIFIER.fullmatch(value) is not None


def app_reference(value: str, base_url: str) -> tuple[str, bool]:
    if IDENTIFIER.fullmatch(value):
        return value, not _valid_id(value)
    try:
        url = urlsplit(value)
        path, separator, encoded_name = url.path.rpartition("/p/")
        name = unquote(encoded_name)
        origin = urlunsplit((url.scheme, url.netloc, path, "", ""))
        if (separator and IDENTIFIER.fullmatch(name) and url.username is None
                and all(character.isprintable() and not character.isspace() for character in value)
                and not any(character in value for character in "?#\\")
                and validate_base_url(origin) == base_url):
            return name, True
    except (ClientError, ValueError):
        pass
    raise ClientError(
        "invalid_app_id", "Use an application ID or a short application URL on the configured instance.",
        field="id",
    )


@contextmanager
def _image(path: Path, limit: int):
    with os.fdopen(os.open(path.expanduser(), os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise ClientError("invalid_app_image", "Choose a nonempty image archive file.", field="image")
        if info.st_size > limit:
            raise ClientError(
                "body_too_large", "The image exceeds this instance's upload limit.",
                status=413, actual=info.st_size, limit=limit, field="image",
            )

        def blocks():
            remaining = info.st_size
            while remaining:
                block = source.read(min(BLOCK_SIZE, remaining))
                if not block:
                    raise ClientError("app_image_changed", "The image archive changed during transfer.")
                remaining -= len(block)
                yield block
            updated = os.fstat(source.fileno())
            if (updated.st_size, updated.st_mtime_ns, updated.st_ctime_ns) != (
                info.st_size, info.st_mtime_ns, info.st_ctime_ns
            ):
                raise ClientError("app_image_changed", "The image archive changed during transfer.")

        digest = hashlib.sha256()
        for block in blocks():
            digest.update(block)
        source.seek(0)
        yield "sha256:" + digest.hexdigest(), info.st_size, blocks()


class AppClient:
    def __init__(self, client: PublishClient):
        self.client = client
        self.cabinet_url = client.base_url + "/apps"

    def _request(self, method, path, **kwargs):
        if method == "PUT" or path.endswith("/start"):
            timeout = self.client.http.timeout.as_dict()
            timeout["read"] = MUTATION_RESPONSE_SECONDS
            kwargs["timeout"] = httpx.Timeout(**timeout)
        try:
            result = self.client.request(method, f"{APP_API}/{path}", response_limit=RESPONSE_LIMIT, **kwargs)
        except ClientError as error:
            if (error.status == 404 and error.code in {"not_found", "http_error"}
                    or error.status == 303 and error.code == "http_error"):
                raise ClientError(
                    "app_hosting_unavailable", "This instance does not offer application hosting.", status=404,
                    action="Use an instance with Applications configured, or publish files and built sites here.",
                ) from None
            raise
        if not isinstance(result, dict):
            raise _invalid_response()
        return result

    @staticmethod
    def _app(result, app_id=None):
        if (not isinstance(result, dict) or not _valid_id(result.get("id"))
                or not _valid_id(result.get("version")) or not isinstance(result.get("state"), str)
                or (app_id is not None and result["id"] != app_id)):
            raise _invalid_response()
        return result

    def status(self, reference):
        target, by_name = app_reference(reference, self.client.base_url)
        params = {"by": "name"} if by_name else None
        result = self._request("GET", target, params=params)
        return self._app(result, None if by_name else target)

    @staticmethod
    def _upload_limit(result):
        limit = result.get("upload_limit")
        if type(limit) is not int or limit <= 0:
            raise _invalid_response()
        return limit

    def _stage(self, app_id, image, request_id, expected_version=None):
        digest, length, chunks = image
        headers = {
            "Content-Length": str(length),
            "Content-Type": "application/octet-stream",
            "X-Publish-Request-Id": request_id,
        }
        if expected_version is not None:
            headers["X-Publish-Expected-Version"] = expected_version
        receipt = self._request("PUT", f"{app_id}/images/{digest}", headers=headers, content=chunks)
        if not _valid_id(receipt.get("id")) or receipt.get("digest") != digest:
            raise _invalid_response()
        self._app(receipt.get("app"), app_id)
        return receipt

    def submit(self, path, intent, request_id):
        capabilities = self._request("GET", "capabilities")
        with _image(path, self._upload_limit(capabilities)) as image:
            draft = self._request("POST", "drafts", json=intent | {"request_id": request_id})
            app_id = draft.get("id")
            if not _valid_id(app_id):
                raise _invalid_response()
            return self._stage(app_id, image, request_id)

    @staticmethod
    def _matches(receipt, revision):
        return isinstance(revision, dict) and (
            revision.get("id"), revision.get("digest")
        ) == (receipt["id"], receipt["digest"])

    def update(self, initial, path, request_id, expected_version):
        app_id = initial["id"]
        if initial["state"] not in ("running", "replacing", "starting", "draining"):
            raise ClientError(
                "app_not_running", "The application must be running to apply an update.", status=409,
                action="Start it in the owner cabinet, then read the current version before updating.",
            )

        with _image(path, self._upload_limit(initial)) as image:
            receipt = self._stage(app_id, image, request_id, expected_version)

        current = receipt["app"]
        if current["state"] == "running" and self._matches(receipt, current.get("current")):
            return current
        if current["state"] != "running" or not self._matches(receipt, current.get("pending")):
            raise ClientError(
                "app_revision_pending", "The submitted revision is not ready to apply.", status=409,
                action="Check application status and review its current and pending releases before trying again.",
            )

        body = {
            "revision_id": receipt["id"], "digest": receipt["digest"], "expected_version": current["version"],
        }
        try:
            applied = self._app(self._request("POST", f"{app_id}/start", json=body), app_id)
        except ClientError as error:
            if error.code not in ("timeout", "transport_error", "invalid_response") and error.status != 409 and error.status < 500:
                raise
            try:
                observed = self._app(self.status(app_id), app_id)
            except ClientError:
                raise error from None
            if observed["state"] == "running" and self._matches(receipt, observed.get("current")):
                return observed
            raise
        if applied["state"] != "running" or not self._matches(receipt, applied.get("current")):
            raise ClientError("app_update_incomplete", "The instance has not confirmed the submitted revision is running.", status=409)
        return applied


def register_commands(command):
    apps = command("app", "submit and update hosted applications")
    apps.set_defaults(connected_command=run_command)
    app_commands = apps.add_subparsers(dest="app_command", required=True)

    def app_command(name, help):
        child = app_commands.add_parser(name, help=help)
        child.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        child.add_argument("--instance", default=argparse.SUPPRESS)
        return child

    submit = app_command("submit", "submit a first image for owner review and start")
    submit.set_defaults(text_result="cabinet_url")
    submit.add_argument("image", type=Path, help="image archive produced by docker save")
    submit.add_argument("--name", required=True, help="application name in the owner cabinet")
    for resource in ("cpu-millis", "memory-mib", "storage-mib"):
        submit.add_argument("--" + resource, type=int, help="override the server resource default")
    status = app_command("status", "inspect an application's current and pending revisions")
    status.add_argument("id", help="application ID or same-instance short URL")
    app_update = app_command("update", "stage and apply an update to a running application")
    app_update.add_argument("id", help="application ID or same-instance short URL")
    app_update.add_argument("image", type=Path, help="image archive produced by docker save")
    app_update.add_argument("--expected-version", help="application version from status or a previous update attempt")
    app_update.add_argument("--yes", action="store_true", help="confirm applying the submitted update")
    for operation in (submit, app_update):
        operation.add_argument("--request-id", help="32 lowercase hex characters; reuse to recover the same operation")


def run_command(args, client):
    apps = AppClient(client)
    if args.app_command == "status":
        return apps.status(args.id)
    if args.app_command == "update" and not args.yes:
        raise ClientError("app_update_confirmation_required", "Confirm the application update with --yes.")
    request_id = args.request_id if args.request_id is not None else secrets.token_hex(16)
    if not APP_IDENTIFIER.fullmatch(request_id):
        raise ClientError("invalid_app_request_id", "Use 32 lowercase hexadecimal characters.", field="request_id")
    recovery = f"For the same operation, retry with --request-id {request_id}."
    if args.app_command == "update":
        if args.expected_version is not None and not APP_IDENTIFIER.fullmatch(args.expected_version):
            raise ClientError("invalid_app_version", "Use the version returned by application status.", field="expected_version")
        initial = apps.status(args.id)
        expected_version = args.expected_version or initial["version"]
        recovery = (
            f"For the same operation, use application ID {initial['id']} "
            f"with --request-id {request_id} --expected-version {expected_version}."
        )
        print(f"Application {initial['id']} version {expected_version}", file=sys.stderr)
    print(f"Application request ID {request_id}", file=sys.stderr)
    try:
        if args.app_command == "submit":
            resources = ("cpu_millis", "memory_mib", "storage_mib")
            intent = {"name": args.name} | {
                resource: getattr(args, resource) for resource in resources
                if getattr(args, resource) is not None
            }
            result = apps.submit(args.image, intent, request_id)
            if not args.json:
                print("Review and start in the owner cabinet", file=sys.stderr)
            return result | {"cabinet_url": apps.cabinet_url, "request_id": request_id}
        return apps.update(initial, args.image, request_id, expected_version) | {"request_id": request_id}
    except ClientError as error:
        if error.status >= 500 or error.code in ("timeout", "transport_error", "app_update_incomplete"):
            error.action = " ".join(filter(None, (error.action, recovery)))
        raise
