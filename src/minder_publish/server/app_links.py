"""Stable application name reservations and version-bound viewer policy."""

from __future__ import annotations

import time

from minder_publish.errors import PublishError

from . import publication_links
from .config import policy_section
from .core import iso, now as utc_now
from .password_vault import MAX_PASSWORD_BYTES
from .storage import custom_key, safe_id


SCHEMA_VERSION = 2
SCHEMA = {
    "app_link_version": """CREATE TABLE app_link_version (
        id INTEGER PRIMARY KEY CHECK(id=1),
        version INTEGER NOT NULL
    )""",
    "app_link": """CREATE TABLE app_link (
        name TEXT PRIMARY KEY NOT NULL,
        app_id TEXT NOT NULL UNIQUE,
        access TEXT NOT NULL CHECK(access IN ('private','password','link')),
        access_version INTEGER NOT NULL CHECK(access_version>0),
        expires_at INTEGER,
        paused INTEGER NOT NULL CHECK(paused IN (0,1)),
        password_hash TEXT,
        password_hint TEXT NOT NULL,
        CHECK((access='password') = (password_hash IS NOT NULL))
    )""",
}
ADDRESS_SCHEMA = (
    """CREATE TABLE app_link_name (
        name TEXT PRIMARY KEY NOT NULL,
        app_id TEXT NOT NULL,
        is_primary INTEGER NOT NULL CHECK(is_primary IN (0,1)),
        created_at TEXT NOT NULL,
        changed_at TEXT NOT NULL,
        retired_at TEXT CHECK(retired_at IS NULL OR is_primary=0),
        address_version INTEGER NOT NULL DEFAULT 1 CHECK(address_version>0),
        preview_mode TEXT NOT NULL DEFAULT 'inherit' CHECK(preview_mode IN ('inherit','on','off'))
    )""",
    "CREATE UNIQUE INDEX app_link_name_primary ON app_link_name(app_id) WHERE is_primary=1",
    "CREATE INDEX app_link_name_owner ON app_link_name(app_id,created_at,name)",
)
LEGACY_CREATED_AT = "strftime('%Y-%m-%dT%H:%M:%S.000000Z',COALESCE(draft.created_at,0),'unixepoch')"
PATCH_FIELDS = {"name", "access", "expires_at", "paused", "password", "password_hint", "expected_version"}
GUEST_ACCESS = ("link", "password")
MAX_EXPIRY_TIMESTAMP = 253402300799
PRIMARY = "link.app_id=? AND address.is_primary=1"
LOOKUP = """
    SELECT link.*, address.name AS requested_name, address.retired_at, address.address_version,
           draft.cancelled_at, draft.expires_at AS draft_expiry,
           app.app_id IS NOT NULL AS promoted
    FROM app_link AS link
    JOIN app_link_name AS address ON address.app_id=link.app_id
    LEFT JOIN app_draft AS draft ON draft.id=link.app_id
    LEFT JOIN app_deployment AS app ON app.app_id=link.app_id
"""
ACTIVE_UPLOAD = "NEW.state NOT IN ('committed','aborted','failed') AND "


def name_guards(version=SCHEMA_VERSION):
    # These guards also run when a previously installed binary writes to the
    # same database and has no app code in its publication allocator.
    reservations = "app_link" if version == 1 else "app_link_name"
    for table, columns, candidate, condition in (
        ("publication_link", "name", "NEW.name", ""),
        ("publication", "id", "NEW.id", ""),
        ("deletion_tombstone", "publication_id", "NEW.publication_id", ""),
        ("upload", "state,data", "json_extract(NEW.data,'$.publication.id')", ACTIVE_UPLOAD),
    ):
        for action, operation in (("insert", "INSERT"), ("update", f"UPDATE OF {columns}")):
            name = f"app_link_guard_{table}_{action}"
            yield name, (
                f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                f"WHEN {condition}EXISTS(SELECT 1 FROM {reservations} WHERE name={candidate}) "
                "BEGIN SELECT RAISE(ABORT,'app_link_name_reserved'); END"
            )
    name = "app_link_guard_core_schema_downgrade"
    yield name, (
        f"CREATE TRIGGER {name} BEFORE UPDATE OF version ON core_schema_version "
        f"WHEN NEW.version<OLD.version AND EXISTS(SELECT 1 FROM {reservations}) "
        "BEGIN SELECT RAISE(ABORT,'app_links_prevent_downgrade'); END"
    )
    if version == 1:
        return
    for action, operation in (("insert", "INSERT"), ("update", "UPDATE OF name,app_id")):
        name = f"app_link_guard_primary_{action}"
        yield name, (
            f"CREATE TRIGGER {name} BEFORE {operation} ON app_link "
            "WHEN NOT EXISTS(SELECT 1 FROM app_link_name "
            "WHERE name=NEW.name AND app_id=NEW.app_id AND is_primary=1) "
            "BEGIN SELECT RAISE(ABORT,'app_link_primary_required'); END"
        )
    name = "app_link_guard_address_retired"
    yield name, (
        f"CREATE TRIGGER {name} AFTER UPDATE OF retired_at ON app_link_name "
        "WHEN OLD.retired_at IS NULL AND NEW.retired_at IS NOT NULL "
        "BEGIN UPDATE app_link_name SET address_version=address_version+1 WHERE name=NEW.name; END"
    )


