"""Opening statistics on actual control databases, including totals-only snapshots."""

from datetime import datetime, timezone

import pytest

from minder_publish.errors import PublishError
from minder_publish.server.app_browser import ViewerGrant
from minder_publish.server.app_drafts import AppDrafts
from minder_publish.server.app_statistics import AppStatistics
from minder_publish.server.core import iso
from minder_publish.server.statistics import Statistics
from test_core_domain import core, publish
from test_private_app_deployments import digest, key, new_draft, owner


DAY = 86400
START = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())


def initialize(core, clock):
    drafts = AppDrafts(core.repository, core=core, clock=clock)
    drafts.initialize()
    return drafts


def promote(drafts, number=1):
    app_id = new_draft(drafts, number)["id"]
    drafts.deployments.stage(app_id, key(number), digest(number), owner, expected_version=None)
    policy = drafts.links.configure(app_id, {"access": "link", "expires_at": int(drafts.clock()) + 30 * DAY}, owner)
    grant = ViewerGrant(policy["access"], policy["access_version"])
    return app_id, grant


def initialize_totals_only(statistics, connection):
    connection.execute("""CREATE TABLE app_opening_collection (
        id INTEGER PRIMARY KEY CHECK(id=1), started_at INTEGER NOT NULL
    )""")
    connection.execute("INSERT INTO app_opening_collection VALUES (1,?)", (int(statistics.clock()),))
    connection.execute("""CREATE TABLE app_opening_totals (
        app_id TEXT PRIMARY KEY NOT NULL REFERENCES app_deployment(app_id) ON DELETE CASCADE,
        owner INTEGER NOT NULL DEFAULT 0 CHECK(owner>=0),
        guests INTEGER NOT NULL DEFAULT 0 CHECK(guests>=0)
    )""")


def test_upgrade_totals_only_database_preserves_counters_and_collection_boundary(core, monkeypatch):
    instant = [START]
    clock = lambda: instant[0]
    with monkeypatch.context() as previous:
        previous.setattr(AppStatistics, "initialize", initialize_totals_only)
        previous.setattr(AppStatistics, "promote", lambda *args: None)
        legacy = initialize(core, clock)
        instant[0] += DAY
        app_id, grant = promote(legacy)
        with core.repository.connect(immediate=True) as connection:
            connection.execute("INSERT INTO app_opening_totals(app_id,owner,guests) VALUES (?,13,29)", (app_id,))
    expected_start = iso(datetime.fromtimestamp(instant[0], timezone.utc))
    core.update_settings({"defaults": {"guest_counts": False, "owner_counts": False}})
    instant[0] += 2 * DAY + 3600
    drafts = initialize(core, clock)
    stats = drafts.statistics
    migrated = stats.read(app_id, 7)
    assert migrated["started_at"] == migrated["owner"]["started_at"] == expected_start
    assert stats.totals([app_id])[app_id] == {"owner": 13, "guests": 29, "started_at": expected_start}
    assert migrated["total"] == 29 and migrated["owner"]["total"] == 13
    assert migrated["legacy_total"] == 0
    for audience in (migrated, migrated["owner"]):
        assert audience["enabled"] and audience["last_opened"] is None and audience["period_total"] == 0
        assert all(item["opens"] is None for item in audience["daily"])

    stats.record(app_id, grant)
    assert stats.read(app_id, 7)["total"] == 30
    assert stats.read(app_id, 7)["daily"][-1]["opens"] is None
    instant[0] += DAY
    stats.record(app_id, grant)
    updated = stats.read(app_id, 7)
    assert updated["total"] == 31 and updated["period_total"] == 1
    assert updated["daily"][-2:] == [{"day": "2026-06-04", "opens": None}, {"day": "2026-06-05", "opens": 1}]
    restarted = initialize(core, clock).statistics
    assert restarted.read(app_id, 7) == updated


