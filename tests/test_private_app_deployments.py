"""Control-plane transitions with real SQLite and synthetic runner acknowledgements."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from minder_publish.errors import PublishError
from minder_publish.server import publication_links
from minder_publish.server.app_drafts import SCHEMA, AppDrafts
from minder_publish.server.core import iso, now
from minder_publish.server.repository import Repository


def owner(connection):
    assert connection.in_transaction
    return None


def publisher(connection):
    assert connection.in_transaction
    return "test-publisher"


def another_publisher(connection):
    assert connection.in_transaction
    return "another-publisher"


def key(number):
    return f"{number:032x}"


def digest(number):
    return f"sha256:{number:064x}"


@pytest.fixture
def instance(tmp_path):
    repository = Repository(tmp_path / "instance.sqlite")
    repository.initialize()
    instant = [1000]
    with repository.connect(immediate=True) as connection:
        connection.execute("CREATE TABLE test_connection (id TEXT PRIMARY KEY)")
        connection.executemany(
            "INSERT INTO test_connection VALUES(?)", [("test-publisher",), ("another-publisher",)]
        )

    def active(connection, actor):
        assert connection.in_transaction
        return connection.execute("SELECT 1 FROM test_connection WHERE id=?", (actor,)).fetchone() is not None

    drafts = AppDrafts(repository, clock=lambda: instant[0], connection_active=active)
    drafts.initialize()
    return drafts, instant


def new_draft(drafts, number=1):
    draft, created = drafts.plan({"request_id": key(number), "name": "Report"}, owner)
    assert created
    return draft


def stage(deployments, app_id, number, actor=owner, *, submitted_by=None):
    version = deployments.get(app_id)["version"]
    receipt, created = deployments.stage(
        app_id, key(number), digest(number), actor, expected_version=version, submitted_by=submitted_by
    )
    assert created
    return receipt


def begin(deployments, app_id, revision, actor=owner, *, grant=None):
    return deployments.begin(
        app_id, revision["id"], revision["digest"], actor,
        expected_version=deployments.get(app_id)["version"], allow_updates_until=grant,
    )


def initial_candidate(drafts, draft=None):
    deployments = drafts.deployments
    draft = draft or new_draft(drafts)
    app_id = draft["id"]
    revision, created = deployments.stage(
        app_id, key(1), digest(1), owner, expected_version=None, submitted_by="test-publisher"
    )
    assert created
    assert deployments.cleanup_fences()[0].app_id == app_id
    return app_id, revision


def ready(deployments, ticket):
    return deployments.confirm_ready(ticket, application_ready=True, gateway_ready=True)


def first_running(drafts, *, draft=None, grant=2000):
    deployments = drafts.deployments
    app_id, initial = initial_candidate(drafts, draft)
    assert deployments.confirm_stopped(deployments.cleanup_fences()[0])
    ticket = deployments.launch(begin(deployments, app_id, initial, grant=grant))
    assert ready(deployments, ticket)
    return app_id, initial, ticket


def test_draft_promotion_preserves_id_replay_and_catalog_slot(instance):
    drafts, instant = instance
    drafts.policy["catalog_limit"] = 1
    draft = new_draft(drafts)
    app_id, revision = initial_candidate(drafts, draft)
    deployments = drafts.deployments
    assert app_id == draft["id"]
    assert deployments.catalog() == [deployments.get(app_id)]
    assert deployments.get(app_id)["resources"] == draft["resources"]
    assert deployments.get(app_id)["pending"] == revision
    assert deployments.get(app_id)["current"] is None
    assert drafts.catalog()["items"] == []
    assert deployments.route(app_id) is None
    instant[0] = draft["expires_at"] + drafts.policy["draft_replay_seconds"] + 1
    with pytest.raises(PublishError, match="app catalog full"):
        new_draft(drafts, 2)
    replay, created = drafts.plan({"request_id": key(1), "name": "Report"}, owner)
    assert not created
    assert replay == draft | {"state": "promoted"}
    with pytest.raises(PublishError, match="app draft promoted"):
        drafts.cancel(app_id, owner)
    assert deployments.operation(app_id, revision["id"]) == revision


def test_catalog_projections_share_one_snapshot_during_promotion(instance):
    drafts, _ = instance
    draft = new_draft(drafts)
    with drafts.repository.connect() as connection:
        assert drafts.deployments.catalog(connection=connection) == []
        initial_candidate(drafts, draft)
        assert [item["id"] for item in drafts.catalog(connection=connection)["items"]] == [draft["id"]]

    with drafts.repository.connect() as connection:
        assert drafts.catalog(connection=connection)["items"] == []
        assert [item["id"] for item in drafts.deployments.catalog(connection=connection)] == [draft["id"]]


def test_removal_closes_the_catalog_and_preserves_shared_builds(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, shared, ticket = first_running(drafts)
    other_id = new_draft(drafts, 3)["id"]
    deployments.stage(other_id, key(1), shared["digest"], owner, expected_version=None)
    unique = stage(deployments, app_id, 2)
    drafts.links.configure(app_id, {"name": "release-check"}, owner)
    with drafts.repository.connect(immediate=True) as connection:
        publication_links.APP_NAMES.rename(
            connection, app_id, "release-check", "removed-check", True, "release-check",
            publication_links.UNCHANGED, iso(now()),
        )
        connection.execute("UPDATE app_link SET name=? WHERE app_id=?", ("removed-check", app_id))
    version = deployments.get(app_id)["version"]

    with pytest.raises(PublishError, match="owner required"):
        drafts.removals.begin(app_id, version, publisher)
    with pytest.raises(PublishError, match="app deployment stale"):
        drafts.removals.begin(app_id, key(50), owner)
    assert deployments.route(app_id) == ticket

    assert drafts.removals.begin(app_id, version, owner) is True
    fence, digests = drafts.removals.cleanup(app_id)
    assert fence.generation > ticket.generation
    assert digests == [unique["digest"]]
    assert drafts.removals.begin(app_id, version, owner) is True
    assert deployments.route(app_id) is None
    assert deployments.runtime_lost(ticket) is None
    assert deployments.confirm_stopped(ticket) is None
    assert deployments.abort(ticket) is None
    assert ready(deployments, ticket) is False
    assert drafts.links.lookup("release-check") is None
    assert drafts.links.lookup("removed-check") is None
    assert [item["id"] for item in deployments.catalog()] == [other_id]
    assert drafts.catalog_capacity()["used"] == 2
    with pytest.raises(PublishError, match="app not found"):
        drafts.plan({"request_id": key(1), "name": "Report"}, owner)

    reloaded = AppDrafts(drafts.repository)
    reloaded.initialize()
    assert reloaded.removals.cleanup(app_id) == (fence, digests)
    with drafts.repository.connect() as connection:
        assert {tuple(row) for row in connection.execute(
            "SELECT name,is_primary,retired_at IS NOT NULL FROM app_link_name WHERE app_id=?", (app_id,)
        )} == {("release-check", 0, 1), ("removed-check", 0, 1)}
    reloaded.removals.complete(fence)
    assert reloaded.removals.begin(app_id, version, owner) is False
    assert reloaded.catalog_capacity()["used"] == 1
    assert reloaded.deployments.get(other_id)["pending"]["digest"] == shared["digest"]


@pytest.mark.parametrize("retirement", ["cancelled", "expired"])
def test_unconfirmed_image_intake_survives_unstaged_draft_retirement(instance, retirement):
    drafts, instant = instance
    draft = new_draft(drafts)
    app_id = draft["id"]
    deployments = drafts.deployments
    assert deployments.authorize_stage(app_id, key(1), digest(1), owner, expected_version=None, claim=True)
    assert not deployments.authorize_stage(app_id, key(1), digest(1), owner, expected_version=None, claim=True)
    assert deployments.authorize_stage(app_id, key(2), digest(2), owner, expected_version=None, claim=True)
    deployments.release_build_claim(app_id, digest(2))

    if retirement == "cancelled":
        assert drafts.cancel(app_id, owner)["state"] == "cancelled"
        assert drafts.cancel(app_id, owner)["state"] == "cancelled"
    else:
        instant[0] = draft["expires_at"] + drafts.policy["draft_replay_seconds"] + 1
        drafts.expire_unstaged_builds()
    fence, digests = drafts.removals.cleanup(app_id)
    assert fence.app_id == app_id and fence.generation == 1
    assert digests == [digest(1)]
    assert drafts.catalog()["items"] == []
    assert drafts.catalog_capacity()["used"] == 1
    with pytest.raises(PublishError, match="app not found"):
        drafts.plan({"request_id": key(1), "name": "Report"}, owner)
    drafts.removals.complete(fence)
    assert drafts.catalog_capacity()["used"] == 0


def test_first_start_requires_exact_image_owner_and_both_probes(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, revision = initial_candidate(drafts)
    with pytest.raises(PublishError, match="app transition pending"):
        begin(deployments, app_id, revision)
    assert deployments.confirm_stopped(deployments.cleanup_fences()[0])
    with pytest.raises(PublishError, match="app deploy not granted"):
        begin(deployments, app_id, revision, publisher)
    with pytest.raises(PublishError, match="app revision stale"):
        begin(deployments, app_id, revision | {"digest": digest(2)})
    ticket = deployments.launch(begin(deployments, app_id, revision, grant=2000))
    assert ticket.revision_id == revision["id"]
    assert deployments.route(app_id) is None
    assert not deployments.confirm_ready(ticket, application_ready=True, gateway_ready=False)
    assert not ready(deployments, replace(ticket, digest=digest(2)))
    assert ready(deployments, ticket)
    assert ready(deployments, ticket)
    assert deployments.route(app_id) == ticket
    assert deployments.get(app_id)["pending"] is None
    assert deployments.get(app_id)["current"] == revision | {"applied_at": 1000}


def test_same_app_profile_delegation_and_replacement_fence(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, initial, running = first_running(drafts)
    other_id, _ = initial_candidate(drafts, new_draft(drafts, 2))
    with pytest.raises(PublishError, match="app deploy not granted"):
        stage(deployments, other_id, 2, publisher)
    with pytest.raises(PublishError, match="app deploy not granted"):
        stage(deployments, app_id, 2, another_publisher)
    revision = stage(deployments, app_id, 2, publisher)
    assert deployments.route(app_id) == running
    assert deployments.get(app_id)["current"]["id"] == initial["id"]
    stop = begin(deployments, app_id, revision, publisher)
    assert deployments.route(app_id) is None
    assert deployments.launch(stop) is None
    assert not ready(deployments, running)
    start = deployments.confirm_stopped(stop)
    assert start.generation > stop.generation
    assert deployments.confirm_stopped(stop) is None
    ticket = deployments.launch(start)
    assert ready(deployments, ticket)
    assert deployments.route(app_id) == ticket
    assert ticket.app_id == running.app_id
    assert deployments.operation(app_id, initial["id"])["applied_at"] == 1000


def test_restarting_applied_release_preserves_candidate_until_approved(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, applied, _ = first_running(drafts)
    candidate = stage(deployments, app_id, 2)
    assert deployments.confirm_stopped(deployments.stop(app_id, owner))

    restarted = deployments.launch(begin(deployments, app_id, applied))
    assert ready(deployments, restarted)
    assert deployments.route(app_id) == restarted
    assert deployments.get(app_id)["pending"] == candidate
    assert deployments.operation(app_id, candidate["id"])["applied_at"] is None

    replacement = deployments.confirm_stopped(begin(deployments, app_id, candidate))
    assert ready(deployments, deployments.launch(replacement))
    assert deployments.route(app_id).revision_id == candidate["id"]
    assert deployments.get(app_id)["pending"] is None


def test_stop_and_revocation_win_over_readiness(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, _, running = first_running(drafts)
    assert deployments.revoke(app_id, owner) is None
    assert deployments.route(app_id) == running
    revision = stage(deployments, app_id, 2, submitted_by="test-publisher")
    replacement_stop = begin(deployments, app_id, revision, grant=2000)
    ticket = deployments.launch(deployments.confirm_stopped(replacement_stop))
    assert ready(deployments, ticket)
    later = stage(deployments, app_id, 3, publisher)
    switching = begin(deployments, app_id, later, publisher)
    candidate = deployments.launch(deployments.confirm_stopped(switching))
    cleanup = deployments.revoke(app_id, owner)
    assert deployments.get(app_id)["pending"] is None
    assert not ready(deployments, candidate)
    assert deployments.confirm_stopped(cleanup)
    assert deployments.route(app_id) is None
    assert deployments.get(app_id)["current"]["id"] == revision["id"]
    owner_launch = deployments.launch(begin(deployments, app_id, revision))
    cleanup = deployments.stop(app_id, owner)
    assert not ready(deployments, owner_launch)
    assert deployments.confirm_stopped(cleanup)
    assert deployments.get(app_id)["state"] == "stopped"


@pytest.mark.parametrize("authority_ends", ["expiry", "connection_revoked"])
def test_grant_is_revalidated_at_commit_and_owner_can_recover(instance, authority_ends):
    drafts, instant = instance
    deployments = drafts.deployments
    app_id, initial, _ = first_running(drafts, grant=1010)
    revision = stage(deployments, app_id, 2, publisher)
    stop = begin(deployments, app_id, revision, publisher)
    ticket = deployments.launch(deployments.confirm_stopped(stop))
    if authority_ends == "expiry":
        instant[0] = 1010
    else:
        with drafts.repository.connect(immediate=True) as connection:
            connection.execute("DELETE FROM test_connection WHERE id='test-publisher'")
    assert not ready(deployments, ticket)
    assert deployments.route(app_id) is None
    assert deployments.get(app_id)["current"]["id"] == initial["id"]
    assert deployments.confirm_stopped(deployments.cleanup_fences()[0])
    with pytest.raises(PublishError, match="app deploy not granted"):
        stage(deployments, app_id, 3, publisher)
    assert ready(deployments, deployments.launch(begin(deployments, app_id, initial)))


def test_owner_stop_requires_fresh_approval_even_with_an_unexpired_grant(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, initial, _ = first_running(drafts)
    assert deployments.confirm_stopped(deployments.stop(app_id, owner))
    staged = stage(deployments, app_id, 2, publisher)
    view = deployments.get(app_id)
    assert view["current"]["id"] == initial["id"]
    assert view["pending"] == staged
    assert not deployments.route(app_id)
    with pytest.raises(PublishError, match="app deploy not granted"):
        begin(deployments, app_id, staged, publisher)
    deployments.stop(app_id, owner)
    with pytest.raises(PublishError, match="app deployment stale"):
        deployments.begin(
            app_id, staged["id"], staged["digest"], owner, expected_version=view["version"]
        )
    ticket = deployments.launch(begin(deployments, app_id, staged))
    fence = deployments.abort(ticket)
    assert not ready(deployments, ticket)
    assert deployments.confirm_stopped(fence)
    assert deployments.get(app_id)["pending"] == staged


def test_parallel_stages_are_idempotent_or_rejected_as_stale(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    app_id, _, running = first_running(drafts)
    base = deployments.get(app_id)["version"]

    def upload(number):
        try:
            return deployments.stage(app_id, key(number), digest(number), publisher, expected_version=base)
        except PublishError as error:
            assert error.code == "app_deployment_stale"
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        result = dict(zip((2, 3), executor.map(upload, (2, 3))))
    accepted = [(number, value) for number, value in result.items() if value is not None]
    assert len(accepted) == 1
    number, (revision, created) = accepted[0]
    assert created and upload(number) == (revision, False)
    with pytest.raises(PublishError, match="app request conflict"):
        deployments.stage(app_id, key(number), digest(99), publisher, expected_version=base)
    assert deployments.route(app_id) == running


def test_history_bound_preserves_current_pending_and_recovery_receipts(instance):
    drafts, _ = instance
    deployments = drafts.deployments
    deployments.history_limit = 3
    app_id, initial, _ = first_running(drafts)
    second = stage(deployments, app_id, 2, publisher)
    ticket = deployments.launch(deployments.confirm_stopped(begin(deployments, app_id, second, publisher)))
    assert ready(deployments, ticket)
    pending = stage(deployments, app_id, 3, publisher)
    with pytest.raises(PublishError, match="app revision history full"):
        stage(deployments, app_id, 4, publisher)
    assert deployments.route(app_id) == ticket
    assert deployments.get(app_id)["pending"] == pending
    assert deployments.operation(app_id, initial["id"])["applied_at"] == 1000


def test_restart_fences_stale_runner_and_requires_confirmed_cleanup(instance):
    drafts, _ = instance
    app_id, initial, running = first_running(drafts)
    cold = AppDrafts(drafts.repository)
    with pytest.raises(PublishError, match="app deployments unavailable"):
        cold.deployments.route(app_id)
    cold.initialize()
    deployments = cold.deployments
    assert deployments.route(app_id) is None
    assert deployments.get(app_id)["current"]["id"] == initial["id"]
    assert not ready(deployments, running)
    with pytest.raises(PublishError, match="app deployments unavailable"):
        drafts.deployments.route(app_id)
    cleanup = deployments.cleanup_fences()[0]
    assert cleanup.controller != running.controller
    assert cleanup.generation > running.generation
    assert not deployments.confirm_stopped(replace(cleanup, controller=running.controller))
    with pytest.raises(PublishError, match="app transition pending"):
        begin(deployments, app_id, initial)
    assert deployments.confirm_stopped(cleanup)
    restarted = deployments.launch(begin(deployments, app_id, initial))
    assert ready(deployments, restarted)
    cleanup = deployments.reconcile()[0]
    assert not ready(deployments, restarted)
    assert deployments.route(app_id) is None
    assert deployments.confirm_stopped(cleanup)


def test_snapshot_before_first_promotion_needs_clean_runner_fence(instance, tmp_path):
    drafts, _ = instance
    draft = new_draft(drafts)
    snapshot = tmp_path / "snapshot.sqlite"
    with sqlite3.connect(drafts.repository.path) as live, sqlite3.connect(snapshot) as restored:
        live.backup(restored)
    first_running(drafts, draft=draft, grant=None)
    cold = AppDrafts(Repository(snapshot), clock=drafts.clock)
    cold.initialize()
    cold_apps = cold.deployments
    app_id = draft["id"]
    revision, _ = cold_apps.stage(app_id, key(9), digest(9), owner, expected_version=None)
    assert cold_apps.route(app_id) is None
    with pytest.raises(PublishError, match="app transition pending"):
        begin(cold_apps, app_id, revision)
    assert cold_apps.cleanup_fences()[0].app_id == app_id


def test_initialize_preserves_existing_draft_without_deployment_schema(tmp_path):
    repository = Repository(tmp_path / "instance.sqlite")
    repository.initialize()
    with repository.connect(immediate=True) as connection:
        for statement in SCHEMA:
            connection.execute(statement)
        connection.execute("INSERT INTO app_draft_schema_version VALUES(1,1)")
        connection.execute(
            "INSERT INTO app_draft VALUES(?,?,?,?,?,?,?,?,NULL)",
            (key(2), key(1), "Report", 250, 256, 0, 1000, 4600),
        )
    drafts = AppDrafts(repository, clock=lambda: 1001)
    drafts.initialize()
    replay, created = drafts.plan({"request_id": key(1), "name": "Report"}, owner)
    assert not created
    assert replay["id"] == key(2)
    assert drafts.catalog()["items"] == [replay]
    assert drafts.deployments.catalog() == []


def test_cancelled_or_expired_draft_cannot_promote(instance):
    drafts, instant = instance
    cancelled = new_draft(drafts)
    expired = new_draft(drafts, 2)
    drafts.cancel(cancelled["id"], owner)
    instant[0] = expired["expires_at"]
    for draft in (cancelled, expired):
        with pytest.raises(PublishError, match="app draft inactive"):
            drafts.deployments.stage(draft["id"], key(1), digest(1), owner, expected_version=None)
    assert drafts.deployments.catalog() == []
