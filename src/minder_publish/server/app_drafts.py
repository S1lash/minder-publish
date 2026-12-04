"""Durable owner drafts for the private application control plane."""

from __future__ import annotations

import secrets
import time

from minder_publish.errors import PublishError

from .app_deployments import AppDeployments, IDENTIFIER, RESOURCE_FIELDS
from .app_links import AppLinks
from .app_removal import AppRemovals, enqueue_unstaged_builds, initialize_claims, initialize_removals
from .app_statistics import AppStatistics
from .config import policy_section
from .core import validate_metadata_text
from .http import fields


SCHEMA_VERSION = 1
CLI_INTAKE_SECONDS = 3600
CLI_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS app_cli_intake (
        device_id TEXT NOT NULL PRIMARY KEY,
        expires_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS app_cli_draft (
        app_id TEXT NOT NULL PRIMARY KEY REFERENCES app_draft(id) ON DELETE CASCADE,
        device_id TEXT NOT NULL
    )""",
)
SCHEMA = (
    """CREATE TABLE app_draft_schema_version (
        id INTEGER PRIMARY KEY CHECK(id=1),
        version INTEGER NOT NULL
    )""",
    """CREATE TABLE app_draft (
        id TEXT PRIMARY KEY NOT NULL,
        request_id TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        cpu_millis INTEGER NOT NULL CHECK(cpu_millis>0),
        memory_mib INTEGER NOT NULL CHECK(memory_mib>0),
        storage_mib INTEGER NOT NULL CHECK(storage_mib>=0),
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        cancelled_at INTEGER
    )""",
)
METADATA_SCHEMA = """CREATE TABLE IF NOT EXISTS app_metadata (
    app_id TEXT NOT NULL PRIMARY KEY REFERENCES app_deployment(app_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version>0)
)"""


class AppDrafts:
    """Reserve the catalog entry in the same transaction as a live owner check."""

    def __init__(self, repository, *, clock=time.time, connection_active=None, auth=None, core=None):
        self.repository = repository
        self.core = core
        self.clock = clock
        self.policy = policy_section("app_hosting")
        self.links = AppLinks(repository, auth=auth, core=core, clock=clock)
        self.removals = AppRemovals(repository)
        self.statistics = AppStatistics(repository, auth, clock=clock, core=core, links=self.links)
        self.deployments = AppDeployments(
            repository,
            history_limit=self.policy["revision_history_limit"],
            clock=clock,
            connection_active=connection_active or self.device_active,
            first_stage_allowed=self.intake_owns_draft,
            on_promote=self.statistics.promote,
        )

    def initialize(self):
        with self.repository.connect(immediate=True) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND "
                    "name IN ('app_draft_schema_version','app_draft')"
                )
            }
            if not tables:
                for statement in SCHEMA:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO app_draft_schema_version VALUES(1,?)", (SCHEMA_VERSION,)
                )
            elif tables != {"app_draft_schema_version", "app_draft"} or [
                tuple(row)
                for row in connection.execute("SELECT id,version FROM app_draft_schema_version")
            ] != [(1, SCHEMA_VERSION)]:
                raise PublishError("unsupported_app_draft_schema", 503)
            for statement in CLI_SCHEMA:
                connection.execute(statement)
            self.deployments.initialize(connection)
            initialize_removals(connection)
            initialize_claims(connection)
            connection.execute(METADATA_SCHEMA)
            self.links.initialize(connection)
            self.statistics.initialize(connection)

    @staticmethod
    def metadata(connection, app_id):
        row = connection.execute(
            """SELECT coalesce(metadata.title,draft.name) AS title,
                      coalesce(metadata.description,'') AS description,
                      coalesce(metadata.version,0) AS metadata_version
               FROM app_deployment AS app
               JOIN app_draft AS draft ON draft.id=app.app_id
               LEFT JOIN app_metadata AS metadata ON metadata.app_id=app.app_id
               WHERE app.app_id=?""",
            (app_id,),
        ).fetchone()
        if row is None:
            raise PublishError("app_not_found", 404)
        return dict(row)

    def read_metadata(self, app_id, authorize):
        with self.repository.connect() as connection:
            authorize(connection)
            return self.metadata(connection, app_id)

    def update_metadata(self, app_id, patch, authorize):
        keys = {"title", "description", "expected_version"}
        fields(patch, keys, keys)
        title, description, expected = (patch[key] for key in ("title", "description", "expected_version"))
        if type(expected) is not int or expected < 0:
            raise PublishError("invalid_app_metadata_version", 400, field="expected_version")
        with self.repository.connect(immediate=True) as connection:
            authorize(connection)
            current = self.metadata(connection, app_id)
            limits = self.core._settings(connection)["limits"] if self.core else policy_section("limits")
            title = title.strip() if isinstance(title, str) else title
            validate_metadata_text(title, "title", limits["title_characters"])
            validate_metadata_text(description, "description", limits["summary_characters"])
            if not title or any(character in title for character in "\r\n\x00"):
                raise PublishError("invalid_text", 400, field="title")
            if "\x00" in description:
                raise PublishError("invalid_text", 400, field="description")
            if (title, description) == (current["title"], current["description"]):
                return current
            if current["metadata_version"] != expected:
                raise PublishError("app_metadata_changed", 409)
            version = expected + 1
            connection.execute(
                """INSERT INTO app_metadata(app_id,title,description,version) VALUES (?,?,?,?)
                   ON CONFLICT(app_id) DO UPDATE SET
                     title=excluded.title,description=excluded.description,version=excluded.version""",
                (app_id, title, description, version),
            )
            return {"title": title, "description": description, "metadata_version": version}

    @staticmethod
    def device_active(connection, device_id):
        return connection.execute(
            "SELECT 1 FROM auth_devices WHERE id=? AND revoked_at IS NULL AND scope='materials:manage'",
            (device_id,),
        ).fetchone() is not None

    @staticmethod
    def draft_device(connection, app_id):
        row = connection.execute("SELECT device_id FROM app_cli_draft WHERE app_id=?", (app_id,)).fetchone()
        return row["device_id"] if row else None

    def intake_active(self, connection, device_id, instant):
        return self.device_active(connection, device_id) and connection.execute(
            "SELECT 1 FROM app_cli_intake WHERE device_id=? AND expires_at>?", (device_id, instant),
        ).fetchone() is not None

    def intake_owns_draft(self, connection, app_id, device_id, instant):
        return self.intake_active(connection, device_id, instant) and self.draft_device(connection, app_id) == device_id

    def cli_devices(self):
        with self.repository.connect() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT d.id,d.name,i.expires_at AS intake_until
                   FROM auth_devices d LEFT JOIN app_cli_intake i
                   ON i.device_id=d.id AND i.expires_at>?
                   WHERE d.scope='materials:manage' AND d.revoked_at IS NULL
                   ORDER BY d.created_at DESC,d.id""", (int(self.clock()),),
            )]

    def set_intake(self, device_id, enable, authorize):
        with self.repository.connect(immediate=True) as connection:
            authorize(connection)
            if not self.device_active(connection, device_id):
                raise PublishError("app_connection_inactive", 404)
            expiry = int(self.clock()) + CLI_INTAKE_SECONDS if enable else None
            if enable:
                connection.execute(
                    """INSERT INTO app_cli_intake VALUES (?,?)
                       ON CONFLICT(device_id) DO UPDATE SET expires_at=excluded.expires_at""",
                    (device_id, expiry),
                )
            else:
                connection.execute("DELETE FROM app_cli_intake WHERE device_id=?", (device_id,))
            return {"id": device_id, "intake_until": expiry}

    def plan(self, intent, authorize):
        fields(intent, {"request_id", "name", *RESOURCE_FIELDS}, {"request_id", "name"})
        request_id, name = intent["request_id"], intent["name"]
        if not isinstance(request_id, str) or not IDENTIFIER.fullmatch(request_id):
            raise PublishError("invalid_app_request_id", 400, field="request_id")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 100 or not name.isprintable():
            raise PublishError("invalid_app_name", 400, field="name")
        name = name.strip()
        resources = tuple(self._resource(intent, key) for key in RESOURCE_FIELDS)
        with self.repository.connect(immediate=True) as connection:
            actor = authorize(connection)
            instant = int(self.clock())
            if actor is not None and not self.intake_active(connection, actor, instant):
                raise PublishError("app_intake_not_granted", 403, "Allow app drafts for this device token in Connection first.")
            self._prune(connection, instant)
            if connection.execute("SELECT 1 FROM app_removal WHERE request_id=?", (request_id,)).fetchone():
                raise PublishError("app_not_found", 404)
            previous = connection.execute(
                """SELECT draft.*, app.app_id IS NOT NULL AS promoted
                   FROM app_draft AS draft LEFT JOIN app_deployment AS app ON app.app_id=draft.id
                   WHERE draft.request_id=?""", (request_id,)
            ).fetchone()
            if previous:
                if self.draft_device(connection, previous["id"]) != actor or (
                    previous["name"], *(previous[key] for key in RESOURCE_FIELDS)
                ) != (
                    name, *resources
                ):
                    raise PublishError("app_request_conflict", 409, field="request_id")
                return self._value(previous, instant), False
            if self._catalog_count(connection, instant) >= self.policy["catalog_limit"]:
                raise PublishError("app_catalog_full", 409, limit=self.policy["catalog_limit"])
            total = connection.execute("SELECT count(*) FROM app_draft").fetchone()[0]
            if total >= self.policy["draft_history_limit"]:
                raise PublishError("app_draft_history_full", 429)
            identifier = secrets.token_hex(16)
            connection.execute(
                """INSERT INTO app_draft(id,request_id,name,cpu_millis,memory_mib,storage_mib,created_at,expires_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (identifier, request_id, name, *resources, instant, instant + self.policy["draft_ttl_seconds"]),
            )
            if actor is not None:
                connection.execute("INSERT INTO app_cli_draft VALUES (?,?)", (identifier, actor))
            row = connection.execute(
                "SELECT *, 0 AS promoted FROM app_draft WHERE id=?", (identifier,)
            ).fetchone()
            return self._value(row, instant), True

    @staticmethod
    def _catalog_count(connection, instant):
        return connection.execute(
            """SELECT
               (SELECT count(*) FROM app_draft AS draft
                LEFT JOIN app_deployment AS app ON app.app_id=draft.id
                WHERE app.app_id IS NOT NULL OR (draft.cancelled_at IS NULL AND draft.expires_at>?))
               + (SELECT count(*) FROM app_removal WHERE pending_title IS NOT NULL)""",
            (instant,),
        ).fetchone()[0]

    def catalog_capacity(self, *, connection=None):
        if connection is None:
            with self.repository.connect() as database:
                return self.catalog_capacity(connection=database)
        used = self._catalog_count(connection, int(self.clock()))
        return {"used": used, "limit": self.policy["catalog_limit"]}

    def catalog(self, *, connection=None):
        if connection is None:
            with self.repository.connect() as database:
                return self.catalog(connection=database)
        instant = int(self.clock())
        rows = connection.execute(
            """SELECT *, 0 AS promoted FROM app_draft WHERE cancelled_at IS NULL AND expires_at>?
               AND NOT EXISTS (SELECT 1 FROM app_deployment WHERE app_id=app_draft.id)
               ORDER BY created_at DESC,id DESC""",
            (instant,),
        ).fetchall()
        return {
            "items": [self._value(row, instant) for row in rows],
            "catalog_limit": self.policy["catalog_limit"],
            "runner_status": "unavailable",
        }

    def cancel(self, identifier, authorize):
        with self.repository.connect(immediate=True) as connection:
            authorize(connection)
            if connection.execute("SELECT 1 FROM app_deployment WHERE app_id=?", (identifier,)).fetchone():
                raise PublishError("app_draft_promoted", 409)
            instant = int(self.clock())
            connection.execute(
                """UPDATE app_draft SET cancelled_at=?
                   WHERE id=? AND cancelled_at IS NULL AND expires_at>?""",
                (instant, identifier, instant),
            )
            row = connection.execute(
                "SELECT *, 0 AS promoted FROM app_draft WHERE id=?", (identifier,)
            ).fetchone()
            if row is None:
                raise PublishError("app_draft_not_found", 404)
            enqueue_unstaged_builds(connection, row)
            return self._value(row, instant)

    def expire_unstaged_builds(self):
        with self.repository.connect(immediate=True) as connection:
            self._prune(connection, int(self.clock()))

    def _prune(self, connection, instant):
        for draft in connection.execute(
            """SELECT id,request_id,name FROM app_draft WHERE expires_at<=?
               AND NOT EXISTS (SELECT 1 FROM app_deployment WHERE app_id=app_draft.id)
               AND EXISTS (SELECT 1 FROM app_build_claim WHERE app_id=app_draft.id)""",
            (instant,),
        ).fetchall():
            enqueue_unstaged_builds(connection, draft)
        connection.execute(
            """DELETE FROM app_draft WHERE expires_at<=?
               AND NOT EXISTS (SELECT 1 FROM app_deployment WHERE app_id=app_draft.id)""",
            (instant - self.policy["draft_replay_seconds"],),
        )

    def _resource(self, intent, key):
        value = intent.get(key, self.policy["default_resources"][key])
        minimum, maximum = self.policy["minimum_resources"][key], self.policy["maximum_resources"][key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise PublishError("invalid_app_resource", 400, field=key, limit=maximum)
        if key == "storage_mib" and 0 < value < self.policy["minimum_volume_mib"]:
            volume_minimum = self.policy["minimum_volume_mib"]
            raise PublishError(
                "invalid_app_resource", 400,
                f"Choose zero storage or at least {volume_minimum} MiB for a persistent volume.",
                field=key, actual=value,
            )
        return value

    @staticmethod
    def _value(row, instant):
        if row["promoted"]:
            state = "promoted"
        elif row["cancelled_at"] is not None:
            state = "cancelled"
        elif row["expires_at"] <= instant:
            state = "expired"
        else:
            state = "draft"
        return {
            "id": row["id"],
            "name": row["name"],
            "state": state,
            "resources": {key: row[key] for key in RESOURCE_FIELDS},
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }
