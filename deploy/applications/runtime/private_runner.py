"""Private mTLS service for the dedicated Publish application executor."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import signal
import sqlite3
import socket
import ssl
import stat
import tarfile
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from runner import ARCHIVE_METADATA_LIMIT, IMAGE_ID, AppNotReady, Runner, RunnerError, _archive_members, _archive_metadata, _unique_json, docker
from volume_pool import APP_ID, MIB, VolumeCapacityError, VolumeError, VolumePool, mount_details

FENCE_KEYS = ("app_id", "controller", "generation", "token")
TICKET_KEYS = (*FENCE_KEYS, "revision_id", "digest")
PROFILE_KEYS = ("memory_mib", "cpu_millis", "storage_mib")
RELAY_HEADERS = {
    "controller": "X-Publish-Controller", "generation": "X-Publish-Generation",
    "token": "X-Publish-Token", "revision_id": "X-Publish-Revision", "digest": "X-Publish-Digest",
}
RELAY_MARKER = "X-Publish-Relayed"
RELAY_ROUTE = re.compile(r"/v1/apps/([a-f0-9]{32})/http(/.*)", re.ASCII)
SHA256_HEX = re.compile(r"[a-f0-9]{64}")
DECIMAL = re.compile(r"0|[1-9][0-9]{0,18}", re.ASCII)
MAX_GENERATION = 2**63 - 1
MAX_BODY = MIB
MAX_JSON = 16 * 1024
MAX_DELETE_JSON = 24 * 1024
MAX_DELETE_DIGESTS = 256
MAX_TARGET = 8192
CONNECTIONS = 32
BODY_SECONDS = 45
UPLOAD_SECONDS = 180
RELAY_SECONDS = 10
IMAGE_ROUTE = "/v1/images/"
LAYER_BYTES = 1024 * MIB
LAYER_ENTRIES = 131_072
ENGINE_INODES = 512


class Rejected(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code

    def result(self):
        return {"error": self.code}


class CapacityRejected(Rejected):
    def __init__(self, field, *, actual=None, limit=None):
        super().__init__(507, "runtime_capacity")
        self.field = field
        self.actual = actual
        self.limit = limit

    def result(self):
        data = super().result() | {"field": self.field}
        if self.actual is not None:
            data.update(actual=self.actual, limit=self.limit)
        return data


@dataclass(frozen=True)
class Fence:
    app_id: str
    controller: str
    generation: int
    token: str

    @classmethod
    def parse(cls, value):
        if (any(not isinstance(value[key], str) or not APP_ID.fullmatch(value[key])
                for key in ("app_id", "controller", "token"))
                or type(value["generation"]) is not int or not 1 <= value["generation"] <= MAX_GENERATION):
            raise Rejected(400, "invalid_fence")
        return cls(**{key: value[key] for key in FENCE_KEYS})


@dataclass(frozen=True)
class Ticket:
    fence: Fence
    revision_id: str
    digest: str

    @classmethod
    def parse(cls, value):
        fence = Fence.parse(value)
        if (not isinstance(value["revision_id"], str) or not APP_ID.fullmatch(value["revision_id"])
                or not isinstance(value["digest"], str) or not IMAGE_ID.fullmatch(value["digest"])):
            raise Rejected(400, "invalid_ticket")
        return cls(fence, value["revision_id"], value["digest"])

    def receipt(self):
        return {**asdict(self.fence), "revision_id": self.revision_id, "digest": self.digest, "ready": True}


@dataclass(frozen=True)
class Profile:
    memory_mib: int
    cpu_millis: int
    storage_mib: int

    @classmethod
    def parse(cls, value):
        profile = cls(*(value[key] for key in PROFILE_KEYS))
        if (any(type(getattr(profile, key)) is not int for key in PROFILE_KEYS)
                or not 16 <= profile.memory_mib <= 1024 or not 10 <= profile.cpu_millis <= 500
                or profile.storage_mib != 0 and not 24 <= profile.storage_mib <= 1024):
            raise Rejected(400, "invalid_profile")
        return profile


class RunnerState:
    """Durable receipts and fences. In-memory targets expire with this process."""

    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS image (
                    digest TEXT PRIMARY KEY, size INTEGER NOT NULL, image TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS image_candidate (
                    digest TEXT NOT NULL, image TEXT NOT NULL, PRIMARY KEY(digest,image)
                );
                CREATE TABLE IF NOT EXISTS workload (
                    app_id TEXT PRIMARY KEY, controller TEXT NOT NULL, generation INTEGER NOT NULL,
                    token TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('starting','running','stopping','stopped')),
                    revision_id TEXT, digest TEXT, memory_mib INTEGER NOT NULL,
                    cpu_millis INTEGER NOT NULL, storage_mib INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS retired_controller (
                    app_id TEXT NOT NULL, controller TEXT NOT NULL, PRIMARY KEY(app_id, controller)
                );
                CREATE TABLE IF NOT EXISTS app_deletion (
                    app_id TEXT PRIMARY KEY, controller TEXT NOT NULL, generation INTEGER NOT NULL,
                    token TEXT NOT NULL, completed INTEGER NOT NULL CHECK(completed IN (0,1))
                );
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def workload(db, app_id):
        return db.execute("SELECT * FROM workload WHERE app_id=?", (app_id,)).fetchone()

    @staticmethod
    def deletion(db, app_id):
        return db.execute("SELECT * FROM app_deletion WHERE app_id=?", (app_id,)).fetchone()

    @staticmethod
    def retired(db, fence):
        return db.execute("SELECT 1 FROM retired_controller WHERE app_id=? AND controller=?",
                          (fence.app_id, fence.controller)).fetchone() is not None

    @staticmethod
    def reservations(db):
        return db.execute(
            "SELECT * FROM workload WHERE phase <> 'stopped' ORDER BY app_id"
        ).fetchall()

    @staticmethod
    def matches(row, fence):
        return row is not None and all(row[key] == getattr(fence, key) for key in FENCE_KEYS)

    @staticmethod
    def store(db, fence, phase, ticket=None, profile=None):
        resources = (0, 0, 0) if profile is None else tuple(getattr(profile, key) for key in PROFILE_KEYS)
        db.execute("""INSERT OR REPLACE INTO workload VALUES (?,?,?,?,?,?,?,?,?,?)""", (
            fence.app_id, fence.controller, fence.generation, fence.token, phase,
            ticket.revision_id if ticket else None, ticket.digest if ticket else None, *resources,
        ))

    @staticmethod
    def store_deletion(db, fence, completed):
        db.execute(
            """INSERT INTO app_deletion VALUES (?,?,?,?,?)
               ON CONFLICT(app_id) DO UPDATE SET controller=excluded.controller,
               generation=excluded.generation,token=excluded.token,completed=excluded.completed""",
            (fence.app_id, fence.controller, fence.generation, fence.token, completed),
        )


class Sandbox:
    """The operator-owned bridge between an approved profile and its Systrap process."""

    def __init__(self, runner, volumes):
        self.runner = runner
        self.volumes = volumes

    def start(self, app_id, image, profile):
        if profile.storage_mib:
            mount = self.volumes.attach(app_id, profile.storage_mib)
            name = self.runner._name(app_id, "data")
            docker("volume", "create", *self.runner._labels(app_id),
                   "--opt", "type=none", "--opt", "o=bind", "--opt", f"device={mount}", name)
            options = json.loads(docker("volume", "inspect", "--format", "{{json .Options}}", name))
            if name not in self.runner._owned_names("volume") or options != {
                "type": "none", "o": "bind", "device": str(mount),
            }:
                raise RunnerError("Cannot confirm the dedicated data mount")
        return self.runner.start(
            app_id, image, profile.memory_mib, profile.cpu_millis, bool(profile.storage_mib),
            volume_nocopy=True,
        )

    def stop(self, app_id, storage_mib):
        self.runner.stop(app_id)
        if storage_mib:
            name = self.runner._name(app_id, "data")
            if name in self.runner._owned_names("volume"):
                docker("volume", "rm", name)
            self.volumes.detach(app_id)

    def purge(self, app_id):
        # A stopped workload may retain a detached volume and no longer report its profile.
        self.stop(app_id, True)
        self.volumes.purge(app_id)
        self.runner.forget_logs(app_id)

    def recover(self, workloads):
        self.runner.cleanup()
        for row in workloads:
            if row["storage_mib"]:
                self.volumes.detach(row["app_id"])

    def import_image(self, path, *, before_load):
        return self.runner.import_image(path, before_load=before_load)

    def verify_image(self, image):
        return self.runner._verify_image(image, allow_missing=True)

    def remove_image(self, image):
        self.runner.remove_image(image)


class BoundedTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # tarfile buffers extension records before returning the corresponding member.
        extensions = (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK,
                      tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE)
        if self.type == tarfile.GNUTYPE_SPARSE or self.type in extensions and self.size > ARCHIVE_METADATA_LIMIT:
            raise Rejected(422, "invalid_archive_metadata")
        return super()._proc_member(archive)


class Intake:
    """Admit one raw OCI-compatible archive into a fixed staging reservation."""

    def __init__(self, root, engine, max_image_bytes, reserve_bytes, check_mounts):
        self.root = root
        self.engine = engine
        self.max_image_bytes = max_image_bytes
        self.reserve_bytes = reserve_bytes
        self.check_mounts = check_mounts
        self.busy = threading.Lock()

    @contextmanager
    def exclusive(self):
        if not self.busy.acquire(blocking=False):
            raise Rejected(429, "image_intake_busy")
        try:
            yield
        finally:
            self.busy.release()

    @contextmanager
    def stage(self, length):
        if not 0 < length <= self.max_image_bytes:
            raise Rejected(413, "image_size_limit")
        with self.exclusive():
            self.check_mounts()
            disk = os.statvfs(self.root)
            if disk.f_bavail * disk.f_frsize < length + self.reserve_bytes or disk.f_favail < 8:
                raise Rejected(507, "staging_capacity")
            with tempfile.NamedTemporaryFile(prefix="incoming-", suffix=".tar", dir=self.root) as file:
                if hasattr(os, "posix_fallocate"):
                    os.posix_fallocate(file.fileno(), 0, length)
                yield file

    def verify(self, path):
        self.check_mounts()
        disk = os.statvfs(self.engine)
        available = disk.f_bavail * disk.f_frsize - self.reserve_bytes - Path(path).stat().st_size
        allowance = EngineAllowance(min(LAYER_BYTES, available), min(LAYER_ENTRIES, disk.f_favail - ENGINE_INODES))
        if allowance.bytes <= 0 or allowance.entries <= 0:
            raise Rejected(507, "engine_capacity")
        try:
            with tarfile.open(path, "r:", tarinfo=BoundedTarInfo) as archive:
                members = _archive_members(archive)
                if not all(name in members for name in ("oci-layout", "index.json", "manifest.json")):
                    raise Rejected(422, "oci_image_required")
                manifest = json.loads(_archive_metadata(archive, members, "manifest.json"), object_pairs_hook=_unique_json)
                if not isinstance(manifest, list) or len(manifest) != 1 or not isinstance(manifest[0]["Layers"], list):
                    raise Rejected(422, "single_oci_image_required")
                layers = manifest[0]["Layers"]
                for name in layers:
                    member = members[name]
                    if not member.isfile():
                        raise Rejected(422, "invalid_layer")
                    with archive.extractfile(member) as raw:
                        if raw.peek(4).startswith(b"\x1f\x8b"):
                            with gzip.GzipFile(fileobj=raw) as layer:
                                allowance.consume(layer)
                        else:
                            allowance.consume(raw)
        except (OSError, EOFError, tarfile.TarError, RunnerError, TypeError, ValueError, KeyError) as error:
            raise Rejected(422, "invalid_image_archive") from error


class EngineAllowance:
    """Account for expanded archive data and worst-case per-entry block overhead."""

    def __init__(self, bytes_available, entries):
        self.bytes = bytes_available
        self.entries = entries

    def consume(self, source):
        def read(length):
            chunk = source.read(min(length, self.bytes + 1))
            self.bytes -= len(chunk)
            if self.bytes < 0:
                raise Rejected(507, "engine_capacity")
            return chunk

        class LayerReader:
            def read(self, length):
                return read(length)

        with tarfile.open(fileobj=LayerReader(), mode="r|", tarinfo=BoundedTarInfo) as layer:
            for entry in layer:
                if entry.issparse():
                    raise Rejected(422, "sparse_layer_entry")
                self.entries -= 1
                self.bytes -= 4096
                if self.entries < 0 or self.bytes < 0:
                    raise Rejected(507, "engine_capacity")
        while read(64 * 1024):
            pass


class PrivateRunner:
    def __init__(self, state, sandbox, intake, *, slots, memory_mib, cpu_millis, max_apps, max_images):
        self.state = state
        self.sandbox = sandbox
        self.intake = intake
        self.slots, self.memory_mib, self.cpu_millis = slots, memory_mib, cpu_millis
        self.max_apps, self.max_images = max_apps, max_images
        self.transitions = threading.Lock()
        self.routes_lock = threading.Lock()
        self.routes = {}
        self.fence_all()

    def fence_all(self):
        with self.routes_lock:
            self.routes.clear()
        with self.state.connect() as db:
            workloads = db.execute("SELECT * FROM workload WHERE phase <> 'stopped'").fetchall()
        self.sandbox.recover(workloads)
        with self.state.connect() as db:
            db.execute("UPDATE workload SET phase='stopped',memory_mib=0,cpu_millis=0,storage_mib=0")

    def upload(self, digest, length, chunks):
        with self.intake.stage(length) as archive:
            with self.state.connect() as db:
                previous = db.execute("SELECT * FROM image WHERE digest=?", (digest,)).fetchone()
                digests = {row[0] for row in db.execute("SELECT digest FROM image UNION SELECT digest FROM image_candidate")}
            if previous is not None and previous["size"] != length:
                raise Rejected(409, "image_size_conflict")
            if digest not in digests and len(digests) >= self.max_images:
                raise Rejected(507, "image_catalog_capacity")
            actual = hashlib.sha256()
            received = 0
            for chunk in chunks:
                received += len(chunk)
                if received > length:
                    raise Rejected(400, "image_size_mismatch")
                archive.write(chunk)
                actual.update(chunk)
            if received != length or not hmac.compare_digest("sha256:" + actual.hexdigest(), digest):
                raise Rejected(422, "image_digest_mismatch")
            archive.flush()
            if previous is not None and self.sandbox.verify_image(previous["image"]):
                return dict(previous)
            self.intake.verify(archive.name)

            def remember(candidates, existing):
                # A verified archive may leave metadata behind if the engine fails or the runner restarts.
                with self.state.connect() as db:
                    managed = {row[0] for row in db.execute("SELECT image FROM image UNION SELECT image FROM image_candidate")}
                    owned = candidates - (existing - managed)
                    db.executemany("INSERT OR IGNORE INTO image_candidate VALUES (?,?)",
                                   ((digest, image) for image in sorted(owned)))

            try:
                image = self.sandbox.import_image(archive.name, before_load=remember)
            except RunnerError as error:
                raise Rejected(422, "image_import_failed") from error
            if not isinstance(image, str) or not IMAGE_ID.fullmatch(image):
                raise Rejected(503, "invalid_executor_receipt")
            if previous is not None and previous["image"] != image:
                raise Rejected(409, "image_identity_conflict")
            with self.state.connect() as db:
                db.execute("INSERT OR IGNORE INTO image VALUES (?,?,?)", (digest, length, image))
                db.execute("DELETE FROM image_candidate WHERE digest=? AND image=?", (digest, image))
            return {"digest": digest, "size": length, "image": image}

    @staticmethod
    def _runtime_usage(workloads):
        return {
            "slots": len(workloads),
            "memory_mib": sum(row["memory_mib"] for row in workloads),
            "cpu_millis": sum(row["cpu_millis"] for row in workloads),
        }

    def _runtime_limits(self):
        return {"slots": self.slots, "memory_mib": self.memory_mib, "cpu_millis": self.cpu_millis}

    def capacity(self):
        return self.runtime_state()["capacity"]

    def runtime_state(self):
        with self.sandbox.volumes.reservations() as allocated, self.state.connect() as db:
            workloads = self.state.reservations(db)
        usage = self._runtime_usage(workloads)
        for row in workloads:
            app_id = row["app_id"]
            allocated[app_id] = max(allocated.get(app_id, 0), row["storage_mib"] * MIB)
        usage["storage_mib"] = (sum(allocated.values()) + MIB - 1) // MIB
        limits = self._runtime_limits() | {"storage_mib": self.sandbox.volumes.budget // MIB}
        return {
            "capacity": {name: {"used": used, "limit": limits[name]} for name, used in usage.items()},
            "running": [{key: row[key] for key in TICKET_KEYS} for row in workloads if row["phase"] == "running"],
        }

    def _reserve_app(self, db, row):
        if row is None and db.execute("SELECT count(*) FROM workload").fetchone()[0] >= self.max_apps:
            raise Rejected(507, "app_catalog_capacity")

    def stop(self, fence):
        with self.transitions:
            with self.state.connect() as db:
                if self.state.deletion(db, fence.app_id) is not None:
                    raise Rejected(409, "app_deleted")
                row = self.state.workload(db, fence.app_id)
                self._reserve_app(db, row)
                if row is not None and fence.generation <= row["generation"]:
                    if not self.state.matches(row, fence) or row["phase"] not in ("stopping", "stopped"):
                        raise Rejected(409, "stale_fence")
                    if row["phase"] == "stopped":
                        return {**asdict(fence), "stopped": True}
                if self.state.retired(db, fence):
                    raise Rejected(409, "retired_controller")
                profile = Profile(*(row[key] for key in PROFILE_KEYS)) if row is not None else Profile(0, 0, 0)
                if row is not None and row["controller"] != fence.controller:
                    db.execute("INSERT INTO retired_controller VALUES (?,?)", (fence.app_id, row["controller"]))
                with self.routes_lock:
                    self.routes.pop(fence.app_id, None)
                self.state.store(db, fence, "stopping", profile=profile)
            try:
                self.sandbox.stop(fence.app_id, profile.storage_mib)
            except (RunnerError, VolumeError) as error:
                raise Rejected(503, "app_stop_failed") from error
            with self.state.connect() as db:
                self.state.store(db, fence, "stopped")
            return {**asdict(fence), "stopped": True}

    def start(self, ticket, profile):
        fence = ticket.fence
        with self.transitions:
            with self.state.connect() as db:
                if self.state.deletion(db, fence.app_id) is not None:
                    raise Rejected(409, "app_deleted")
                row = self.state.workload(db, fence.app_id)
                self._reserve_app(db, row)
                retry = (self.state.matches(row, fence) and row["phase"] == "running"
                         and row["revision_id"] == ticket.revision_id and row["digest"] == ticket.digest
                         and all(row[key] == getattr(profile, key) for key in PROFILE_KEYS))
                if retry:
                    return self.health(ticket)
                if row is not None and (row["phase"] != "stopped" or row["controller"] != fence.controller
                                        or fence.generation <= row["generation"]):
                    raise Rejected(409, "stale_fence")
                image = db.execute("SELECT image FROM image WHERE digest=?", (ticket.digest,)).fetchone()
                if image is None:
                    raise Rejected(409, "image_unavailable")
                usage = self._runtime_usage(self.state.reservations(db))
                requested = {"slots": 1, "memory_mib": profile.memory_mib, "cpu_millis": profile.cpu_millis}
                for field, limit in self._runtime_limits().items():
                    actual = usage[field] + requested[field]
                    if actual > limit:
                        raise CapacityRejected(field, actual=actual, limit=limit)
                self.state.store(db, fence, "starting", ticket, profile)
            try:
                target = self.sandbox.start(fence.app_id, image[0], profile)
            except VolumeCapacityError as error:
                raise CapacityRejected("storage_mib", actual=error.actual, limit=error.limit) from error
            except AppNotReady as error:
                raise Rejected(503, "app_unready") from error
            except (RunnerError, VolumeError) as error:
                raise Rejected(503, "app_start_failed") from error
            address = urlsplit(target)
            if (address.scheme != "http" or address.hostname != "127.0.0.1" or address.port is None
                    or address.netloc != f"127.0.0.1:{address.port}" or address.path or address.query or address.fragment):
                raise Rejected(503, "invalid_executor_target")
            with self.state.connect() as db:
                self.state.store(db, fence, "running", ticket, profile)
            with self.routes_lock:
                self.routes[fence.app_id] = (ticket, address.port)
            return ticket.receipt()

    def _begin_delete(self, fence):
        with self.state.connect() as db:
            deletion = self.state.deletion(db, fence.app_id)
            if self.state.matches(deletion, fence):
                return bool(deletion["completed"])
            workload = self.state.workload(db, fence.app_id)
            latest = deletion if deletion is not None else workload
            if latest is not None and fence.generation <= latest["generation"]:
                raise Rejected(409, "stale_fence")
            if self.state.retired(db, fence):
                raise Rejected(409, "retired_controller")
            if latest is not None and latest["controller"] != fence.controller:
                db.execute("INSERT OR IGNORE INTO retired_controller VALUES (?,?)", (fence.app_id, latest["controller"]))
            completed = deletion is not None and bool(deletion["completed"])
            self.state.store_deletion(db, fence, completed)
            with self.routes_lock:
                self.routes.pop(fence.app_id, None)
            if workload is not None and workload["phase"] != "stopped":
                profile = Profile(*(workload[key] for key in PROFILE_KEYS))
                self.state.store(db, fence, "stopping", profile=profile)
            return completed

    def _remove_images(self, digests):
        with self.state.connect() as db:
            images = list(db.execute("SELECT digest,image FROM image UNION SELECT digest,image FROM image_candidate"))
            if any(row["digest"] in digests for row in self.state.reservations(db)):
                raise Rejected(503, "app_delete_failed")
            retained = {image for digest, image in images if digest not in digests}
            removable = {image for digest, image in images if digest in digests} - retained
        for image in sorted(removable):
            self.sandbox.remove_image(image)
        with self.state.connect() as db:
            selected = [(digest,) for digest in sorted(digests)]
            db.executemany("DELETE FROM image WHERE digest=?", selected)
            db.executemany("DELETE FROM image_candidate WHERE digest=?", selected)

    def delete(self, fence, digests):
        """Advance a terminal fence and reclaim only the supplied, unreferenced artifacts."""
        receipt = {**asdict(fence), "deleted": True}
        # Hold the intake lease across state checks and GC, including uploads whose replies were lost.
        with self.intake.exclusive(), self.transitions:
            if self._begin_delete(fence):
                return receipt
            try:
                self.sandbox.purge(fence.app_id)
                with self.state.connect() as db:
                    db.execute("DELETE FROM workload WHERE app_id=?", (fence.app_id,))
                self._remove_images(digests)
            except (RunnerError, VolumeError, OSError) as error:
                raise Rejected(503, "app_delete_failed") from error
            with self.state.connect() as db:
                self.state.store_deletion(db, fence, True)
            return receipt

    def _route(self, ticket):
        with self.routes_lock:
            current = self.routes.get(ticket.fence.app_id)
            if current is None or current[0] != ticket:
                raise Rejected(409, "stale_route")
            return current[1]

    def health(self, ticket):
        status, _, _ = self.relay(ticket, "GET", "/healthz", None, None)
        if status != 200:
            raise Rejected(503, "app_unready")
        return ticket.receipt()

    def relay(self, ticket, method, target, body, content_type):
        port = self._route(ticket)
        headers = {"Connection": "close"}
        if content_type is not None:
            headers["Content-Type"] = content_type
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=RELAY_SECONDS)) as connection:
                connection.request(method, target, body, headers)
                with connection.getresponse() as response:
                    payload = response.read(MAX_BODY + 1)
                    status = response.status
                    if response.length and len(payload) <= MAX_BODY:
                        raise Rejected(502, "truncated_app_response")
                    forwarded = {name: value for name in ("Content-Type", "Location")
                                 if (value := response.getheader(name)) is not None
                                 and 0 < len(value) <= MAX_TARGET and all(32 <= ord(char) <= 126 for char in value)}
        except (OSError, http.client.HTTPException) as error:
            raise Rejected(503, "app_unavailable") from error
        if len(payload) > MAX_BODY or not 200 <= status <= 599:
            raise Rejected(502, "app_response_limit")
        self._route(ticket)
        return status, forwarded, payload


class RunnerHandler(BaseHTTPRequestHandler):
    server_version = "PublishRunner"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _header(self, name, *, required=False, maximum=MAX_TARGET):
        values = self.headers.get_all(name, [])
        if not values and not required:
            return None
        if (len(values) != 1 or not 0 < len(values[0]) <= maximum
                or any(not 32 <= ord(character) <= 126 for character in values[0])):
            raise Rejected(400, "invalid_header")
        return values[0]

    def _length(self, maximum, *, required=False):
        value = self._header("Content-Length", required=required, maximum=19)
        if value is None:
            return 0
        if not DECIMAL.fullmatch(value):
            raise Rejected(400, "invalid_length")
        length = int(value)
        if length > maximum:
            raise Rejected(413, "request_size_limit")
        return length

    def _chunks(self, length, *, maximum_seconds=BODY_SECONDS):
        deadline = time.monotonic() + maximum_seconds
        while length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Rejected(408, "request_timeout")
            self.connection.settimeout(remaining)
            try:
                chunk = self.rfile.read1(min(length, 64 * 1024))
            except TimeoutError as error:
                raise Rejected(408, "request_timeout") from error
            if not chunk:
                raise Rejected(400, "truncated_request")
            length -= len(chunk)
            yield chunk
        self.connection.settimeout(RELAY_SECONDS)

    def _json(self, fields, *, limit=MAX_JSON):
        if self._header("Content-Type", required=True) != "application/json":
            raise Rejected(415, "json_required")

        def unique(pairs):
            value = dict(pairs)
            if len(value) != len(pairs):
                raise ValueError("Repeated JSON key")
            return value

        try:
            value = json.loads(b"".join(self._chunks(self._length(limit, required=True))),
                               object_pairs_hook=unique)
        except (ValueError, RecursionError) as error:
            raise Rejected(400, "invalid_json") from error
        if not isinstance(value, dict) or set(value) != set(fields):
            raise Rejected(400, "invalid_fields")
        return value

    def _reply(self, status, headers, payload):
        self._response_started = True
        self.send_response(status)
        self.send_header("Connection", "close")
        if status != 204:
            self.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _json_reply(self, status, data):
        self._reply(status, {"Content-Type": "application/json"}, json.dumps(data).encode("ascii"))

    def _relay_ticket(self, app_id):
        values = {key: self._header(name, required=True, maximum=71) for key, name in RELAY_HEADERS.items()}
        if not DECIMAL.fullmatch(values["generation"]):
            raise Rejected(400, "invalid_generation")
        return Ticket.parse({**values, "app_id": app_id, "generation": int(values["generation"])})

    def _dispatch(self):
        if (self.request_version != "HTTP/1.1" or "Transfer-Encoding" in self.headers
                or "Expect" in self.headers or self.requestline.split()[1] != self.path
                or len(self.path) > MAX_TARGET + 64):
            raise Rejected(400, "invalid_request")
        self._header("Host", required=True, maximum=255)
        runner = self.server.runner
        if self.command == "GET" and self.path == "/v1/ready":
            self._length(0)
            return self._json_reply(200, {"ready": True})
        if self.command == "GET" and self.path == "/v1/capacity":
            self._length(0)
            return self._json_reply(200, runner.capacity())
        if self.command == "GET" and self.path == "/v1/runtime-state":
            self._length(0)
            return self._json_reply(200, runner.runtime_state())
        if self.command == "PUT" and self.path.startswith(IMAGE_ROUTE):
            digest = self.path.removeprefix(IMAGE_ROUTE)
            if not IMAGE_ID.fullmatch(digest):
                raise Rejected(400, "invalid_digest")
            if self._header("Content-Type", required=True) != "application/octet-stream":
                raise Rejected(415, "image_archive_required")
            length = self._length(runner.intake.max_image_bytes, required=True)
            return self._json_reply(200, runner.upload(digest, length, self._chunks(length, maximum_seconds=UPLOAD_SECONDS)))
        if self.command == "POST" and self.path == "/v1/stop":
            return self._json_reply(200, runner.stop(Fence.parse(self._json(FENCE_KEYS))))
        if self.command == "POST" and self.path == "/v1/delete":
            data = self._json((*FENCE_KEYS, "unreferenced_digests"), limit=MAX_DELETE_JSON)
            fence = Fence.parse(data)
            digests = data["unreferenced_digests"]
            if (not isinstance(digests, list) or len(digests) > MAX_DELETE_DIGESTS
                    or any(not isinstance(digest, str) or not IMAGE_ID.fullmatch(digest) for digest in digests)
                    or len(digests) != len(set(digests))):
                raise Rejected(400, "invalid_digests")
            return self._json_reply(200, runner.delete(fence, set(digests)))
        if self.command == "POST" and self.path == "/v1/start":
            data = self._json((*TICKET_KEYS, *PROFILE_KEYS))
            return self._json_reply(200, runner.start(Ticket.parse(data), Profile.parse(data)))
        if self.command == "POST" and self.path == "/v1/health":
            return self._json_reply(200, runner.health(Ticket.parse(self._json(TICKET_KEYS))))
        if self.command in ("GET", "POST") and (match := RELAY_ROUTE.fullmatch(self.path)):
            app_id, target = match.groups()
            if (len(target) > MAX_TARGET or target.startswith("//") or "#" in target
                    or any(not 33 <= ord(character) <= 126 for character in target)):
                raise Rejected(400, "invalid_origin_form_target")
            ticket = self._relay_ticket(app_id)
            runner._route(ticket)
            if self.command == "POST":
                body = b"".join(self._chunks(self._length(MAX_BODY, required=True)))
            else:
                self._length(0)
                body = None
            status, headers, payload = runner.relay(ticket, self.command, target, body, self._header("Content-Type"))
            return self._reply(status, {**headers, RELAY_MARKER: "1"}, payload)
        raise Rejected(404, "route_not_found")

    def _request(self):
        self.close_connection = True
        self._response_started = False
        try:
            self._dispatch()
        except Rejected as error:
            self._json_reply(error.status, error.result())
        except (OSError, sqlite3.Error, RunnerError, VolumeError):
            if not self._response_started:
                self._json_reply(503, {"error": "runner_unavailable"})

    do_GET = do_POST = do_PUT = _request


class PrivateHTTPServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, runner, context, client_sha256):
        self.runner = runner
        self.context = context
        self.client_sha256 = bytes.fromhex(client_sha256)
        if len(self.client_sha256) != hashlib.sha256().digest_size:
            raise ValueError("Expected a SHA-256 fingerprint of the client leaf certificate")
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.connections = threading.BoundedSemaphore(CONNECTIONS)
        super().__init__(address, RunnerHandler)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(RELAY_SECONDS)
            with self.context.wrap_socket(request, server_side=True) as connection:
                peer = connection.getpeercert(binary_form=True)
                if peer is not None and hmac.compare_digest(hashlib.sha256(peer).digest(), self.client_sha256):
                    self.finish_request(connection, client_address)
        except OSError:
            pass
        finally:
            request.close()
            self.connections.release()


def tls_context(certificate, key, client_ca):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(client_ca))
    context.load_cert_chain(certificate, key)
    return context


def private_address(value):
    address = ipaddress.ip_address(value)
    private_networks = tuple(map(ipaddress.ip_network, (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7",
    )))
    if not address.is_loopback and not any(address in network for network in private_networks):
        raise ValueError("Bind the runner to a private or loopback interface")
    return str(address)


def dedicated_filesystems(staging, engine, data):
    root_device = Path("/").stat().st_dev
    devices = {root_device}
    paths = (staging, engine, data)
    for path in paths:
        if not path.is_absolute() or path.resolve() != path:
            raise ValueError("Runner filesystems must be absolute mountpoints without symlinks")
        mount = mount_details(path)
        info = path.stat()
        if (not mount or mount["fstype"] != "ext4" or "rw" not in mount["options"].split(",")
                or not mount["source"].startswith("/dev/") or "[" in mount["source"] or info.st_dev in devices
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("Use distinct dedicated writable ext4 mounts with mode 0700")
        devices.add(info.st_dev)


@contextmanager
def exclusive_instance(directory):
    if not directory.is_absolute() or directory.resolve() != directory:
        raise ValueError("State directory must be absolute and may not be a symlink")
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("State directory must be private and owned by the executor")
    fd = os.open(directory / "instance.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--client-sha256", required=True)
    for flag in ("certificate", "private-key", "client-ca", "state-dir", "staging-root", "engine-root",
                 "data-root", "relay-binary", "docker-socket"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag, default in (("slots", 4), ("memory-mib", 3072), ("cpu-millis", 2000), ("max-apps", 10),
                          ("max-images", 24), ("max-image-mib", 256), ("reserve-mib", 128), ("data-mib", 4096)):
        parser.add_argument("--" + flag, type=int, default=default)
    options = parser.parse_args()
    if (not SHA256_HEX.fullmatch(options.client_sha256) or not 1 <= options.port <= 65535
            or not 1 <= options.slots <= options.max_apps <= 64 or not 1 <= options.max_images <= 128
            or not 16 <= options.memory_mib <= 3072 or not 10 <= options.cpu_millis <= 2000
            or not 1 <= options.max_image_mib <= 256 or min(options.reserve_mib, options.data_mib) < 24):
        parser.error("Invalid runner admission limit, port or certificate fingerprint")
    try:
        address = private_address(options.listen)
        context = tls_context(options.certificate, options.private_key, options.client_ca)
        if (not options.docker_socket.is_absolute() or options.docker_socket.resolve() != options.docker_socket
                or not options.docker_socket.is_socket()):
            raise ValueError("A dedicated local Docker Unix socket is required")
        os.environ.pop("DOCKER_CONTEXT", None)
        os.environ["DOCKER_HOST"] = f"unix://{options.docker_socket}"
        os.environ["PUBLISH_RUNNER_DOCKER_RUNTIME"] = "runsc"
        os.environ["PUBLISH_RUNNER_RELAY_BINARY"] = str(options.relay_binary)
        os.environ["PUBLISH_RUNNER_RELAY_TRANSPORT"] = "persistent"

        def check_mounts():
            dedicated_filesystems(options.staging_root, options.engine_root, options.data_root)

        check_mounts()
        if not Path(docker("info", "--format", "{{.DockerRootDir}}")).is_relative_to(options.engine_root):
            raise ValueError("Docker storage must live under the dedicated engine root")
        if "runsc" not in json.loads(docker("info", "--format", "{{json .Runtimes}}")):
            raise ValueError("The dedicated daemon requires the operator-configured Systrap runtime")
        with exclusive_instance(options.engine_root), exclusive_instance(options.state_dir):
            state = RunnerState(options.state_dir / "runner.db")
            volumes = VolumePool(options.data_root, budget_mib=options.data_mib, reserve_mib=options.reserve_mib)
            sandbox = Sandbox(Runner("publish-private-runner"), volumes)
            intake = Intake(options.staging_root, options.engine_root, options.max_image_mib * MIB,
                            options.reserve_mib * MIB, check_mounts)
            runner = PrivateRunner(state, sandbox, intake, slots=options.slots, memory_mib=options.memory_mib,
                                   cpu_millis=options.cpu_millis, max_apps=options.max_apps, max_images=options.max_images)
            try:
                with PrivateHTTPServer((address, options.port), runner, context, options.client_sha256) as server:
                    def shutdown(*args):
                        threading.Thread(target=server.shutdown).start()

                    signal.signal(signal.SIGTERM, shutdown)
                    signal.signal(signal.SIGINT, shutdown)
                    server.serve_forever()
            finally:
                runner.fence_all()
    except (OSError, ValueError, sqlite3.Error, RunnerError, VolumeError) as error:
        parser.exit(1, f"Runner startup failed: {error}\n")


if __name__ == "__main__":
    main()
