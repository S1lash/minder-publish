"""Retire application authority and retain a fenced runner cleanup request."""

from __future__ import annotations

import secrets

from minder_publish.errors import PublishError

from .app_deployments import RunnerFence
from .core import iso, now


def initialize_removals(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS app_removal (
        app_id TEXT PRIMARY KEY NOT NULL,
        request_id TEXT NOT NULL UNIQUE,
        deleted_at TEXT NOT NULL,
        controller TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(generation>0),
        token TEXT NOT NULL,
        pending_title TEXT
    )""")
    connection.execute("""CREATE TABLE IF NOT EXISTS app_removal_build (
        app_id TEXT NOT NULL REFERENCES app_removal(app_id) ON DELETE CASCADE,
        digest TEXT NOT NULL,
        PRIMARY KEY(app_id,digest)
    )""")


def initialize_claims(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS app_build_claim (
        app_id TEXT NOT NULL REFERENCES app_draft(id) ON DELETE CASCADE,
        digest TEXT NOT NULL,
        PRIMARY KEY(app_id,digest)
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS app_build_claim_digest ON app_build_claim(digest)")


def _close_addresses(connection, app_id, timestamp):
    connection.execute(
        """UPDATE app_link_name SET is_primary=0,retired_at=?,changed_at=?
           WHERE app_id=? AND retired_at IS NULL""",
        (timestamp, timestamp, app_id),
    )
    connection.execute("DELETE FROM app_link WHERE app_id=?", (app_id,))


def dismiss_application(connection, app_id, timestamp):
    """Retire all links and remove controller data in the cleanup transaction."""
    _close_addresses(connection, app_id, timestamp)
    connection.execute(
        """INSERT OR IGNORE INTO app_removal_build(app_id,digest)
           SELECT app_id,digest FROM app_deployment_revision WHERE app_id=?
           UNION SELECT app_id,digest FROM app_build_claim WHERE app_id=?""",
        (app_id, app_id),
    )
    connection.execute(
        """UPDATE app_deployment SET state='stopped',current_revision=NULL,
           pending_revision=NULL,launch_revision=NULL,launching_connection=NULL WHERE app_id=?""",
        (app_id,),
    )
    connection.execute("DELETE FROM app_deployment_revision WHERE app_id=?", (app_id,))
    connection.execute("DELETE FROM app_launch_failure WHERE app_id=?", (app_id,))
    connection.execute("DELETE FROM app_deployment WHERE app_id=?", (app_id,))
    connection.execute("DELETE FROM app_draft WHERE id=?", (app_id,))


def enqueue_unstaged_builds(connection, draft):
    """Retain uncertain uploads from a cancelled or expired unpromoted draft."""
    timestamp = iso(now())
    result = connection.execute(
        """INSERT OR IGNORE INTO app_removal
           SELECT ?,?,?,controller,1,?,? FROM app_deployment_schema_version
           WHERE EXISTS (SELECT 1 FROM app_build_claim WHERE app_id=?)""",
        (draft["id"], draft["request_id"], timestamp, secrets.token_hex(16), draft["name"], draft["id"]),
    )
    if result.rowcount:
        _close_addresses(connection, draft["id"], timestamp)
        connection.execute(
            "INSERT INTO app_removal_build SELECT app_id,digest FROM app_build_claim WHERE app_id=?",
            (draft["id"],),
        )
        connection.execute("DELETE FROM app_build_claim WHERE app_id=?", (draft["id"],))


class AppRemovals:
    def __init__(self, repository):
        self.repository = repository

    def begin(self, app_id, expected_version, authorize):
        with self.repository.connect(immediate=True) as connection:
            if authorize(connection) is not None:
                raise PublishError("owner_required", 403)
            existing = connection.execute(
                "SELECT pending_title FROM app_removal WHERE app_id=?", (app_id,),
            ).fetchone()
            if existing is not None:
                return existing["pending_title"] is not None
            row = connection.execute(
                """SELECT app.version, app.generation, draft.request_id, control.controller,
                          coalesce(metadata.title,draft.name) AS title
                   FROM app_deployment app JOIN app_draft draft ON draft.id=app.app_id
                   CROSS JOIN app_deployment_schema_version control
                   LEFT JOIN app_metadata metadata ON metadata.app_id=app.app_id
                   WHERE app.app_id=?""",
                (app_id,),
            ).fetchone()
            if row is None:
                raise PublishError("app_not_found", 404)
            if row["version"] != expected_version:
                raise PublishError("app_deployment_stale", 409)
            timestamp = iso(now())
            connection.execute(
                """INSERT INTO app_removal
                   (app_id,request_id,deleted_at,controller,generation,token,pending_title)
                   VALUES (?,?,?,?,?,?,?)""",
                (app_id, row["request_id"], timestamp, row["controller"], row["generation"] + 1,
                 secrets.token_hex(16), row["title"]),
            )
            dismiss_application(connection, app_id, timestamp)
            return True

    @staticmethod
    def pending(connection):
        return [dict(row) for row in connection.execute(
            """SELECT app_id AS id,pending_title AS title FROM app_removal
               WHERE pending_title IS NOT NULL ORDER BY deleted_at,app_id"""
        )]

    def pending_ids(self):
        with self.repository.connect() as connection:
            return [item["id"] for item in self.pending(connection)]

    def cleanup(self, app_id):
        with self.repository.connect() as connection:
            row = connection.execute(
                """SELECT app_id,controller,generation,token FROM app_removal
                   WHERE app_id=? AND pending_title IS NOT NULL""",
                (app_id,),
            ).fetchone()
            if row is None:
                return None
            digests = [candidate[0] for candidate in connection.execute(
                """SELECT build.digest FROM app_removal_build build
                   WHERE build.app_id=?
                   AND NOT EXISTS (SELECT 1 FROM app_deployment_revision WHERE digest=build.digest)
                   AND NOT EXISTS (SELECT 1 FROM app_build_claim WHERE digest=build.digest)
                   ORDER BY build.digest""",
                (app_id,),
            )]
            return RunnerFence(**dict(row)), digests

    def complete(self, fence):
        with self.repository.connect(immediate=True) as connection:
            completed = connection.execute(
                """UPDATE app_removal SET pending_title=NULL
                   WHERE app_id=? AND controller=? AND generation=? AND token=?""",
                (fence.app_id, fence.controller, fence.generation, fence.token),
            )
            if completed.rowcount:
                connection.execute("DELETE FROM app_removal_build WHERE app_id=?", (fence.app_id,))