def installed_version(connection):
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('app_link','app_link_version','app_link_name')"
    )}
    if not tables:
        return None
    if set(SCHEMA) <= tables:
        versions = [tuple(row) for row in connection.execute("SELECT id,version FROM app_link_version")]
        if versions == [(1, 1)] and tables == set(SCHEMA):
            return 1
        if versions == [(1, SCHEMA_VERSION)] and "app_link_name" in tables:
            return SCHEMA_VERSION
    raise PublishError("unsupported_app_link_schema", 503)


def initialize_names(connection):
    version = installed_version(connection)
    installed = dict(connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'app_link_guard_*'"
    ))
    expected = dict(name_guards(version)) if version is not None else {}
    if any(expected.get(name) != statement for name, statement in installed.items()):
        raise PublishError("unsupported_app_link_guard", 503)
    if version is None:
        for statement in SCHEMA.values():
            connection.execute(statement)
        connection.execute("INSERT INTO app_link_version VALUES (1,?)", (SCHEMA_VERSION,))
    if version != SCHEMA_VERSION:
        for statement in ADDRESS_SCHEMA:
            connection.execute(statement)
        if version == 1:
            connection.execute(
                f"""INSERT INTO app_link_name(name,app_id,is_primary,created_at,changed_at)
                    SELECT link.name,link.app_id,1,{LEGACY_CREATED_AT},{LEGACY_CREATED_AT}
                    FROM app_link AS link LEFT JOIN app_draft AS draft ON draft.id=link.app_id"""
            )
            for name in installed:
                connection.execute(f"DROP TRIGGER {name}")
            installed = {}
            connection.execute("UPDATE app_link_version SET version=?", (SCHEMA_VERSION,))
    for name, statement in name_guards():
        if name not in installed:
            connection.execute(statement)
    if connection.execute(
        """SELECT 1 FROM app_link_name AS app WHERE
           EXISTS(SELECT 1 FROM publication_link WHERE name=app.name) OR
           EXISTS(SELECT 1 FROM publication WHERE id=app.name) OR
           EXISTS(SELECT 1 FROM deletion_tombstone WHERE publication_id=app.name) OR
           EXISTS(SELECT 1 FROM upload WHERE state NOT IN ('committed','aborted','failed')
                  AND json_extract(data,'$.publication.id')=app.name) LIMIT 1"""
    ).fetchone():
        raise PublishError("app_link_namespace_conflict", 503)
    if connection.execute(
        """SELECT 1 FROM app_link AS link WHERE NOT EXISTS (
               SELECT 1 FROM app_link_name WHERE name=link.name AND app_id=link.app_id AND is_primary=1
           ) UNION ALL SELECT 1 FROM app_link_name AS address WHERE is_primary=1 AND NOT EXISTS (
               SELECT 1 FROM app_link WHERE name=address.name AND app_id=address.app_id
           ) LIMIT 1"""
    ).fetchone():
        raise PublishError("unsupported_app_link_schema", 503)


def export_names(connection, version):
    if version == 1:
        rows = connection.execute(
            f"""SELECT link.name,link.app_id,{LEGACY_CREATED_AT} AS created_at,
                     {LEGACY_CREATED_AT} AS changed_at,NULL AS retired_at,1 AS address_version
                FROM app_link AS link LEFT JOIN app_draft AS draft ON draft.id=link.app_id ORDER BY link.name"""
        )
    else:
        rows = connection.execute(
            "SELECT name,app_id,created_at,changed_at,retired_at,address_version FROM app_link_name ORDER BY name"
        )
    return [dict(row) for row in rows]


