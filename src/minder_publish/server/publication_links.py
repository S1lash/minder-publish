"""Names reserved for stable publication links."""

from minder_publish.errors import PublishError

from .storage import custom_key, safe_id


UNCHANGED = object()


def validate_preview_mode(mode):
    if mode not in ("inherit", "on", "off"):
        raise PublishError("invalid_preview_mode", 400, field="preview_mode")
    return mode


def preview_enabled(mode, default):
    return mode == "on" or (mode == "inherit" and default)


def validate_rename(name, keep_previous, expected_name, preview_mode):
    if preview_mode is not UNCHANGED:
        validate_preview_mode(preview_mode)
    try:
        safe_id(expected_name)
    except PublishError as error:
        raise PublishError("invalid_id", 400, field="expected_name") from error
    if not isinstance(name, str) or len(name) > 128:
        raise PublishError("invalid_key", 400, field="name")
    if type(keep_previous) is not bool:
        raise PublishError("invalid_boolean", 400, field="keep_previous")


class LinkNames:
    def __init__(self, table, owner_column):
        self.table = table
        self.owner_column = owner_column

    def add_primary(self, connection, name, owner, timestamp, preview_mode="inherit"):
        connection.execute(
            f"""INSERT INTO {self.table}(name,{self.owner_column},is_primary,created_at,changed_at,preview_mode)
                VALUES (?,?,1,?,?,?)""",
            (name, owner, timestamp, timestamp, preview_mode),
        )

    def snapshot(self, connection, owner, primary, base_url, preview_default):
        mode = connection.execute(f"SELECT preview_mode FROM {self.table} WHERE name=?", (primary,)).fetchone()
        return {
            "id": owner,
            "link_name": primary,
            "stable_url": stable_url(base_url, primary),
            "preview_mode": mode["preview_mode"],
            "preview_default": preview_default,
            "previous_links": [
                {
                    "name": row["name"], "url": stable_url(base_url, row["name"]),
                    "created_at": row["created_at"], "preview_mode": row["preview_mode"],
                }
                for row in connection.execute(
                    f"""SELECT name,created_at,preview_mode FROM {self.table}
                        WHERE {self.owner_column}=? AND is_primary=0 AND retired_at IS NULL
                        ORDER BY created_at DESC,name""",
                    (owner,),
                )
            ],
        }

    def rename(self, connection, owner, current, name, keep_previous, expected_name, preview_mode, timestamp):
        if current != expected_name:
            raise PublishError("publication_link_changed", 409, field="expected_name")
        if name == current:
            if preview_mode is not UNCHANGED:
                connection.execute(f"UPDATE {self.table} SET preview_mode=? WHERE name=?", (preview_mode, name))
            return
        reserved = connection.execute(
            f"SELECT {self.owner_column},preview_mode FROM {self.table} WHERE name=?", (name,),
        ).fetchone()
        if reserved is None:
            try:
                custom_key(name)
            except PublishError as error:
                raise PublishError(error.code, error.status, field="name") from error
            conflict = occupied(connection, name)
        else:
            conflict = reserved[self.owner_column] != owner
        if conflict:
            raise PublishError("publication_exists", 409, field="name")
        if preview_mode is UNCHANGED:
            if reserved is None:
                reserved_mode = connection.execute(
                    f"SELECT preview_mode FROM {self.table} WHERE name=?", (current,),
                ).fetchone()
            else:
                reserved_mode = reserved
            preview_mode = reserved_mode["preview_mode"]
        connection.execute(
            f"UPDATE {self.table} SET is_primary=0,retired_at=?,changed_at=? WHERE name=?",
            (None if keep_previous else timestamp, timestamp, current),
        )
        if reserved is None:
            self.add_primary(connection, name, owner, timestamp, preview_mode)
        else:
            connection.execute(
                f"UPDATE {self.table} SET is_primary=1,retired_at=NULL,changed_at=?,preview_mode=? WHERE name=?",
                (timestamp, preview_mode, name),
            )

    def change_alias(self, connection, owner, name, *, preview_mode=UNCHANGED, retired_at=None):
        if retired_at is None:
            change, values = "preview_mode=?", (preview_mode,)
        else:
            change, values = "retired_at=?,changed_at=?", (retired_at, retired_at)
        result = connection.execute(
            f"""UPDATE {self.table} SET {change}
                WHERE name=? AND {self.owner_column}=? AND is_primary=0 AND retired_at IS NULL""",
            (*values, name, owner),
        )
        if not result.rowcount:
            raise PublishError("publication_link_not_found", 404)


MATERIAL_NAMES = LinkNames("publication_link", "publication_id")
APP_NAMES = LinkNames("app_link_name", "app_id")


def add_initial(connection, publication):
    add_primary(connection, publication["id"], publication["id"], publication["created_at"])


def add_primary(connection, name, publication_id, timestamp, preview_mode="inherit"):
    MATERIAL_NAMES.add_primary(connection, name, publication_id, timestamp, preview_mode)


def retire_all(connection, publication_id, retired_at):
    connection.execute(
        """UPDATE publication_link SET retired_at=?,changed_at=?
           WHERE publication_id=? AND retired_at IS NULL""",
        (retired_at, retired_at, publication_id),
    )


def record_deletion(connection, publication_id, timestamp):
    connection.execute(
        "INSERT OR IGNORE INTO deletion_tombstone VALUES (?,?)",
        (publication_id, timestamp),
    )
    retire_all(connection, publication_id, timestamp)
    connection.execute(
        """INSERT OR IGNORE INTO publication_link
           (name,publication_id,is_primary,created_at,changed_at,retired_at)
           VALUES (?,?,0,?,?,?)""",
        (publication_id, publication_id, timestamp, timestamp, timestamp),
    )


def occupied(connection, name, *, exclude_upload=None):
    if connection.execute(
        """SELECT 1 FROM publication_link WHERE name=?
           UNION ALL SELECT 1 FROM publication WHERE id=?
           UNION ALL SELECT 1 FROM deletion_tombstone WHERE publication_id=?
           UNION ALL SELECT 1 FROM upload
             WHERE state NOT IN ('committed','aborted','failed')
             AND json_extract(data,'$.publication.id')=?
             AND id IS NOT ?
           LIMIT 1""",
        (name, name, name, name, exclude_upload),
    ).fetchone() is not None:
        return True
    # Optional app hosting keeps its reservations with the database when disabled.
    app_tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('app_link','app_link_name')"
    )}
    if "app_link_name" in app_tables:
        return connection.execute("SELECT 1 FROM app_link_name WHERE name=?", (name,)).fetchone() is not None
    return "app_link" in app_tables and connection.execute(
        "SELECT 1 FROM app_link WHERE name=?", (name,),
    ).fetchone() is not None


def resolve(connection, name):
    return resolve_address(connection, name)["publication_id"]


def resolve_address(connection, name):
    try:
        safe_id(name)
    except PublishError as exc:
        raise PublishError("publication_not_found", 404) from exc
    row = connection.execute(
        """SELECT link.publication_id,link.preview_mode
           FROM publication_link link JOIN publication p ON p.id=link.publication_id
           WHERE link.name=? AND (link.retired_at IS NULL OR link.is_primary=1)""",
        (name,),
    ).fetchone()
    if not row:
        raise PublishError("publication_not_found", 404)
    return row


def stable_url(base_url, name):
    return f"{base_url}/p/{name}"


def snapshot(connection, publication, base_url, preview_default):
    return MATERIAL_NAMES.snapshot(
        connection, publication["id"], publication["link_name"], base_url, preview_default,
    )
