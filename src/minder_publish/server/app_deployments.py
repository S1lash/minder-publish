"""Optional app catalog and runner fences stored in the Publish control database."""

from __future__ import annotations

import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass

from minder_publish.errors import PublishError


IDENTIFIER = re.compile(r"[a-f0-9]{32}")
IMAGE_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
RESOURCE_FIELDS = ("cpu_millis", "memory_mib", "storage_mib")
SCHEMA_VERSION = 1
SCHEMA = {
    "app_deployment_schema_version": """CREATE TABLE app_deployment_schema_version (
        id INTEGER PRIMARY KEY CHECK(id=1),
        version INTEGER NOT NULL,
        controller TEXT NOT NULL
    )""",
    "app_deployment": """CREATE TABLE app_deployment (
        app_id TEXT PRIMARY KEY NOT NULL REFERENCES app_draft(id),
        state TEXT NOT NULL CHECK(state IN ('stopped','starting','running','replacing','draining')),
        version TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(generation>=0),
        fence TEXT NOT NULL,
        current_revision TEXT,
        pending_revision TEXT,
        launch_revision TEXT,
        launching_connection TEXT,
        delegate TEXT,
        delegate_until INTEGER,
        CHECK((delegate IS NULL) = (delegate_until IS NULL)),
        CHECK((state IN ('starting','replacing')) = (launch_revision IS NOT NULL)),
        CHECK(state <> 'running' OR current_revision IS NOT NULL),
        FOREIGN KEY(app_id,current_revision) REFERENCES app_deployment_revision(app_id,id),
        FOREIGN KEY(app_id,pending_revision) REFERENCES app_deployment_revision(app_id,id),
        FOREIGN KEY(app_id,launch_revision) REFERENCES app_deployment_revision(app_id,id)
    )""",
    "app_deployment_revision": """CREATE TABLE app_deployment_revision (
        app_id TEXT NOT NULL REFERENCES app_deployment(app_id),
        id TEXT NOT NULL,
        digest TEXT NOT NULL,
        request_id TEXT NOT NULL,
        request_actor TEXT NOT NULL,
        submitted_by TEXT,
        staged_at INTEGER NOT NULL,
        applied_at INTEGER,
        PRIMARY KEY(app_id,id),
        UNIQUE(app_id,request_actor,request_id)
    )""",
}


@dataclass(frozen=True)
class RunnerFence:
    """The runner retires older controllers and rejects lower generations."""

    app_id: str
    controller: str
    generation: int
    token: str


@dataclass(frozen=True)
class LaunchTicket(RunnerFence):
    revision_id: str
    digest: str