class AppLinks:
    def __init__(self, repository, *, auth=None, core=None, clock=time.time):
        self.repository = repository
        self.auth = auth
        self.core = core
        self.clock = clock
        self._initialized = False

    def initialize(self, connection):
        self._initialized = False
        initialize_names(connection)
        self._initialized = True

    def lookup(self, name):
        try:
            safe_id(name)
        except PublishError:
            return None
        return self._lookup("address.name=?", name)

    def lookup_app(self, app_id, *, connection=None):
        return self._lookup(PRIMARY, app_id, connection=connection)

    def _lookup(self, column, value, *, connection=None):
        if not self._initialized:
            return None
        if connection is None:
            with self.repository.connect() as database:
                return self._lookup(column, value, connection=database)
        row = self._row(connection, column, value)
        return self._snapshot(row, int(self.clock())) if row else None

    def address(self, app_id, authorize):
        with self.repository.connect() as connection:
            row = self._address_row(connection, app_id, authorize)
            return self._address_snapshot(connection, row)

    def rename(self, app_id, name, keep_previous, expected_name, authorize, *, preview_mode=publication_links.UNCHANGED):
        publication_links.validate_rename(name, keep_previous, expected_name, preview_mode)
        with self.repository.connect(immediate=True) as connection:
            row = self._address_row(connection, app_id, authorize)
            publication_links.APP_NAMES.rename(
                connection, app_id, row["name"], name, keep_previous, expected_name, preview_mode, iso(utc_now()),
            )
            if name != row["name"]:
                connection.execute("UPDATE app_link SET name=? WHERE app_id=?", (name, app_id))
                row = self._row(connection, PRIMARY, app_id)
            return self._address_snapshot(connection, row)

    def set_alias_preview(self, app_id, name, preview_mode, authorize):
        safe_id(name)
        publication_links.validate_preview_mode(preview_mode)
        with self.repository.connect(immediate=True) as connection:
            row = self._address_row(connection, app_id, authorize)
            publication_links.APP_NAMES.change_alias(connection, app_id, name, preview_mode=preview_mode)
            return self._address_snapshot(connection, row)

    def disable_alias(self, app_id, name, authorize):
        safe_id(name)
        with self.repository.connect(immediate=True) as connection:
            row = self._address_row(connection, app_id, authorize)
            publication_links.APP_NAMES.change_alias(connection, app_id, name, retired_at=iso(utc_now()))
            return self._address_snapshot(connection, row)

    def preview_enabled(self, name):
        with self.repository.connect() as connection:
            row = connection.execute(
                "SELECT preview_mode FROM app_link_name WHERE name=? AND retired_at IS NULL", (name,),
            ).fetchone()
            return bool(row and publication_links.preview_enabled(row["preview_mode"], self._preview_default(connection)))

    def _preview_default(self, connection):
        defaults = self.core._settings(connection)["defaults"] if self.core else policy_section("defaults")
        return defaults["link_previews"]

    def _address_row(self, connection, app_id, authorize):
        if not self._initialized:
            raise PublishError("app_links_unavailable", 503)
        if authorize(connection) is not None:
            raise PublishError("owner_required", 403)
        row = self._row(connection, PRIMARY, app_id)
        if row is None or self._retired(row, int(self.clock())):
            raise PublishError("publication_link_not_found", 404)
        return row

    def _address_snapshot(self, connection, row):
        config = self.core.config if self.core else self._auth().config
        return publication_links.APP_NAMES.snapshot(
            connection, row["app_id"], row["name"], config.base_url, self._preview_default(connection),
        )

    def ensure_initial(self, app_id, request_id, authorize):
        """Allocate the initial private name for the authenticated intake receipt."""
        def verify(connection):
            actor = authorize(connection)
            if not actor or connection.execute(
                """SELECT 1 FROM app_deployment_revision
                   WHERE app_id=? AND request_id=? AND request_actor=? AND submitted_by=?""",
                (app_id, request_id, actor, actor),
            ).fetchone() is None:
                raise PublishError("app_deploy_not_granted", 403)

        return self.configure(app_id, {}, verify)

    def configure(self, app_id, patch, authorize):
        """Reserve a name or update policy for an active draft or promoted app."""
        if not isinstance(patch, dict) or set(patch) - PATCH_FIELDS:
            raise PublishError("unknown_app_link_field", 400)
        if not self._initialized:
            raise PublishError("app_links_unavailable", 503)
        if "name" in patch:
            try:
                custom_key(patch["name"])
            except PublishError as error:
                raise PublishError(error.code, error.status, field="name") from error
        expected = patch.get("expected_version")
        if expected is not None and (type(expected) is not int or expected < 1):
            raise PublishError("invalid_app_access_version", 400, field="expected_version")
        with self.repository.connect(immediate=True) as connection:
            if authorize(connection) is not None:
                raise PublishError("owner_required", 403)
            now = int(self.clock())
            draft = connection.execute(
                """SELECT draft.expires_at,draft.cancelled_at,app.app_id IS NOT NULL AS promoted
                   FROM app_draft AS draft LEFT JOIN app_deployment AS app ON app.app_id=draft.id
                   WHERE draft.id=?""", (app_id,),
            ).fetchone()
            if draft is None:
                raise PublishError("app_not_found", 404)
            if not draft["promoted"] and (draft["cancelled_at"] is not None or draft["expires_at"] <= now):
                raise PublishError("app_draft_inactive", 409)
            current = self._row(connection, PRIMARY, app_id)
            if not patch and current is not None:
                return self._snapshot(current, now)
            version = current["access_version"] if current else None
            if expected != version:
                raise PublishError("app_access_changed", 409, field="expected_version")
            if current and "name" in patch and patch["name"] != current["name"]:
                raise PublishError("app_link_name_fixed", 409, field="name")
            settings = self.core._settings(connection) if self.core else {
                "defaults": policy_section("defaults"), "limits": policy_section("limits"),
            }
            values = self._policy(patch, current, settings)
            if current is None:
                name = self._claim(connection, patch.get("name"), settings["defaults"])
                publication_links.APP_NAMES.add_primary(connection, name, app_id, iso(utc_now()))
                connection.execute(
                    """INSERT INTO app_link(name,app_id,access,access_version,expires_at,paused,password_hash,
                                            password_hint) VALUES (?,?,?,1,?,?,?,?)""",
                    (name, app_id, *values),
                )
            elif values != tuple(current[key] for key in ("access", "expires_at", "paused", "password_hash", "password_hint")):
                connection.execute(
                    """UPDATE app_link SET access=?,expires_at=?,paused=?,password_hash=?,password_hint=?,
                              access_version=access_version+1 WHERE app_id=?""",
                    (*values, app_id),
                )
            return self._snapshot(self._row(connection, PRIMARY, app_id), now)

    def admit_opening(self, peer):
        auth = self._auth()
        auth.throttle(
            f"open:{peer}", auth.config.defaults["publication_open_attempts_per_minute"], 60,
            policy=self.core.opening_budget if self.core else None, namespace="publication",
        )

    def verify_password(self, name, password, peer):
        """Verify outside a SQLite write lock, then recheck the exact policy version."""
        if not self._initialized:
            return None
        auth = self._auth()
        with self.repository.connect() as connection:
            row = self._row(connection, "address.name=?", name)
            if not self._active_policy(row, int(self.clock()), "password"):
                return None
        defaults = auth.config.defaults
        auth.throttle(
            f"app-password:{row['app_id']}:{peer}", defaults["publication_password_attempts"],
            defaults["publication_password_window_minutes"] * 60,
            policy=self.core.publication_password_budget if self.core else None, namespace="publication",
        )
        if not self._valid_text(password, MAX_PASSWORD_BYTES, require_value=True):
            return None
        if not auth.verify_password(row["password_hash"], password):
            return None
        with self.repository.connect() as connection:
            current = self._row(connection, "address.name=?", name)
            now = int(self.clock())
            if (self._active_policy(current, now, "password") and current["app_id"] == row["app_id"]
                    and current["access_version"] == row["access_version"]
                    and current["address_version"] == row["address_version"]):
                return self._snapshot(current, now)
        return None

    def recheck(self, app_id, access_version, *, access, name=None, address_version=None,
                connection=None, allow_private=False):
        if (not self._initialized or type(access_version) is not int
                or (access not in GUEST_ACCESS and not (allow_private and access == "private"))):
            return False
        if connection is None:
            with self.repository.connect() as database:
                return self.recheck(app_id, access_version, access=access, name=name, address_version=address_version,
                                    connection=database, allow_private=allow_private)
        row = self._row(connection, PRIMARY, app_id) if name is None else self._row(connection, "address.name=?", name)
        return (self._active_policy(row, int(self.clock()), access) and row["app_id"] == app_id
                and row["access_version"] == access_version
                and (name is None or row["address_version"] == address_version))

    def _claim(self, connection, requested, defaults):
        if self.core:
            return self.core._publication_key(connection, requested, defaults)
        if requested is not None:
            if publication_links.occupied(connection, requested):
                raise PublishError("publication_exists", 409, field="name")
            return requested
        raise PublishError("app_link_allocator_unavailable", 503)

    def _policy(self, patch, current, settings):
        current = current or {
            "access": "private", "expires_at": None, "paused": 0, "password_hash": None, "password_hint": "",
        }
        access = patch.get("access", current["access"])
        if access not in ("private", *GUEST_ACCESS):
            raise PublishError("invalid_access", 400, field="access")
        if current["access"] == "private" and access in GUEST_ACCESS and "expires_at" not in patch:
            raise PublishError("external_expiry_required", 400, field="expires_at")
        expiry = patch.get("expires_at", current["expires_at"])
        if expiry is not None and (type(expiry) is not int or not 0 < expiry <= MAX_EXPIRY_TIMESTAMP):
            raise PublishError("invalid_app_expiry", 400, field="expires_at")
        paused = patch.get("paused", bool(current["paused"]))
        if type(paused) is not bool:
            raise PublishError("invalid_boolean", 400, field="paused")
        if access != "password":
            if "password" in patch or "password_hint" in patch:
                raise PublishError("invalid_password", 400, field="password")
            return access, expiry, int(paused), None, ""
        hint = patch.get("password_hint", current["password_hint"])
        if not isinstance(hint, str) or len(hint) > settings["limits"]["password_hint_characters"] or not self._valid_text(
            hint, settings["limits"]["password_hint_characters"] * 4,
        ):
            raise PublishError("invalid_text", 400, field="password_hint")
        password_hash = current["password_hash"]
        if "password" in patch:
            password = patch["password"]
            if not self._valid_text(password, MAX_PASSWORD_BYTES, require_value=True):
                raise PublishError("invalid_password", 400, field="password")
            auth = self._auth()
            if not auth.password_slots.acquire(blocking=False):
                raise PublishError("auth_busy", 429, action="retry_later")
            try:
                password_hash = auth.hasher.hash(password)
            finally:
                auth.password_slots.release()
        if password_hash is None:
            raise PublishError("password_required", 400, field="password")
        return access, expiry, int(paused), password_hash, hint

    def _auth(self):
        if self.auth is None:
            raise PublishError("app_auth_unavailable", 503)
        return self.auth

    @staticmethod
    def _valid_text(value, limit, *, require_value=False):
        if not isinstance(value, str) or require_value and not value:
            return False
        try:
            return len(value.encode("utf-8")) <= limit
        except UnicodeError:
            return False

    @staticmethod
    def _row(connection, clause, value):
        return connection.execute(f"{LOOKUP} WHERE {clause}", (value,)).fetchone()

    @staticmethod
    def _active_policy(row, now, access):
        return bool(
            row and row["promoted"] and row["retired_at"] is None and row["access"] == access and not row["paused"]
            and (row["expires_at"] is None or row["expires_at"] > now)
        )

    @staticmethod
    def _retired(row, now):
        return row["retired_at"] is not None or (not row["promoted"] and (
            row["draft_expiry"] is None or row["draft_expiry"] <= now or row["cancelled_at"] is not None
        ))

    @classmethod
    def _snapshot(cls, row, now):
        return {
            "id": row["app_id"], "name": row["requested_name"], "access": row["access"],
            "access_version": row["access_version"], "address_version": row["address_version"],
            "expires_at": row["expires_at"],
            "paused": bool(row["paused"]), "has_password": row["password_hash"] is not None,
            "password_hint": row["password_hint"],
            "retired": cls._retired(row, now),
        }
