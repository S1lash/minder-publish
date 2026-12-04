"""One durable name namespace for application and material access."""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import PlainTextResponse

from minder_publish.errors import PublishError
from minder_publish.server import app_links, app_release
from minder_publish.server.app import create_app
from minder_publish.server.app_browser import EXCHANGE_PATH, AppBrowserGateway
from minder_publish.server.app_drafts import AppDrafts
from minder_publish.server.auth import AuthStore
from minder_publish.server.backup import backup, export_tombstones, restore
from minder_publish.server.config import Config
from minder_publish.server.core import Core
from test_core_domain import core, publish
from test_private_app_deployments import digest, key, new_draft, owner, publisher
from test_private_app_release_integration import RecordedRunner
from test_publication_links import rename


@pytest.fixture
def apps(core):
    now = [1000]
    auth = AuthStore(core.config)
    auth.initialize()
    drafts = AppDrafts(core.repository, auth=auth, core=core, clock=lambda: now[0])
    drafts.initialize()
    return drafts, now, auth


def upload(core, name):
    return core.create_upload({"kind": "file", "filename": "x", "key": name, "size_bytes": 1}, "owner")


def promote(drafts, app_id):
    drafts.deployments.stage(app_id, key(32), digest(1), owner, expected_version=None)


def test_backup_restores_application_name_guards_without_accepting_other_triggers(core, apps, tmp_path):
    drafts, _, _ = apps
    app_id = new_draft(drafts)["id"]
    policy = drafts.links.configure(app_id, {"name": "recoverable-app"}, owner)
    promote(drafts, app_id)
    archive = tmp_path / "app-control.tar"
    backup(core.config, archive)
    target = replace(core.config, data_dir=tmp_path / "restored-app-control")
    restore(target, archive)
    recovered = Core(target).initialize()
    with pytest.raises(PublishError, match="publication exists"):
        upload(recovered, policy["name"])
    assert publish(recovered, key="other-after-restore")["link_name"] == "other-after-restore"
    with core.repository.connect(immediate=True) as connection:
        connection.execute("CREATE TRIGGER unrelated_trigger AFTER INSERT ON publication BEGIN SELECT 1; END")
    with pytest.raises(PublishError, match="unexpected database trigger"):
        backup(core.config, tmp_path / "unexpected-trigger.tar")


def test_static_reserved_names_and_pending_uploads_cannot_be_claimed_by_apps(core, apps):
    drafts, _, _ = apps
    material = publish(core, key="material-id")
    changed = rename(core, material, "material-alias")
    dead = publish(core, key="deleted-name")
    core.delete_publication(dead["id"])
    pending = upload(core, "pending-name")
    draft = new_draft(drafts)
    for name in ("material-id", "material-alias", "deleted-name", "pending-name"):
        with pytest.raises(PublishError, match="publication exists"):
            drafts.links.configure(draft["id"], {"name": name}, owner)
    core.abort_upload(pending["id"], "owner")
    linked = drafts.links.configure(draft["id"], {"name": "pending-name"}, owner)
    assert linked["name"] == "pending-name"
    assert drafts.links.lookup("pending-name") == linked
    assert drafts.links.lookup("material-alias") is None
    assert core.resolve_link_name("material-alias") == changed["id"]


def test_app_name_reserves_both_material_paths_even_when_app_hosting_disabled(core, apps):
    drafts, _, _ = apps
    draft = new_draft(drafts)
    name = drafts.links.configure(draft["id"], {"name": "reserved-app"}, owner)["name"]
    disabled = Core(core.config).initialize()
    assert disabled.config.app_hosting_mode == "disabled"
    with pytest.raises(PublishError, match="publication exists"):
        upload(disabled, name)
    material = publish(disabled, key="other-material")
    with pytest.raises(PublishError, match="publication exists"):
        rename(disabled, material, name)
    with pytest.raises(PublishError, match="publication not found"):
        disabled.resolve_link_name(name)
    assert publish(disabled, key="allowed-material")["link_name"] == "allowed-material"
    drafts.cancel(draft["id"], owner)
    assert drafts.links.lookup(name)["retired"]
    with pytest.raises(PublishError, match="publication exists"):
        upload(disabled, name)


