"""Bounded, owner-visible aggregates of application document openings."""

import json
from datetime import datetime, timedelta, timezone

from minder_publish.errors import PublishError

from .config import policy_section
from .core import dumps, iso
from .http import fields
from .statistics import DailyOpenings, validate_statistics_period


AUDIENCES = {"guest": "guests", "owner": "owner"}
POLICIES = {f"{audience}_counts": audience for audience in AUDIENCES}


def _utc(instant):
    return datetime.fromtimestamp(instant, timezone.utc)


class AppStatistics:
    def __init__(self, repository, auth, *, clock, core, links):
        self.repository = repository
        self.auth = auth
        self.clock = clock
        self.links = links
        operations = core.config.operations if core is not None else policy_section("operations")
        self.daily = DailyOpenings(operations)
        self.core = core
        self.packaged_defaults = policy_section("defaults") if core is None else None

    def initialize(self, connection):
        connection.execute("""CREATE TABLE IF NOT EXISTS app_opening_collection (
            id INTEGER PRIMARY KEY CHECK(id=1),
            started_at INTEGER NOT NULL
        )""")
        connection.execute("INSERT OR IGNORE INTO app_opening_collection VALUES (1,?)", (int(self.clock()),))
        connection.execute("""CREATE TABLE IF NOT EXISTS app_opening_totals (
            app_id TEXT PRIMARY KEY NOT NULL REFERENCES app_deployment(app_id) ON DELETE CASCADE,
            owner INTEGER NOT NULL DEFAULT 0 CHECK(owner>=0),
            guests INTEGER NOT NULL DEFAULT 0 CHECK(guests>=0)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS app_opening_audience (
            app_id TEXT NOT NULL REFERENCES app_deployment(app_id) ON DELETE CASCADE,
            audience TEXT NOT NULL CHECK(audience IN ('guest','owner')),
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            started_at INTEGER NOT NULL,
            known_from_day TEXT NOT NULL,
            last_opened REAL,
            missing_days TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY(app_id,audience)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS app_opening_daily (
            app_id TEXT NOT NULL,
            audience TEXT NOT NULL,
            day TEXT NOT NULL,
            opens INTEGER NOT NULL CHECK(opens>=0),
            PRIMARY KEY(app_id,audience,day),
            FOREIGN KEY(app_id,audience) REFERENCES app_opening_audience(app_id,audience) ON DELETE CASCADE
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS app_opening_daily_day ON app_opening_daily(day)")
        # The totals-only build collected both audiences. The first migration day
        # may include openings without daily buckets, so the next UTC day is known.
        known_from = (_utc(self.clock()).date() + timedelta(days=1)).isoformat()
        connection.executemany(
            """INSERT OR IGNORE INTO app_opening_audience
                (app_id,audience,enabled,started_at,known_from_day)
                SELECT app.app_id,?,1,MAX(collection.started_at,draft.created_at),?
                FROM app_deployment AS app JOIN app_draft AS draft ON draft.id=app.app_id
                JOIN app_opening_collection AS collection ON collection.id=1""",
            ((audience, known_from) for audience in AUDIENCES),
        )

    def promote(self, connection, app_id, instant):
        defaults = self.packaged_defaults if self.core is None else self.core._settings(connection)["defaults"]
        day = _utc(instant).date().isoformat()
        connection.executemany(
            """INSERT INTO app_opening_audience (app_id,audience,enabled,started_at,known_from_day)
                VALUES (?,?,?,?,?)""",
            ((app_id, audience, int(defaults[policy]), instant, day) for policy, audience in POLICIES.items()),
        )

    def totals(self, identifiers, *, connection=None):
        if not identifiers:
            return {}
        if connection is None:
            with self.repository.connect() as database:
                return self.totals(identifiers, connection=database)
        placeholders = ",".join("?" for _ in identifiers)
        rows = connection.execute(f"""SELECT p.app_id, COALESCE(s.owner,0) AS owner,
            COALESCE(s.guests,0) AS guests, p.started_at
            FROM app_opening_audience AS p LEFT JOIN app_opening_totals AS s ON s.app_id=p.app_id
            WHERE p.audience='owner' AND p.app_id IN ({placeholders})""", tuple(identifiers))
        return {row["app_id"]: {
            "owner": row["owner"], "guests": row["guests"], "started_at": iso(_utc(row["started_at"])),
        } for row in rows}

    def record(self, app_id, grant):
        owner_session = grant.statistics_owner_session
        audience = "owner" if owner_session else "guest"
        with self.repository.connect(immediate=True) as connection:
            instant = self.clock()
            if owner_session and not self.auth._active_session(connection, owner_session, instant):
                return
            if not self.links.recheck(
                app_id, grant.access_version, access=grant.access, name=grant.address_name,
                address_version=grant.address_version, connection=connection, allow_private=bool(owner_session),
            ):
                return
            policy = connection.execute(
                "SELECT known_from_day,missing_days FROM app_opening_audience WHERE app_id=? AND audience=? AND enabled",
                (app_id, audience),
            ).fetchone()
            if policy is None:
                return
            counter = AUDIENCES[audience]
            connection.execute(
                f"""INSERT INTO app_opening_totals(app_id,{counter}) VALUES (?,1)
                    ON CONFLICT(app_id) DO UPDATE SET {counter}={counter}+1""", (app_id,),
            )
            connection.execute(
                "UPDATE app_opening_audience SET last_opened=? WHERE app_id=? AND audience=?",
                (instant, app_id, audience),
            )
            timestamp = _utc(instant)
            day = timestamp.date().isoformat()
            missing_days = json.loads(policy["missing_days"])
            if day < policy["known_from_day"] or day in missing_days:
                return
            if not self.daily.record(connection, timestamp, "app_opening_daily", (app_id, audience)):
                # A later opening cannot turn a partly collected day into a measured bucket.
                cutoff = self.daily.cutoff(timestamp).isoformat()
                missing_days = sorted([previous for previous in missing_days if previous >= cutoff] + [day])
                limit = self.daily.operations["stats_retention_days"]
                connection.execute(
                    "UPDATE app_opening_audience SET missing_days=? WHERE app_id=? AND audience=?",
                    (dumps(missing_days[-limit:]), app_id, audience),
                )

    def read(self, app_id, days=30, *, authorize=None):
        validate_statistics_period(days)
        with self.repository.connect() as connection:
            if authorize is not None:
                authorize(connection)
            return self._read(connection, app_id, days)

    def _read(self, connection, app_id, days):
        policies = connection.execute(
            """SELECT p.*, COALESCE(t.guests,0) AS guests, COALESCE(t.owner,0) AS owner
                FROM app_opening_audience AS p LEFT JOIN app_opening_totals AS t USING(app_id)
                WHERE p.app_id=?""", (app_id,),
        ).fetchall()
        if not policies:
            raise PublishError("app_not_found", 404)
        timestamp = _utc(self.clock())
        first_day = timestamp.date() - timedelta(days=days - 1)
        cutoff = max(first_day, self.daily.cutoff(timestamp)).isoformat()
        series = {}
        for policy in policies:
            audience = policy["audience"]
            known_from = max(cutoff, policy["known_from_day"])
            values = dict(connection.execute(
                "SELECT day,opens FROM app_opening_daily WHERE app_id=? AND audience=? AND day>=?",
                (app_id, audience, known_from),
            ))
            missing_days = set(json.loads(policy["missing_days"]))
            daily = []
            for offset in range(days):
                day = (first_day + timedelta(days=offset)).isoformat()
                missing_value = 0 if day >= known_from and day not in missing_days else None
                daily.append({"day": day, "opens": values.get(day, missing_value)})
            series[audience] = {
                "total": policy[AUDIENCES[audience]],
                "started_at": iso(_utc(policy["started_at"])),
                "last_opened": iso(_utc(policy["last_opened"])) if policy["last_opened"] is not None else None,
                "period_total": sum(item["opens"] or 0 for item in daily),
                "daily": daily,
                "enabled": bool(policy["enabled"]),
                "incomplete": bool(missing_days),
            }
        return series["guest"] | {
            "legacy_total": 0,
            "timezone": "UTC",
            "owner": series["owner"] | {"collection_interrupted": False},
        }

    def update(self, app_id, patch, authorize):
        fields(patch, set(POLICIES))
        for field, value in patch.items():
            if type(value) is not bool:
                raise PublishError("invalid_boolean", 400, field=field)
        with self.repository.connect(immediate=True) as connection:
            authorize(connection)
            connection.executemany(
                "UPDATE app_opening_audience SET enabled=? WHERE app_id=? AND audience=?",
                ((int(value), app_id, POLICIES[field]) for field, value in patch.items()),
            )
            return self._read(connection, app_id, 30)

    def clear(self, app_id, authorize):
        with self.repository.connect(immediate=True) as connection:
            authorize(connection)
            instant = int(self.clock())
            day = _utc(instant).date().isoformat()
            changed = connection.execute(
                """UPDATE app_opening_audience SET started_at=?,known_from_day=?,last_opened=NULL,missing_days='[]'
                    WHERE app_id=?""",
                (instant, day, app_id),
            ).rowcount
            if not changed:
                raise PublishError("app_not_found", 404)
            connection.execute("DELETE FROM app_opening_daily WHERE app_id=?", (app_id,))
            connection.execute("DELETE FROM app_opening_totals WHERE app_id=?", (app_id,))
