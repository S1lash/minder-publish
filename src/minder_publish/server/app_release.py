"""Owner release approval and scoped CLI access to the private app runner."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from minder_publish.errors import PublishError

from .app_browser import AppBrowserGateway, valid_app_domain
from .app_deployments import IDENTIFIER, IMAGE_DIGEST
from .app_runner_client import CAPACITY_FIELDS, AppRunnerClient, BuildRejectedBeforeImport, RunnerUnavailable
from .app_runtime import AppRuntime
from .http import fields, json_body, success
from .publication_links import UNCHANGED, stable_url

DELEGATION_MAX_SECONDS = 30 * 86400


def application_usage(applications, capacity):
    return {
        "runner_available": capacity is not None,
        "capacity": {"applications": applications} | (capacity if capacity is not None else {
            name: {"used": None, "limit": None} for name in CAPACITY_FIELDS
        }),
    }


class AppRelease:
    def __init__(self, config, drafts):
        settings = json.loads(config.app_runner_config.read_text(encoding="utf-8"))
        keys = {"url", "ca_file", "cert_file", "key_file", "peer_sha256", "app_domain", "staging_dir"}
        if not isinstance(settings, dict) or set(settings) - {"app_origin_mode"} != keys or not all(
            isinstance(value, str) and value for value in settings.values()
        ):
            raise ValueError("The private runner configuration does not match its contract")
        self.staging = Path(settings["staging_dir"])
        info = self.staging.lstat()
        if (not self.staging.is_absolute() or self.staging.resolve() != self.staging
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700 or self.staging.is_relative_to(config.data_dir)
                or config.data_dir.is_relative_to(self.staging)
                or not (config.testing or self.staging.is_mount())):
            raise ValueError("The upload directory must be private and separate from Publish data")
        self.domain = settings["app_domain"]
        self.origin_mode = settings.get("app_origin_mode")
        self.config = config
        self.drafts = drafts
        self.transport = drafts.policy["transport"]
        self.upload_slots = threading.BoundedSemaphore(1)
        self.runner = AppRunnerClient(
            settings["url"], ca_file=settings["ca_file"], cert_file=settings["cert_file"],
            key_file=settings["key_file"], peer_sha256=settings["peer_sha256"], **self.transport,
        )
        self.runtime = AppRuntime(drafts.deployments, self.runner, gateway_probe=self.probe)

    def probe(self, ticket):
        status, _, _ = self.runner.request(ticket, "GET", "/healthz", None, b"")
        return 200 <= status < 300

    def open_url(self, app_id):
        return f"{self.config.base_url}/__mp/apps/{app_id}/open"

    def reconcile(self):
        self.drafts.expire_unstaged_builds()
        for app_id in self.drafts.removals.pending_ids():
            if self.finish_deletion(app_id) is None:
                break
        self.runtime.reconcile()

    def finish_deletion(self, app_id):
        # Use the same lease as admission and stage. The reference check stays
        # valid until the runner replies or its intake serializes a later upload.
        if not self.upload_slots.acquire(blocking=False):
            return None
        try:
            cleanup = self.drafts.removals.cleanup(app_id)
            if cleanup is None:
                return True
            fence, digests = cleanup
            try:
                self.runtime.delete(fence, digests)
            except PublishError as error:
                logging.getLogger("minder_publish.lifecycle").warning(
                    '{"log_schema_version":"1.0.0","event":"application_removal_pending","code":"%s"}',
                    error.code,
                )
                return None if error.code in {"app_runner_unavailable", "app_upload_busy"} else False
            self.drafts.removals.complete(fence)
            return True
        finally:
            self.upload_slots.release()

    def describe(self, item, *, connection=None):
        link = self.drafts.links.lookup_app(item["id"], connection=connection)
        return item | {
            "open_url": self.open_url(item["id"]),
            "short_url": stable_url(self.config.base_url, link["name"]) if link else None,
            "link": link,
        }

    def configure_browser(self, app, auth):
        if (not valid_app_domain(self.domain, self.config.control_host, self.origin_mode)
                or urlsplit(self.config.base_url).scheme != "https"):
            raise ValueError("Application origins require a separate HTTPS site")
        app.add_middleware(
            AppBrowserGateway, domain=self.domain, control_origin=self.config.control_origin,
            auth=auth, respond=self.runtime.request, route=self.runtime.route,
            has_route=self.drafts.deployments.route, access=self.drafts.links,
            profile=self.origin_mode, record_opening=self.drafts.statistics.record,
            owner_auto_open=app.state.core.owner_auto_open,
        )

    def register(self, app, require_owner, require_live_owner):
        def require_application_owner(request):
            require_owner(request)
            if app.state.app_drafts is None:
                raise PublishError("app_catalog_unavailable", 503)
            return lambda connection: require_live_owner(request, connection)

        def require_cli(request):
            principal = request.state.principal
            if not principal or principal.kind != "device" or principal.scope != "materials:manage":
                raise PublishError("app_device_required", 403)
            if app.state.app_drafts is None:
                raise PublishError("app_catalog_unavailable", 503)

            def authorize(connection):
                if not self.drafts.device_active(connection, principal.id):
                    raise PublishError("authentication_required", 401)
                return principal.id

            return authorize

        async def command(fn, *args, **kwargs):
            try:
                return await run_in_threadpool(fn, *args, **kwargs)
            except RunnerUnavailable:
                raise PublishError("app_runner_unavailable", 503) from None

        @app.get("/api/v1/apps")
        async def applications(request: Request):
            authorize = require_application_owner(request)

            def catalog():
                with self.drafts.repository.connect() as connection:
                    authorize(connection)
                    expected = self.drafts.deployments.running_tickets(connection=connection)
                capacity, running = self.runtime.observe(expected)
                # A promotion must appear in exactly one section of the same response.
                with self.drafts.repository.connect() as connection:
                    authorize(connection)
                    items = self.drafts.deployments.catalog(connection=connection)
                    current = self.drafts.deployments.running_tickets(connection=connection)
                    for item in items:
                        item.update(self.drafts.metadata(connection, item["id"]))
                        item["name"] = item["title"]
                        if item["state"] == "running" and (running is None or current.get(item["id"]) not in running):
                            item["runtime_unverified"] = True
                    reservations = self.drafts.catalog(connection=connection)["items"]
                    deletions = self.drafts.removals.pending(connection)
                    usage = application_usage(self.drafts.catalog_capacity(connection=connection), capacity)
                    totals = self.drafts.statistics.totals([item["id"] for item in items], connection=connection)
                    return {
                        "items": [
                            self.describe(item, connection=connection) | {"openings": totals[item["id"]]}
                            for item in items
                        ],
                        "drafts": reservations,
                        "deletions": deletions,
                        "usage": usage,
                    }

            return success(request, {
                **await command(catalog),
                "cli_devices": await command(self.drafts.cli_devices),
                "catalog_limit": self.drafts.policy["catalog_limit"],
                "upload_limit": self.transport["upload_limit"],
                "resources": {
                    "defaults": self.drafts.policy["default_resources"],
                    "minimums": self.drafts.policy["minimum_resources"],
                    "maximums": self.drafts.policy["maximum_resources"],
                    "minimum_volume_mib": self.drafts.policy["minimum_volume_mib"],
                },
            })

        @app.get("/api/v1/apps/{app_id}/metadata")
        async def application_metadata(app_id: str, request: Request):
            authorize = require_application_owner(request)
            return success(request, await command(self.drafts.read_metadata, app_id, authorize))

        @app.patch("/api/v1/apps/{app_id}/metadata")
        async def update_application_metadata(app_id: str, request: Request):
            authorize = require_application_owner(request)
            value = await json_body(request)
            return success(request, await command(self.drafts.update_metadata, app_id, value, authorize))

        @app.get("/api/v1/apps/{app_id}/statistics")
        async def application_statistics(app_id: str, request: Request, days: int = 30):
            authorize = require_application_owner(request)
            result = await command(self.drafts.statistics.read, app_id, days, authorize=authorize)
            return success(request, result)

        @app.patch("/api/v1/apps/{app_id}/statistics")
        async def update_application_statistics(app_id: str, request: Request):
            authorize = require_application_owner(request)
            result = await command(self.drafts.statistics.update, app_id, await json_body(request), authorize)
            return success(request, result)

        @app.delete("/api/v1/apps/{app_id}/statistics")
        async def clear_application_statistics(app_id: str, request: Request):
            require_application_owner(request)
            await command(
                self.drafts.statistics.clear, app_id,
                lambda connection: app.state.auth.require_recent_auth(
                    request.cookies.get(self.config.owner_cookie), connection=connection,
                ),
            )
            return success(request, {"cleared": True})

        @app.put("/api/v1/apps/intake/{device_id}")
        async def enable_intake(device_id: str, request: Request):
            authorize = require_application_owner(request)
            fields(await json_body(request), set())
            return success(request, await command(self.drafts.set_intake, device_id, True, authorize))

        @app.delete("/api/v1/apps/intake/{device_id}")
        async def disable_intake(device_id: str, request: Request):
            authorize = require_application_owner(request)
            return success(request, await command(self.drafts.set_intake, device_id, False, authorize))

        @app.get("/api/v1/apps/cli/capabilities")
        async def cli_capabilities(request: Request):
            if request.query_params.get("by") == "name":
                return await cli_status("capabilities", request)
            authorize = require_cli(request)
            def limits():
                with self.drafts.repository.connect() as database:
                    authorize(database)
                return {
                    "upload_limit": self.transport["upload_limit"],
                    "platform": "linux/amd64",
                    "cabinet_url": self.config.base_url + "/apps",
                }

            return success(request, await command(limits))

        @app.post("/api/v1/apps/cli/drafts")
        async def cli_draft(request: Request):
            authorize = require_cli(request)
            result, created = await command(self.drafts.plan, await json_body(request), authorize)
            return success(request, result, status=201 if created else 200)

        @app.get("/api/v1/apps/cli/{identifier}")
        async def cli_status(identifier: str, request: Request):
            authorize = require_cli(request)

            def status():
                if request.query_params.get("by") == "name" or not IDENTIFIER.fullmatch(identifier):
                    link = self.drafts.links.lookup(identifier)
                    if not link or link["retired"]:
                        raise PublishError("app_not_found", 404)
                    app_id = link["id"]
                else:
                    app_id = identifier
                return cli_view(self.drafts.deployments.cli_item(app_id, authorize))

            return success(request, await command(status))

        def cli_view(item):
            view = self.describe(item)
            keys = ("id", "name", "state", "version", "current", "pending", "resources",
                    "short_url", "delegate_until", "last_failure")
            return {key: view[key] for key in keys} | {
                "upload_limit": self.transport["upload_limit"],
                "cabinet_url": self.config.base_url + "/apps",
            }

        @app.patch("/api/v1/apps/{app_id}/link")
        async def configure_app_link(app_id: str, request: Request):
            authorize = require_application_owner(request)
            patch = await json_body(request)
            result = await command(self.drafts.links.configure, app_id, patch, authorize)
            return success(request, result)

        @app.get("/api/v1/apps/{app_id}/address")
        async def app_address(app_id: str, request: Request):
            authorize = require_application_owner(request)
            return success(request, await command(self.drafts.links.address, app_id, authorize))

        @app.patch("/api/v1/apps/{app_id}/address")
        async def rename_app_address(app_id: str, request: Request):
            authorize = require_application_owner(request)
            keys = {"name", "keep_previous", "expected_name"}
            value = fields(await json_body(request), keys | {"preview_mode"}, keys)
            result = await command(
                self.drafts.links.rename, app_id, value["name"], value["keep_previous"], value["expected_name"],
                authorize, preview_mode=value.get("preview_mode", UNCHANGED),
            )
            return success(request, result)

        @app.patch("/api/v1/apps/{app_id}/address/{name}")
        async def edit_app_alias(app_id: str, name: str, request: Request):
            authorize = require_application_owner(request)
            keys = {"preview_mode"}
            value = fields(await json_body(request), keys, keys)
            result = await command(self.drafts.links.set_alias_preview, app_id, name, value["preview_mode"], authorize)
            return success(request, result)

        @app.delete("/api/v1/apps/{app_id}/address/{name}")
        async def disable_app_alias(app_id: str, name: str, request: Request):
            authorize = require_application_owner(request)
            if await request.body():
                raise PublishError("unexpected_body", 400)
            return success(request, await command(self.drafts.links.disable_alias, app_id, name, authorize))

        @app.put("/api/v1/apps/{app_id}/images/{digest}")
        async def stage_app(app_id: str, digest: str, request: Request):
            return await upload(app_id, digest, request, require_application_owner(request))

        @app.put("/api/v1/apps/cli/{app_id}/images/{digest}")
        async def cli_stage(app_id: str, digest: str, request: Request):
            return await upload(app_id, digest, request, require_cli(request), cli=True)

        async def upload(app_id, digest, request, authorize, *, cli=False):
            key = request.headers.get("x-publish-request-id", "")
            base = request.headers.get("x-publish-expected-version")
            if (not IDENTIFIER.fullmatch(app_id) or not IDENTIFIER.fullmatch(key)
                    or not IMAGE_DIGEST.fullmatch(digest) or base is not None and not IDENTIFIER.fullmatch(base)):
                raise PublishError("invalid_app_request", 400)
            if request.headers.get("content-type") != "application/octet-stream":
                raise PublishError("invalid_content_type", 415)
            preflight = self.drafts.deployments.authorize_stage
            await command(preflight, app_id, key, digest, authorize, expected_version=base)
            if not self.upload_slots.acquire(blocking=False):
                raise PublishError("app_upload_busy", 429)
            try:
                with tempfile.NamedTemporaryFile(dir=self.staging) as package:
                    size = await self.receive(request, package, digest)
                    await command(package.flush)
                    claimed = await command(preflight, app_id, key, digest, authorize, expected_version=base, claim=True)
                    try:
                        await command(self.runner.upload, digest, Path(package.name), size=size)
                    except BuildRejectedBeforeImport:
                        if claimed:
                            await command(self.drafts.deployments.release_build_claim, app_id, digest)
                        raise
                    receipt, created = await command(
                        self.drafts.deployments.stage, app_id, key, digest, authorize, expected_version=base,
                    )
                    if await command(self.drafts.links.lookup_app, app_id) is None:
                        if cli:
                            await command(self.drafts.links.ensure_initial, app_id, key, authorize)
                        else:
                            await command(self.drafts.links.configure, app_id, {}, authorize)
                    current = await command(self.drafts.deployments.get, app_id)
                    if current["state"] == "draining":
                        current = await command(self.runtime.cleanup, app_id)
            finally:
                self.upload_slots.release()
            describe = cli_view if cli else self.describe
            return success(request, receipt | {"app": await command(describe, current)}, status=201 if created else 200)

        @app.post("/api/v1/apps/{app_id}/start")
        async def start_app(app_id: str, request: Request):
            return await start(app_id, request, require_application_owner(request))

        @app.post("/api/v1/apps/cli/{app_id}/start")
        async def cli_start(app_id: str, request: Request):
            return await start(app_id, request, require_cli(request), cli=True)

        async def start(app_id, request, authorize, *, cli=False):
            keys = {"revision_id", "digest", "expected_version"}
            value = fields(await json_body(request), keys if cli else keys | {"allow_updates_until"}, keys)
            if not all(isinstance(value[key], str) for key in keys):
                raise PublishError("invalid_app_request", 400)
            until = value.get("allow_updates_until")
            if until is not None and (
                type(until) is not int or not int(self.drafts.clock()) < until <= int(self.drafts.clock()) + DELEGATION_MAX_SECONDS
            ):
                raise PublishError("invalid_app_grant_expiry", 400)
            await command(self.runtime.start, app_id, value["revision_id"], value["digest"], authorize,
                          expected_version=value["expected_version"], allow_updates_until=until)
            if cli:
                return success(request, cli_view(await command(self.drafts.deployments.cli_item, app_id, authorize)))
            return success(request, await command(self.describe, await command(self.drafts.deployments.get, app_id)))

        @app.post("/api/v1/apps/{app_id}/delegation/revoke")
        async def revoke_app_delegation(app_id: str, request: Request):
            authorize = require_application_owner(request)
            await command(self.runtime.revoke, app_id, authorize)
            return success(request, await command(self.describe, await command(self.drafts.deployments.get, app_id)))

        @app.post("/api/v1/apps/{app_id}/stop")
        async def stop_app(app_id: str, request: Request):
            authorize = require_application_owner(request)
            await command(self.runtime.stop, app_id, authorize)
            return success(request, await command(self.describe, await command(self.drafts.deployments.get, app_id)))

        @app.delete("/api/v1/apps/{app_id}")
        async def delete_app(app_id: str, request: Request):
            authorize = require_application_owner(request)
            version = request.headers.get("x-publish-expected-version", "")
            if not IDENTIFIER.fullmatch(app_id) or not IDENTIFIER.fullmatch(version):
                raise PublishError("invalid_app_request", 400)
            if await request.body():
                raise PublishError("unexpected_body", 400)
            pending = await command(self.drafts.removals.begin, app_id, version, authorize)
            finished = not pending or await command(self.finish_deletion, app_id)
            return success(request, {"id": app_id, "status": "deleted" if finished else "deleting"},
                           status=200 if finished else 202)

    async def receive(self, request, package, digest):
        raw = request.headers.get("content-length", "")
        if not raw.isascii() or not raw.isdigit() or len(raw) > 10:
            raise PublishError("invalid_content_length", 400)
        maximum = self.transport["upload_limit"]
        limit = int(raw)
        if not 0 < limit <= maximum:
            raise PublishError("body_too_large", 413, limit=maximum)
        consumed = 0
        checksum = hashlib.sha256()
        async for block in request.stream():
            consumed += len(block)
            if consumed > limit:
                raise PublishError("invalid_content_length", 400)
            checksum.update(block)
            await run_in_threadpool(package.write, block)
        if consumed != limit:
            raise PublishError("invalid_content_length", 400)
        if "sha256:" + checksum.hexdigest() != digest:
            raise PublishError("app_build_rejected", 422)
        return consumed