def test_sqlite_guards_block_older_writer_and_downgrade_with_reservations(core, apps):
    drafts, _, _ = apps
    app_id = new_draft(drafts)["id"]
    name = drafts.links.configure(app_id, {"name": "durable-app"}, owner)["name"]
    with core.repository.connect(immediate=True) as connection:
        for sql, params in (
            ("INSERT INTO publication VALUES(?, '{}')", (name,)),
            ("""INSERT INTO publication_link(name,publication_id,is_primary,created_at,changed_at)
                VALUES (?, 'material', 1, 'now', 'now')""", (name,)),
            ("INSERT INTO deletion_tombstone VALUES(?, 'now')", (name,)),
            ("""INSERT INTO upload(id,subject,data,state,deadline,hard_deadline,reservation_bytes)
                VALUES ('legacy', 'owner', ?, 'planned', 'now', 'now', 1)""",
             (json.dumps({"publication": {"id": name}}),)),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="app_link_name_reserved"):
                connection.execute(sql, params)
    with pytest.raises(sqlite3.IntegrityError, match="app_links_prevent_downgrade"):
        core.repository.downgrade_owner_statistics(3)
    with core.repository.connect(immediate=True) as connection:
        assert connection.execute("SELECT version FROM core_schema_version").fetchone()[0] == 6
        with pytest.raises(sqlite3.IntegrityError, match="app_link_name_reserved"):
            connection.execute("INSERT INTO publication VALUES(?, '{}')", (name,))
    upgraded = Core(core.config).initialize()
    reopened = AppDrafts(upgraded.repository)
    reopened.initialize()
    assert reopened.links.lookup(name)["id"] == app_id
    with upgraded.repository.connect(immediate=True) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="app_link_name_reserved"):
            connection.execute(
                """INSERT INTO publication_link(name,publication_id,is_primary,created_at,changed_at)
                   VALUES (?, 'material', 1, 'now', 'now')""", (name,),
            )


def test_optional_name_schema_without_reservations_allows_downgrade(core, apps):
    assert core.repository.downgrade_owner_statistics(3)["schema_version"] == 3
    upgraded = Core(core.config).initialize()
    reopened = AppDrafts(upgraded.repository)
    reopened.initialize()
    app_id = new_draft(reopened)["id"]
    assert reopened.links.configure(app_id, {"name": "new-app"}, owner)["name"] == "new-app"


def test_app_and_material_reservations_serialize(core, apps):
    drafts, _, _ = apps
    app_id = new_draft(drafts)["id"]
    name = "one-name"

    def claim(operation):
        try:
            operation()
            return True
        except PublishError as error:
            assert error.code == "publication_exists"
            return False

    with ThreadPoolExecutor(max_workers=2) as workers:
        claimed = list(workers.map(claim, (lambda: upload(core, name),
                                          lambda: drafts.links.configure(app_id, {"name": name}, owner))))
    assert sum(claimed) == 1
    assert bool(drafts.links.lookup(name)) == claimed[1]


def test_draft_name_generated_once_and_stable_across_promotion_restart_and_policy(core, apps):
    drafts, now, auth = apps
    core.update_settings({"defaults": {"publication_key_min_characters": 6, "publication_key_max_characters": 6}})
    app = new_draft(drafts)
    app_id = app["id"]
    private = drafts.links.configure(app_id, {}, owner)
    assert len(private["name"]) == 6
    assert private == drafts.links.configure(app_id, {}, owner)
    with pytest.raises(PublishError, match="app link name fixed"):
        drafts.links.configure(app_id, {"name": "replacement", "expected_version": private["access_version"]}, owner)
    with pytest.raises(PublishError, match="external expiry required"):
        drafts.links.configure(app_id, {"access": "link", "expected_version": private["access_version"]}, owner)
    guest = drafts.links.configure(
        app_id, {"access": "link", "expires_at": 1200, "expected_version": private["access_version"]}, owner,
    )
    assert guest["name"] == private["name"]
    assert not drafts.links.recheck(app_id, guest["access_version"], access="link")
    promote(drafts, app_id)
    reopened = AppDrafts(core.repository, auth=auth, core=core, clock=lambda: now[0])
    reopened.initialize()
    assert reopened.links.lookup(guest["name"]) == reopened.links.lookup_app(app_id) == guest
    assert reopened.links.recheck(app_id, guest["access_version"], access="link")
    now[0] = 1200
    assert not reopened.links.recheck(app_id, guest["access_version"], access="link")
    assert not reopened.links.lookup_app(app_id)["retired"]