def test_openings_snapshot_defaults_and_share_daily_budget_with_publications(core, monkeypatch):
    instant = [START]
    clock = lambda: instant[0]
    monkeypatch.setattr("minder_publish.server.statistics.now", lambda: datetime.fromtimestamp(clock(), timezone.utc))
    core.config.operations.update(stats_retention_days=2, stats_daily_row_limit=1)
    core.update_settings({"defaults": {"guest_counts": False}})
    drafts = initialize(core, clock)
    app_id, grant = promote(drafts)
    stats = drafts.statistics
    core.update_settings({"defaults": {"guest_counts": True}})
    stats.record(app_id, grant)
    disabled = stats.read(app_id)
    assert disabled["total"] == 0 and disabled["enabled"] is False and disabled["owner"]["enabled"] is True

    publication = publish(core)
    file_statistics = Statistics(core)
    with core.repository.connect(immediate=True) as connection:
        file_statistics.record(connection, {"publication_id": publication["id"], "count_guest_opening": True})
    stats.update(app_id, {"guest_counts": True}, owner)
    stats.record(app_id, grant)
    missed = stats.read(app_id)
    assert missed["total"] == 1 and missed["period_total"] == 0 and missed["incomplete"]
    assert missed["daily"][-1]["opens"] is None

    # Even with free capacity, a later opening cannot create a partial day's bucket.
    file_statistics.clear(publication["id"], owner)
    stats.record(app_id, grant)
    assert stats.read(app_id)["daily"][-1]["opens"] is None
    instant[0] += DAY
    stats.record(app_id, grant)
    with core.repository.connect(immediate=True) as connection:
        file_statistics.record(connection, {"publication_id": publication["id"], "count_guest_opening": True})
    assert file_statistics.read(publication["id"])["incomplete"]
    assert stats.read(app_id)["daily"][-2:] == [{"day": "2026-06-01", "opens": None}, {"day": "2026-06-02", "opens": 1}]

    instant[0] += 2 * DAY
    with core.repository.connect(immediate=True) as connection:
        file_statistics.cleanup(connection)
        assert connection.execute("SELECT COUNT(*) FROM app_opening_daily").fetchone()[0] == 0
    expired = stats.read(app_id)
    assert expired["total"] == 3 and expired["period_total"] == 0
    assert expired["daily"][-3:] == [
        {"day": "2026-06-02", "opens": None}, {"day": "2026-06-03", "opens": 0}, {"day": "2026-06-04", "opens": 0},
    ]
    stats.update(app_id, {"owner_counts": False}, owner)
    stats.clear(app_id, owner)
    cleared = stats.read(app_id)
    assert cleared["enabled"] is True and cleared["owner"]["enabled"] is False
    for audience in (cleared, cleared["owner"]):
        assert audience["total"] == 0 and audience["last_opened"] is None and not audience["incomplete"]
        assert audience["daily"][-2:] == [{"day": "2026-06-03", "opens": None}, {"day": "2026-06-04", "opens": 0}]


def test_unpromoted_drafts_have_no_opening_statistics(core):
    drafts = initialize(core, lambda: START)
    app_id = new_draft(drafts)["id"]
    stats = drafts.statistics
    assert stats.totals([app_id]) == {}
    for operation in (lambda: stats.read(app_id), lambda: stats.update(app_id, {}, owner), lambda: stats.clear(app_id, owner)):
        with pytest.raises(PublishError, match="app not found"):
            operation()


def test_statistics_recheck_address_grant_when_recording(core):
    drafts = initialize(core, lambda: START)
    app_id, _ = promote(drafts)
    stats = drafts.statistics
    links = drafts.links
    old_address = links.lookup_app(app_id)
    old_name = old_address["name"]
    old_grant = ViewerGrant(
        old_address["access"], old_address["access_version"],
        address_name=old_name, address_version=old_address["address_version"],
    )

    replacement = "replacement-address"
    links.rename(app_id, replacement, True, old_name, owner)
    stats.record(app_id, old_grant)
    links.disable_alias(app_id, old_name, owner)
    stats.record(app_id, old_grant)
    links.rename(app_id, old_name, True, replacement, owner)
    stats.record(app_id, old_grant)
    assert stats.read(app_id)["total"] == 1

    active = links.lookup_app(app_id)
    stats.record(app_id, ViewerGrant(
        active["access"], active["access_version"],
        address_name=active["name"], address_version=active["address_version"],
    ))
    assert stats.read(app_id)["total"] == 2