class AppDeployments:
    """The gateway and runner use the same fenced revision identity.

    Authorizers run in the transaction. They return None for a live owner or
    the stable ID of a live, app-authorized connection, and raise on denial.
    The connection resolver checks that ID without requiring the original
    bearer, including when execution finishes asynchronously.
    """

    def __init__(self, repository, *, history_limit, clock=time.time, connection_active=None,
                 first_stage_allowed=None, on_promote):
        self.repository = repository
        self.history_limit = history_limit
        self.clock = clock
        self.connection_active = connection_active
        self.first_stage_allowed = first_stage_allowed
        self.on_promote = on_promote
        self._controller = None

    def initialize(self, connection):
        """Take control within the optional draft schema's startup transaction."""
        names = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'app_deployment*'"
            )
        }
        if not names:
            for statement in SCHEMA.values():
                connection.execute(statement)
            connection.execute(
                "INSERT INTO app_deployment_schema_version VALUES (1,?,?)", (SCHEMA_VERSION, "")
            )
        elif names != set(SCHEMA) or [
            tuple(row) for row in connection.execute("SELECT id,version FROM app_deployment_schema_version")
        ] != [(1, SCHEMA_VERSION)]:
            raise PublishError("unsupported_app_deployment_schema", 503)
        controller = secrets.token_hex(16)
        connection.execute(
            "UPDATE app_deployment_schema_version SET controller=? WHERE id=1", (controller,)
        )
        self._close_routes(connection)
        self._controller = controller
        connection.execute("""CREATE TABLE IF NOT EXISTS app_launch_failure (
            app_id TEXT PRIMARY KEY REFERENCES app_deployment(app_id),
            code TEXT NOT NULL,
            time INTEGER NOT NULL
        )""")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS app_release_digest ON app_deployment_revision(digest)"
        )

    @contextmanager
    def _connect(self, *, write=False):
        with self.repository.connect(immediate=write) as connection:
            self._require_controller(connection)
            yield connection

    def _require_controller(self, connection):
        if self._controller is None or not connection.execute(
            "SELECT 1 FROM app_deployment_schema_version WHERE id=1 AND controller=?",
            (self._controller,),
        ).fetchone():
            raise PublishError("app_deployments_unavailable", 503)

    @staticmethod
    def _app(connection, app_id, *, required=True):
        row = connection.execute(
            "SELECT * FROM app_deployment WHERE app_id=?", (app_id,)
        ).fetchone()
        if row is None and required:
            raise PublishError("app_not_found", 404)
        return row

    @staticmethod
    def _revision(connection, app_id, revision_id):
        return connection.execute(
            "SELECT * FROM app_deployment_revision WHERE app_id=? AND id=?", (app_id, revision_id)
        ).fetchone()

    @staticmethod
    def _receipt(revision):
        if revision is None:
            return None
        return {
            key: revision[key] for key in ("id", "digest", "submitted_by", "staged_at", "applied_at")
        }

    def get(self, app_id):
        """Read an app's control-plane state. The caller authorizes disclosure."""
        with self._connect() as connection:
            app = self._app(connection, app_id)
            return self._value(connection, app)

    def catalog(self, *, connection=None):
        if connection is None:
            with self.repository.connect() as database:
                return self.catalog(connection=database)
        self._require_controller(connection)
        rows = connection.execute(
            "SELECT app.* FROM app_deployment AS app JOIN app_draft AS draft ON draft.id=app.app_id "
            "ORDER BY draft.created_at DESC,app.app_id DESC"
        )
        return [self._value(connection, app) for app in rows]

    def _value(self, connection, app):
        app_id = app["app_id"]
        draft = connection.execute("SELECT * FROM app_draft WHERE id=?", (app_id,)).fetchone()
        failure = connection.execute("SELECT code,time FROM app_launch_failure WHERE app_id=?", (app_id,)).fetchone()
        return {
            "id": app_id,
            "name": draft["name"],
            "resources": {key: draft[key] for key in RESOURCE_FIELDS},
            "state": app["state"],
            "version": app["version"],
            "current": self._receipt(self._revision(connection, app_id, app["current_revision"])),
            "pending": self._receipt(self._revision(connection, app_id, app["pending_revision"])),
            "delegate": app["delegate"],
            "delegate_until": app["delegate_until"],
            "last_failure": dict(failure) if failure else None,
        }

    def operation(self, app_id, revision_id):
        """Read immutable image identity and its successful application receipt."""
        with self._connect() as connection:
            revision = self._revision(connection, app_id, revision_id)
            if revision is None:
                raise PublishError("app_revision_not_found", 404)
            return self._receipt(revision)

    def authorize_stage(self, app_id, request_id, digest, authorize, *, expected_version, claim=False):
        with self._connect(write=claim) as connection:
            actor = authorize(connection)
            app, previous = self._stage_access(connection, app_id, request_id, actor, int(self.clock()))
            if previous:
                if previous["digest"] != digest:
                    raise PublishError("app_request_conflict", 409)
            elif app is None:
                draft = connection.execute("SELECT expires_at,cancelled_at FROM app_draft WHERE id=?", (app_id,)).fetchone()
                if not draft or draft["cancelled_at"] is not None or draft["expires_at"] <= int(self.clock()):
                    raise PublishError("app_draft_inactive", 409)
                if expected_version is not None:
                    raise PublishError("app_deployment_stale", 409)
            else:
                self._require_version(app, expected_version)
                if app["state"] not in ("stopped", "running"):
                    raise PublishError("app_transition_pending", 409)
            if claim and previous is None:
                return self._claim_build(connection, app_id, digest)
            return False

    def _claim_build(self, connection, app_id, digest):
        used = connection.execute(
            "SELECT count(*) FROM app_deployment_revision WHERE app_id=?", (app_id,),
        ).fetchone()[0]
        builds = {row[0] for row in connection.execute(
            """SELECT digest FROM app_deployment_revision WHERE app_id=?
               UNION SELECT digest FROM app_build_claim WHERE app_id=?""",
            (app_id, app_id),
        )}
        if used >= self.history_limit or len(builds | {digest}) > self.history_limit:
            raise PublishError("app_revision_history_full", 409, limit=self.history_limit)
        result = connection.execute("INSERT OR IGNORE INTO app_build_claim VALUES (?,?)", (app_id, digest))
        return bool(result.rowcount)

    def release_build_claim(self, app_id, digest):
        with self._connect(write=True) as connection:
            connection.execute("DELETE FROM app_build_claim WHERE app_id=? AND digest=?", (app_id, digest))

    def _stage_access(self, connection, app_id, request_id, actor, instant):
        app = connection.execute("SELECT * FROM app_deployment WHERE app_id=?", (app_id,)).fetchone()
        previous = connection.execute(
            """SELECT * FROM app_deployment_revision
               WHERE app_id=? AND request_actor=? AND request_id=?""", (app_id, actor or "", request_id),
        ).fetchone()
        if actor is not None:
            opening = (app is None or app["current_revision"] is None and previous is not None) and (
                self.first_stage_allowed is not None and self.first_stage_allowed(connection, app_id, actor, instant)
            )
            if not opening and (app is None or not self._delegated(connection, app, actor, instant)):
                raise PublishError("app_deploy_not_granted", 403)
        return app, previous

    def cli_item(self, app_id, authorize):
        with self._connect() as connection:
            actor = authorize(connection)
            app = self._app(connection, app_id)
            pending = self._revision(connection, app_id, app["pending_revision"])
            if not (
                self._delegated(connection, app, actor, int(self.clock()))
                or app["current_revision"] is None and pending is not None and pending["submitted_by"] == actor
            ):
                raise PublishError("app_not_found", 404)
            return self._value(connection, app)

    def stage(self, app_id, request_id, digest, authorize, *, expected_version, submitted_by=None):
        """Register a verified image, preserving the current route and writer.

        Promotion uses the owner-reserved draft's ID and budget slot. An owner
        can register an image on behalf of the authenticated uploader. The
        upload layer supplies that identity and verifies the actual bytes.
        """
        if not isinstance(request_id, str) or not IDENTIFIER.fullmatch(request_id):
            raise PublishError("invalid_app_request_id", 400, field="request_id")
        if not isinstance(digest, str) or not IMAGE_DIGEST.fullmatch(digest):
            raise PublishError("invalid_app_image_digest", 400, field="digest")
        with self._connect(write=True) as connection:
            actor = authorize(connection)
            instant = int(self.clock())
            app, previous = self._stage_access(connection, app_id, request_id, actor, instant)
            if actor is not None:
                if submitted_by is not None:
                    raise PublishError("app_deploy_not_granted", 403)
                submitted_by = actor
            elif submitted_by is not None and not self._active(connection, submitted_by):
                raise PublishError("app_connection_inactive", 409)
            if previous:
                if (digest, submitted_by) != (previous["digest"], previous["submitted_by"]):
                    raise PublishError("app_request_conflict", 409, field="request_id")
                return self._receipt(previous), False
            if app is None:
                draft = connection.execute(
                    "SELECT * FROM app_draft WHERE id=?", (app_id,)
                ).fetchone()
                if draft is None:
                    raise PublishError("app_draft_not_found", 404)
                if draft["cancelled_at"] is not None or draft["expires_at"] <= instant:
                    raise PublishError("app_draft_inactive", 409)
                if expected_version is not None:
                    raise PublishError("app_deployment_stale", 409)
                connection.execute(
                    "INSERT INTO app_deployment(app_id,state,version,generation,fence) VALUES (?,'draining',?,1,?)",
                    (app_id, secrets.token_hex(16), secrets.token_hex(16)),
                )
                self.on_promote(connection, app_id, instant)
            else:
                self._require_version(app, expected_version)
                if app["state"] not in ("stopped", "running"):
                    raise PublishError("app_transition_pending", 409)
            used = connection.execute(
                "SELECT count(*) FROM app_deployment_revision WHERE app_id=?", (app_id,)
            ).fetchone()[0]
            if used >= self.history_limit:
                raise PublishError("app_revision_history_full", 409, limit=self.history_limit)
            revision_id = secrets.token_hex(16)
            connection.execute(
                """INSERT INTO app_deployment_revision(app_id,id,digest,request_id,request_actor,submitted_by,staged_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (app_id, revision_id, digest, request_id, actor or "", submitted_by, instant),
            )
            connection.execute(
                "UPDATE app_deployment SET version=?,pending_revision=? WHERE app_id=?",
                (secrets.token_hex(16), revision_id, app_id),
            )
            connection.execute("DELETE FROM app_build_claim WHERE app_id=? AND digest=?", (app_id, digest))
            return self._receipt(self._revision(connection, app_id, revision_id)), True

    def begin(self, app_id, revision_id, digest, authorize, *, expected_version, allow_updates_until=None):
        """Authorize an exact candidate. Only the owner can start a stopped app."""
        with self._connect(write=True) as connection:
            actor = authorize(connection)
            app = self._app(connection, app_id)
            instant = int(self.clock())
            if actor is not None and (
                app["state"] != "running" or allow_updates_until is not None
                or not self._delegated(connection, app, actor, instant)
            ):
                raise PublishError("app_deploy_not_granted", 403)
            self._require_version(app, expected_version)
            if app["state"] not in ("stopped", "running"):
                raise PublishError("app_transition_pending", 409)
            revision = self._revision(connection, app_id, revision_id)
            pending = revision_id == app["pending_revision"]
            if (
                revision is None or revision["digest"] != digest
                or (not pending and (app["state"] != "stopped" or revision["applied_at"] is None))
                or (actor is not None and revision["submitted_by"] != actor)
            ):
                raise PublishError("app_revision_stale", 409)
            if allow_updates_until is not None:
                if type(allow_updates_until) is not int or not instant < allow_updates_until <= 253402300799:
                    raise PublishError("invalid_app_grant_expiry", 400)
                delegate = revision["submitted_by"]
                if not pending or not self._active(connection, delegate):
                    raise PublishError("app_connection_inactive", 409)
                connection.execute(
                    "UPDATE app_deployment SET delegate=?,delegate_until=? WHERE app_id=?",
                    (delegate, allow_updates_until, app_id),
                )
            state = "replacing" if app["state"] == "running" else "starting"
            return self._transition(connection, app, state, revision_id, actor)

    def launch(self, fence):
        """Resolve a launch only after the runner confirmed prior writers stopped."""
        with self._connect(write=True) as connection:
            app = self._app(connection, fence.app_id, required=False)
            if app is None or not self._matches(app, fence) or app["state"] != "starting":
                return None
            if not self._launch_permitted(connection, app):
                self._transition(connection, app, "draining")
                return None
            return self._ticket(connection, app, "launch_revision")

    def confirm_ready(self, ticket, *, application_ready, gateway_ready):
        """Commit a trusted runner's readiness proof for the exact launch ticket."""
        if application_ready is not True or gateway_ready is not True:
            return False
        with self._connect(write=True) as connection:
            app = self._app(connection, ticket.app_id, required=False)
            if app is None:
                return False
            if app["state"] == "running":
                return ticket == self._ticket(connection, app, "current_revision")
            if app["state"] != "starting" or ticket != self._ticket(connection, app, "launch_revision"):
                return False
            if not self._launch_permitted(connection, app):
                self._transition(connection, app, "draining")
                return False
            connection.execute(
                """UPDATE app_deployment SET state='running',current_revision=launch_revision,
                          pending_revision=CASE WHEN pending_revision=launch_revision THEN NULL ELSE pending_revision END,
                          launch_revision=NULL,launching_connection=NULL,
                          version=? WHERE app_id=?""",
                (secrets.token_hex(16), ticket.app_id),
            )
            connection.execute(
                """UPDATE app_deployment_revision SET applied_at=COALESCE(applied_at,?)
                   WHERE app_id=? AND id=?""",
                (int(self.clock()), ticket.app_id, ticket.revision_id),
            )
            connection.execute("DELETE FROM app_launch_failure WHERE app_id=?", (ticket.app_id,))
            return True

    def route(self, app_id):
        """Return route admission only. Access policy and target resolution are separate."""
        with self._connect() as connection:
            app = connection.execute(
                "SELECT * FROM app_deployment WHERE app_id=? AND state='running'", (app_id,)
            ).fetchone()
            return self._ticket(connection, app, "current_revision") if app else None

    def running_tickets(self, *, connection=None):
        if connection is None:
            with self._connect() as database:
                return self.running_tickets(connection=database)
        self._require_controller(connection)
        rows = connection.execute("SELECT * FROM app_deployment WHERE state='running'")
        return {app["app_id"]: self._ticket(connection, app, "current_revision") for app in rows}

    def stop(self, app_id, authorize):
        with self._connect(write=True) as connection:
            self._require_owner(authorize(connection))
            app = self._app(connection, app_id)
            if app["state"] == "draining":
                return self._fence(app)
            state = "stopped" if app["state"] == "stopped" else "draining"
            return self._transition(connection, app, state)

    def revoke(self, app_id, authorize):
        with self._connect(write=True) as connection:
            self._require_owner(authorize(connection))
            app = self._app(connection, app_id)
            connection.execute(
                "UPDATE app_deployment SET delegate=NULL,delegate_until=NULL,version=? WHERE app_id=?",
                (secrets.token_hex(16), app_id),
            )
            pending = self._revision(connection, app_id, app["pending_revision"])
            if (
                app["delegate"] is not None and pending and pending["submitted_by"] == app["delegate"]
                and (app["launching_connection"] is not None or app["launch_revision"] != pending["id"])
            ):
                connection.execute("UPDATE app_deployment SET pending_revision=NULL WHERE app_id=?", (app_id,))
            if app["launching_connection"] is not None:
                return self._transition(connection, app, "draining")
            return None

    def abort(self, ticket, *, reason=None):
        """Record a failed start and require current-generation cleanup."""
        with self._connect(write=True) as connection:
            app = self._app(connection, ticket.app_id, required=False)
            if app is not None and app["state"] == "starting" and ticket == self._ticket(connection, app, "launch_revision"):
                if reason:
                    connection.execute(
                        """INSERT INTO app_launch_failure VALUES (?,?,?)
                           ON CONFLICT(app_id) DO UPDATE SET code=excluded.code,time=excluded.time""",
                        (ticket.app_id, reason, int(self.clock())),
                    )
                return self._transition(connection, app, "draining")
            return None

    def runtime_lost(self, fence):
        """Withdraw authority only if the failed runtime observation is current."""
        with self._connect(write=True) as connection:
            app = self._app(connection, fence.app_id, required=False)
            expected = RunnerFence(fence.app_id, fence.controller, fence.generation, fence.token)
            if app is None or not self._matches(app, expected) or app["state"] == "stopped":
                return None
            if app["state"] == "draining":
                return expected
            return self._transition(connection, app, "draining")

    def reconcile(self):
        """Fence active runtime state after contact is lost, without starting anything."""
        with self._connect(write=True) as connection:
            self._close_routes(connection)
            return self._cleanup_fences(connection)

    def cleanup_fences(self):
        """Return authoritative stop requests, including after control restart."""
        with self._connect() as connection:
            return self._cleanup_fences(connection)

    def runtime_intent(self, app_id):
        """Read the current phase and fence after a lost acknowledgement."""
        with self._connect() as connection:
            app = self._app(connection, app_id)
            return app["state"], self._fence(app)

    def confirm_stopped(self, fence):
        """Acknowledge fenced old commands and exclusive access to the app's volume."""
        with self._connect(write=True) as connection:
            app = self._app(connection, fence.app_id, required=False)
            if app is None or not self._matches(app, fence) or app["state"] not in ("draining", "replacing"):
                return None
            if app["state"] == "replacing" and self._launch_permitted(connection, app):
                return self._transition(
                    connection, app, "starting", app["launch_revision"], app["launching_connection"]
                )
            return self._transition(connection, app, "stopped")

    @staticmethod
    def _require_owner(actor):
        if actor is not None:
            raise PublishError("owner_required", 403)

    @staticmethod
    def _require_version(app, expected_version):
        if expected_version != app["version"]:
            raise PublishError("app_deployment_stale", 409)

    def _active(self, connection, actor):
        return (
            isinstance(actor, str) and 0 < len(actor) <= 128 and actor.isascii() and actor.isprintable()
            and self.connection_active is not None and self.connection_active(connection, actor)
        )

    def _delegated(self, connection, app, actor, instant):
        return (
            actor == app["delegate"] and app["delegate_until"] > instant and self._active(connection, actor)
        )

    def _launch_permitted(self, connection, app):
        actor = app["launching_connection"]
        return actor is None or self._delegated(connection, app, actor, int(self.clock()))

    def _fence(self, app):
        return RunnerFence(app["app_id"], self._controller, app["generation"], app["fence"])

    def _matches(self, app, fence):
        return self._fence(app) == fence

    def _ticket(self, connection, app, pointer):
        revision = self._revision(connection, app["app_id"], app[pointer])
        if revision is None:
            return None
        return LaunchTicket(
            app["app_id"], self._controller, app["generation"], app["fence"], revision["id"], revision["digest"],
        )

    def _transition(self, connection, app, state, revision=None, actor=None):
        generation, token = app["generation"] + 1, secrets.token_hex(16)
        connection.execute(
            """UPDATE app_deployment SET state=?,launch_revision=?,launching_connection=?,
                      generation=?,fence=?,version=? WHERE app_id=?""",
            (state, revision, actor, generation, token, secrets.token_hex(16), app["app_id"]),
        )
        return RunnerFence(app["app_id"], self._controller, generation, token)

    @staticmethod
    def _close_routes(connection):
        connection.execute(
            """UPDATE app_deployment SET state='draining',launch_revision=NULL,launching_connection=NULL,
                      generation=generation+1,fence=lower(hex(randomblob(16))),
                      version=lower(hex(randomblob(16)))"""
        )

    def _cleanup_fences(self, connection):
        rows = connection.execute(
            "SELECT * FROM app_deployment WHERE state IN ('draining','replacing') ORDER BY app_id"
        )
        return [self._fence(row) for row in rows]