def test_password_hash_and_exact_policy_after_verification(core, apps, monkeypatch):
    drafts, now, auth = apps
    app_id = new_draft(drafts)["id"]
    with pytest.raises(PublishError, match="owner required"):
        drafts.links.configure(app_id, {"name": "private-app"}, publisher)
    linked = drafts.links.configure(
        app_id, {"name": "private-app", "access": "password", "password": "synthetic pass",
                 "expires_at": None, "password_hint": "synthetic hint"}, owner,
    )
    assert linked["has_password"] and linked["password_hint"] == "synthetic hint"
    assert "password_hash" not in linked and "password" not in linked
    with core.repository.connect() as connection:
        verifier = connection.execute("SELECT password_hash FROM app_link WHERE app_id=?", (app_id,)).fetchone()[0]
        assert verifier.startswith("$argon2")
        assert "synthetic pass" not in verifier
    assert drafts.links.verify_password("private-app", "synthetic pass", "client") is None
    promote(drafts, app_id)
    assert drafts.links.verify_password("private-app", "wrong", "client") is None
    assert drafts.links.verify_password("private-app", "synthetic pass", "client") == linked
    verify = auth.verify_password

    def change_after_verification(password_hash, password):
        verified = verify(password_hash, password)
        drafts.links.configure(app_id, {"paused": True, "expected_version": linked["access_version"]}, owner)
        return verified

    monkeypatch.setattr(auth, "verify_password", change_after_verification)
    assert drafts.links.verify_password("private-app", "synthetic pass", "client") is None
    assert not drafts.links.recheck(app_id, linked["access_version"], access="password")
    assert not drafts.links.recheck(app_id, linked["access_version"] + 1, access="password")
    with pytest.raises(PublishError, match="app access changed"):
        drafts.links.configure(app_id, {"paused": False, "expected_version": linked["access_version"]}, owner)
    updated = drafts.links.configure(
        app_id, {"access": "private", "expected_version": linked["access_version"] + 1}, owner,
    )
    assert not updated["has_password"] and updated["password_hint"] == ""


def test_expired_draft_can_be_pruned_without_releasing_its_short_name(core, apps):
    drafts, now, _ = apps
    draft = new_draft(drafts)
    name = drafts.links.configure(draft["id"], {"name": "abandoned-early"}, owner)["name"]
    now[0] = draft["expires_at"] + drafts.policy["draft_replay_seconds"] + 1
    newer = new_draft(drafts, 2)
    assert drafts.links.lookup(name)["retired"]
    with pytest.raises(PublishError, match="publication exists"):
        drafts.links.configure(newer["id"], {"name": name}, owner)
    with pytest.raises(PublishError, match="publication exists"):
        upload(core, name)


def test_application_gates_use_persisted_publish_rate_budgets(core, apps):
    drafts, _, auth = apps
    core.update_settings({
        "defaults": {"publication_open_attempts_per_minute": 1, "publication_password_attempts": 1},
    })
    app_id = new_draft(drafts)["id"]
    drafts.links.configure(
        app_id, {"name": "password-app", "access": "password", "password": "synthetic", "expires_at": None}, owner,
    )
    promote(drafts, app_id)
    auth.throttle("open:client", policy=core.opening_budget, namespace="publication")
    with pytest.raises(PublishError, match="Too many attempts"):
        drafts.links.admit_opening("client")
    assert drafts.links.verify_password("password-app", "wrong", "client") is None
    with pytest.raises(PublishError, match="Too many attempts"):
        drafts.links.verify_password("password-app", "synthetic", "client")


def test_addresses_share_expected_name_namespace_and_keep_app_policy(core, apps):
    drafts, _, _ = apps
    app_id = new_draft(drafts)["id"]
    created = drafts.links.configure(
        app_id, {"name": "app-before", "access": "link", "expires_at": None}, owner,
    )
    promote(drafts, app_id)
    before = drafts.links.address(app_id, owner)
    material = publish(core, key="known-material")
    with pytest.raises(PublishError, match="owner required"):
        drafts.links.address(app_id, publisher)
    another = new_draft(drafts, 2)
    for taken in (material["id"], "app-before"):
        with pytest.raises(PublishError, match="publication exists"):
            drafts.links.configure(another["id"], {"name": taken}, owner)
    renamed = drafts.links.rename(app_id, "app-after", True, before["link_name"], owner, preview_mode="off")
    assert renamed["id"] == app_id
    assert renamed["stable_url"].endswith("/p/app-after") and renamed["preview_mode"] == "off"
    [alias] = renamed["previous_links"]
    assert (alias["name"], alias["preview_mode"]) == ("app-before", "inherit")
    assert alias["url"].endswith("/p/app-before") and alias["created_at"].endswith("Z")
    assert drafts.links.lookup_app(app_id) == created | {"name": "app-after"}
    assert drafts.links.lookup("app-before") == created
    with pytest.raises(PublishError, match="publication link changed"):
        drafts.links.rename(app_id, "stale-name", True, "app-before", owner)
    with pytest.raises(PublishError, match="publication exists"):
        drafts.links.rename(app_id, "known-material", True, "app-after", owner)
    with pytest.raises(PublishError, match="publication link not found"):
        drafts.links.disable_alias(app_id, "app-after", owner)
    assert drafts.links.set_alias_preview(app_id, "app-before", "on", owner)["previous_links"][0]["preview_mode"] == "on"
    assert drafts.links.disable_alias(app_id, "app-before", owner)["previous_links"] == []
    assert drafts.links.lookup("app-before")["retired"]
    stopped = Core(core.config).initialize()
    for name in ("app-before", "app-after"):
        with pytest.raises(PublishError, match="publication exists"):
            upload(stopped, name)
        with pytest.raises(PublishError, match="publication exists"):
            rename(stopped, material, name)
    reclaimed = drafts.links.rename(app_id, "app-before", False, "app-after", owner)
    assert reclaimed["preview_mode"] == "on" and not reclaimed["previous_links"]
    assert drafts.links.lookup("app-before")["address_version"] == created["address_version"] + 1
    assert drafts.links.lookup("app-after")["retired"]


def install_v1_link(core, app_id, name):
    with core.repository.connect(immediate=True) as connection:
        for guard, _ in app_links.name_guards():
            connection.execute(f"DROP TRIGGER {guard}")
        connection.execute("DROP TABLE app_link_name")
        connection.execute("UPDATE app_link_version SET version=1")
        connection.execute(
            "INSERT INTO app_link VALUES(?,?,'link',1,NULL,0,NULL,'')", (name, app_id),
        )
        for _, statement in app_links.name_guards(1):
            connection.execute(statement)


def test_checkpoints_migrate_old_names_and_merge_same_controller_revocations(core, apps, tmp_path):
    drafts, now, auth = apps
    app_id = new_draft(drafts)["id"]
    promote(drafts, app_id)
    install_v1_link(core, app_id, "origin-link")
    baseline = tmp_path / "original.tar"
    backup(core.config, baseline)
    cold = replace(core.config, data_dir=tmp_path / "cold")
    restore(cold, baseline)
    with Core(cold).initialize().repository.connect() as connection:
        assert app_links.installed_version(connection) == 1
        assert connection.execute("SELECT app_id,name FROM app_link").fetchone()["name"] == "origin-link"

    compatible = AppDrafts(core.repository, auth=auth, core=core, clock=lambda: now[0])
    compatible.initialize()
    assert compatible.links.lookup("origin-link")["id"] == app_id
    assert compatible.links.lookup("origin-link")["access"] == "link"
    compatible.links.rename(app_id, "new-primary", True, "origin-link", owner)
    checkpoint = tmp_path / "compatible.tar"
    backup(core.config, checkpoint)
    compatible.links.rename(app_id, "latest-primary", True, "new-primary", owner)
    compatible.links.disable_alias(app_id, "origin-link", owner)
    ledger = tmp_path / "latest.json"
    export_tombstones(core.config, ledger)
    later = replace(core.config, data_dir=tmp_path / "later")
    assert restore(later, checkpoint, ledger)["applied_app_name_ledger"]
    restored = Core(later).initialize()
    restored_apps = AppDrafts(restored.repository, auth=auth, core=restored, clock=lambda: now[0])
    restored_apps.initialize()
    assert restored_apps.links.lookup_app(app_id)["name"] == "new-primary"
    assert restored_apps.links.lookup("origin-link")["retired"]
    assert restored_apps.links.lookup("latest-primary")["retired"]
    for name in ("origin-link", "latest-primary"):
        with pytest.raises(PublishError, match="publication exists"):
            upload(restored, name)
    with restored.repository.connect(immediate=True) as connection:
        assert app_links.installed_version(connection) == 2
        with pytest.raises(sqlite3.IntegrityError, match="app_link_primary_required"):
            connection.execute("INSERT INTO app_link VALUES('old-writer','another','private',1,NULL,0,NULL,'')")
        with pytest.raises(sqlite3.IntegrityError, match="app_link_name_reserved"):
            connection.execute("INSERT INTO publication VALUES('origin-link','{}')")

    with pytest.raises(PublishError, match="revoked a primary application link"):
        restore(replace(core.config, data_dir=tmp_path / "fails-closed"), baseline, ledger)
    foreign = Core(replace(core.config, data_dir=tmp_path / "other-controller")).initialize()
    foreign_archive = tmp_path / "foreign.tar"
    backup(foreign.config, foreign_archive)
    with pytest.raises(PublishError) as error:
        restore(replace(core.config, data_dir=tmp_path / "wrong-controller"), foreign_archive, ledger)
    assert error.value.code == "restore_app_link_ledger_unbound"
    modified = json.loads(ledger.read_text())
    modified["app_names"] = [item for item in modified["app_names"] if item["name"] != "origin-link"]
    bad_ledger = tmp_path / "modified.json"
    bad_ledger.write_text(json.dumps(modified))
    with pytest.raises(PublishError) as error:
        restore(replace(core.config, data_dir=tmp_path / "wrong-signature"), checkpoint, bad_ledger)
    assert error.value.code == "restore_app_link_ledger_unbound"


def test_ledger_reserves_app_name_from_after_pre_app_checkpoint(core, tmp_path):
    pending = upload(core, "later-app-name")
    checkpoint = tmp_path / "pre-app.tar"
    backup(core.config, checkpoint)
    core.abort_upload(pending["id"], "owner")
    drafts = AppDrafts(core.repository, core=core)
    drafts.initialize()
    app_id = new_draft(drafts)["id"]
    drafts.links.configure(app_id, {"name": "later-app-name"}, owner)
    ledger = tmp_path / "latest.json"
    export_tombstones(core.config, ledger)

    target = replace(core.config, data_dir=tmp_path / "restored")
    restore(target, checkpoint, ledger)
    restored = Core(target).initialize()
    with pytest.raises(PublishError, match="publication exists"):
        upload(restored, "later-app-name")
    with restored.repository.connect() as connection:
        assert connection.execute("SELECT 1 FROM app_link").fetchone() is None
        assert connection.execute("SELECT retired_at FROM app_link_name WHERE name='later-app-name'").fetchone()[0]


def test_deletion_ledger_recovers_old_checkpoint_without_reviving_apps(core, apps, tmp_path):
    drafts, _, auth = apps
    removed = []
    for number, name in (("a", "obsolete-app"), ("b", None), ("c", "keep-app")):
        planned, _ = drafts.plan({"request_id": number * 32, "name": number}, owner)
        app_id = planned["id"]
        promote(drafts, app_id)
        if name:
            drafts.links.configure(app_id, {"name": name}, owner)
        if number != "c":
            removed.append(app_id)
    keep = app_id
    drafts.links.rename(removed[0], "obsolete-next", True, "obsolete-app", owner)
    archive = tmp_path / "before-delete.tar"
    backup(core.config, archive)
    for app_id in removed:
        assert drafts.removals.begin(app_id, drafts.deployments.get(app_id)["version"], owner)
        fence, digests = drafts.removals.cleanup(app_id)
        assert digests == []
        drafts.removals.complete(fence)
    ledger = tmp_path / "latest.json"
    export_tombstones(core.config, ledger)

    target = replace(core.config, data_dir=tmp_path / "restored")
    restore(target, archive, ledger)
    recovered = Core(target).initialize()
    restored = AppDrafts(recovered.repository, auth=auth, core=recovered)
    restored.initialize()
    assert [item["id"] for item in restored.deployments.catalog()] == [keep]
    assert restored.links.lookup("keep-app")["id"] == keep
    assert set(restored.removals.pending_ids()) == set(removed)
    for name in ("obsolete-app", "obsolete-next"):
        assert restored.links.lookup(name) is None
        with pytest.raises(PublishError, match="publication exists"):
            upload(recovered, name)
    for app_id in removed:
        assert restored.deployments.route(app_id) is None
        assert restored.removals.cleanup(app_id)[1] == []
    data = json.loads(ledger.read_text())
    data["app_removals"].pop()
    altered = tmp_path / "altered-deletions.json"
    altered.write_text(json.dumps(data))
    broken = replace(core.config, data_dir=tmp_path / "reject-restore")
    with pytest.raises(PublishError, match="restore app link ledger unbound"):
        restore(broken, archive, altered)
    assert not broken.db_path.exists()


async def test_password_alias_previews_and_handoffs_remain_bound_to_requested_address(core, apps):
    drafts, _, auth = apps
    app_id = new_draft(drafts)["id"]
    drafts.links.configure(app_id, {
        "name": "previous-app", "access": "password", "password": "synthetic pass",
        "password_hint": "private hint", "expires_at": None,
    }, owner)
    promote(drafts, app_id)
    drafts.links.rename(app_id, "current-app", True, "previous-app", owner, preview_mode="off")
    core.update_settings({"defaults": {"link_previews": False}})
    control = "https://publish.operator.test"
    auth.config.base_url = control
    calls = []

    async def fallback(scope, receive, send):
        await PlainTextResponse("material route", status_code=404)(scope, receive, send)

    def responds(*args):
        calls.append(args[0])
        return 200, {"Content-Type": "text/html"}, b"<h1>Private application content</h1>"

    gateway = AppBrowserGateway(
        fallback, domain="publish.operator.test", control_origin=control, auth=auth,
        route=lambda app: app if app == app_id else None, respond=responds, access=drafts.links,
    )
    alias = control + "/p/previous-app"
    primary = control + "/p/current-app"
    origin = "https://a-" + app_id + ".publish.operator.test"
    crawler = {"User-Agent": "TelegramBot"}
    async with AsyncClient(transport=ASGITransport(app=gateway)) as guest:
        assert (await guest.get(alias, headers=crawler)).status_code == 204
        drafts.links.set_alias_preview(app_id, "previous-app", "on", owner)
        card = await guest.get(alias, headers=crawler)
        assert card.status_code == 200 and 'property="og:image"' in card.text
        assert alias in card.text and primary not in card.text and app_id not in card.text
        assert all(value not in card.text for value in ("private hint", "synthetic pass", "Private application content"))
        assert "set-cookie" not in card.headers and calls == []
        assert (await guest.head(primary, headers=crawler)).status_code == 204
        page = await guest.get(alias)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        fields = {"csrf": csrf, "password": "synthetic pass"}
        assert (await guest.post(primary, headers={"Origin": control}, data=fields)).status_code == 403
        handoff = await guest.post(alias, headers={"Origin": control}, data=fields)
        ticket = re.search(r'name="ticket" value="([^"]+)"', handoff.text)[1]
        assert (await guest.post(origin + EXCHANGE_PATH, headers={"Origin": control}, data={"ticket": ticket})).status_code == 303
        assert (await guest.get(origin + "/")).status_code == 200
        drafts.links.disable_alias(app_id, "previous-app", owner)
        assert (await guest.get(alias)).status_code == 404
        assert (await guest.get(alias, headers=crawler)).status_code == 404
        assert (await guest.get(origin + "/")).status_code == 401
        drafts.links.rename(app_id, "previous-app", True, "current-app", owner)
        assert (await guest.get(origin + "/")).status_code == 401
        assert (await guest.post(alias, headers={"Origin": control}, data=fields)).status_code == 403
        assert calls == [app_id]


async def test_address_routes_require_live_owner_and_return_the_material_contract(tmp_path, monkeypatch):
    control = "https://publish.operator.test"
    staging = tmp_path / "spool"
    staging.mkdir(mode=0o700)
    configuration = tmp_path / "runner.json"
    configuration.write_text(json.dumps({
        "url": "https://127.0.0.1:8443", "ca_file": "test-ca", "cert_file": "test-cert",
        "key_file": "test-key", "peer_sha256": "0" * 64,
        "app_domain": "publish.operator.test", "app_origin_mode": "wildcard", "staging_dir": str(staging),
    }))
    monkeypatch.setattr(app_release, "AppRunnerClient", RecordedRunner)
    config = Config(
        data_dir=tmp_path / "controller", base_url=control, app_hosting_mode="enabled",
        app_runner_config=configuration, testing=True, secret="synthetic-address-route" * 4,
    )
    app = create_app(config)
    async with app.router.lifespan_context(app):
        draft = new_draft(app.state.app_drafts)
        app_id = draft["id"]
        app.state.app_drafts.links.configure(app_id, {"name": "route-before"}, owner)
        auth = app.state.auth
        auth.bootstrap("owner", "an ephemeral address passphrase")
        token = auth.create_token("Device", "materials:manage")["token"]
        bearer = {"Authorization": f"Bearer {token}"}
        address = control + f"/api/v1/apps/{app_id}/address"
        alias = address + "/route-before"
        renamed = {"name": "route-after", "keep_previous": True, "expected_name": "route-before", "preview_mode": "off"}
        async with AsyncClient(transport=ASGITransport(app=app)) as browser:
            for method, url in [("GET", address), ("PATCH", address), ("PATCH", alias), ("DELETE", alias)]:
                assert (await browser.request(method, url)).status_code == 401
                denied = await browser.request(method, url, headers=bearer, content=b"{")
                assert denied.status_code == 403 and denied.json()["code"] == "owner_required"
            login = await browser.post(control + "/api/v1/auth/login", headers={"Origin": control},
                                       json={"username": "owner", "password": "an ephemeral address passphrase"})
            assert login.status_code == 200, login.text
            raw = browser.cookies.get(config.owner_cookie)
            credential = {"Origin": control, "X-CSRF-Token": auth.csrf(raw)}
            current = (await browser.get(address)).json()["data"]
            assert current == {
                "id": app_id, "link_name": "route-before", "stable_url": control + "/p/route-before",
                "preview_mode": "inherit", "preview_default": True, "previous_links": [],
            }
            assert (await browser.patch(address, json=renamed)).json()["code"] == "csrf_rejected"
            response = await browser.patch(address, headers=credential, json=renamed)
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert data["link_name"] == "route-after" and data["preview_mode"] == "off"
            assert data["previous_links"][0]["name"] == "route-before"
            assert (await browser.patch(address, headers=credential, json=renamed)).json()["code"] == "publication_link_changed"
            preview = (await browser.patch(alias, headers=credential, json={"preview_mode": "on"})).json()["data"]
            assert preview["previous_links"][0]["preview_mode"] == "on"
            assert (await browser.request("DELETE", alias, headers=credential, content=b"null")).json()["code"] == "unexpected_body"
            assert (await browser.delete(alias, headers=credential)).json()["data"]["previous_links"] == []
            auth.logout(raw)
            assert (await browser.patch(address, headers=credential, json=renamed)).status_code == 401
