"""Exercise the controller against exact synthetic runner replies and real SQLite."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Event

import pytest

from minder_publish.errors import PublishError
from minder_publish.server.app_runner_client import RunnerUnavailable
from minder_publish.server.app_runtime import AppRuntime

from test_private_app_deployments import digest, initial_candidate, instance, new_draft, owner, stage


class Runner:
    def __init__(self):
        self.commands = []

    def stop(self, fence):
        self.commands.append(("stop", fence))
        return asdict(fence) | {"stopped": True}

    def start(self, ticket, resources):
        self.commands.append(("start", ticket))
        assert resources == {"cpu_millis": 250, "memory_mib": 256, "storage_mib": 0}
        return asdict(ticket) | {"ready": True}

    def health(self, ticket):
        self.commands.append(("health", ticket))
        return asdict(ticket) | {"ready": True}

    def request(self, ticket, method, target, content_type, body):
        self.commands.append(("request", ticket))
        return 500, {"content-type": "application/json"}, b'{"app":"reported failure"}'


@pytest.fixture
def runtime(instance):
    drafts, _ = instance
    runner = Runner()

    def gateway_probe(ticket):
        assert drafts.deployments.route(ticket.app_id) is None
        runner.commands.append(("gateway", ticket))
        return True

    return AppRuntime(drafts.deployments, runner, gateway_probe=gateway_probe)


def approve(runtime, app_id, receipt, authorize=owner):
    return runtime.start(
        app_id, receipt["id"], receipt["digest"], authorize,
        expected_version=runtime.deployments.get(app_id)["version"],
    )


def running(drafts, runtime, *, draft=None):
    app_id, receipt = initial_candidate(drafts, draft)
    assert runtime.cleanup(app_id)["state"] == "stopped"
    assert approve(runtime, app_id, receipt)["state"] == "running"
    return app_id, receipt


def test_runner_and_gateway_probe_commit_selected_version(instance, runtime):
    drafts, _ = instance
    app_id, first = running(drafts, runtime)
    current = runtime.route(app_id)
    assert current.digest == first["digest"]
    second = stage(drafts.deployments, app_id, 2)
    assert runtime.route(app_id) == current
    assert approve(runtime, app_id, second)["current"]["digest"] == second["digest"]
    assert runtime.route(app_id).digest == second["digest"]
    assert [name for name, _ in runtime.runner.commands] == [
        "stop", "start", "gateway", "health", "health", "stop", "start", "gateway", "health"
    ]
    stop, start = [fence for name, fence in runtime.runner.commands[5:7]]
    assert stop.app_id == start.app_id == app_id
    assert stop.controller == start.controller
    assert stop.generation < start.generation


def test_late_runner_snapshot_cannot_stop_a_newer_release(instance, runtime, monkeypatch):
    drafts, _ = instance
    app_id, _ = running(drafts, runtime)
    captured = runtime.deployments.running_tickets()
    next_release = stage(drafts.deployments, app_id, 2)
    capacity = {"slots": {"used": 0, "limit": 2}}

    def delayed_snapshot():
        assert approve(runtime, app_id, next_release)["state"] == "running"
        return capacity, frozenset()

    monkeypatch.setattr(runtime.runner, "runtime_state", delayed_snapshot, raising=False)
    assert runtime.observe(captured) == (capacity, frozenset())
    assert runtime.deployments.get(app_id)["state"] == "running"
    assert runtime.deployments.get(app_id)["current"]["id"] == next_release["id"]
    assert runtime.deployments.route(app_id) != captured[app_id]

    current = runtime.deployments.running_tickets()
    monkeypatch.setattr(runtime.runner, "runtime_state", lambda: (capacity, None))
    assert runtime.reconcile() == {}
    assert runtime.deployments.running_tickets() == current
    monkeypatch.setattr(runtime.runner, "runtime_state", lambda: (capacity, frozenset()))
    assert runtime.reconcile() == {app_id: True}
    assert runtime.deployments.get(app_id)["state"] == "stopped"
    assert runtime.deployments.get(app_id)["current"]["id"] == next_release["id"]


@pytest.mark.parametrize("bad_receipt", ["wrong_digest", "integer_ready", "gateway_failed"])
def test_bad_readiness_never_commits_or_keeps_candidate_writer(instance, runtime, monkeypatch, bad_receipt):
    drafts, _ = instance
    app_id, receipt = initial_candidate(drafts)
    assert runtime.cleanup(app_id)["state"] == "stopped"
    start = runtime.runner.start
    if bad_receipt == "gateway_failed":
        runtime.gateway_probe = lambda ticket: False
        code = "app_gateway_probe_failed"
    else:
        value = {"ready": 1} if bad_receipt == "integer_ready" else {"digest": digest(2)}
        monkeypatch.setattr(runtime.runner, "start", lambda ticket, resources: start(ticket, resources) | value)
        code = "app_runner_receipt_invalid"
    with pytest.raises(PublishError) as error:
        approve(runtime, app_id, receipt)
    assert error.value.code == code
    assert runtime.route(app_id) is None
    assert runtime.deployments.get(app_id)["pending"] == receipt
    assert runtime.deployments.get(app_id)["state"] == "stopped"
    assert [name for name, _ in runtime.runner.commands] == ["stop", "start", "stop"]


def test_unconfirmed_stop_is_durable_and_retry_cannot_start(instance, runtime, monkeypatch):
    drafts, _ = instance
    app_id, old = running(drafts, runtime)
    second = stage(drafts.deployments, app_id, 2)
    stop = runtime.runner.stop
    monkeypatch.setattr(runtime.runner, "stop", lambda fence: stop(fence) | {"stopped": False})
    with pytest.raises(PublishError) as error:
        approve(runtime, app_id, second)
    assert error.value.code == "app_runner_receipt_invalid"
    assert runtime.route(app_id) is None
    assert runtime.deployments.get(app_id)["state"] == "draining"
    assert runtime.deployments.get(app_id)["current"]["digest"] == old["digest"]
    assert runtime.reconcile() == {app_id: "app_runner_receipt_invalid"}
    monkeypatch.setattr(runtime.runner, "stop", stop)
    assert runtime.reconcile() == {app_id: True}
    assert runtime.route(app_id) is None
    assert runtime.deployments.get(app_id)["state"] == "stopped"
    assert approve(runtime, app_id, second)["state"] == "running"


def test_capacity_denial_preserves_running_neighbors_and_pending_build_for_retry(instance, runtime, monkeypatch):
    drafts, _ = instance
    first, _ = running(drafts, runtime)
    second, _ = running(drafts, runtime, draft=new_draft(drafts, 2))
    third, pending = initial_candidate(drafts, new_draft(drafts, 3))
    assert runtime.cleanup(third)["state"] == "stopped"
    start = runtime.runner.start

    def full(ticket, resources):
        raise PublishError("app_runtime_capacity", 507, field="slots", actual=3, limit=2)

    monkeypatch.setattr(runtime.runner, "start", full)
    with pytest.raises(PublishError) as error:
        approve(runtime, third, pending)
    assert (error.value.code, error.value.field) == ("app_runtime_capacity", "slots")
    blocked = runtime.deployments.get(third)
    assert blocked["last_failure"]["code"] == "app_runtime_capacity"
    assert blocked["state"] == "stopped" and blocked["current"] is None and blocked["pending"] == pending
    assert runtime.route(third) is None
    assert runtime.route(first) and runtime.route(second)

    assert runtime.stop(second, owner)["state"] == "stopped"
    monkeypatch.setattr(runtime.runner, "start", start)
    assert approve(runtime, third, pending)["state"] == "running"
    assert runtime.route(first) and runtime.route(third)
    assert runtime.deployments.get(third)["last_failure"] is None


def test_runner_catalog_rejection_keeps_stop_unconfirmed(instance, runtime, monkeypatch):
    drafts, _ = instance
    app_id, pending = initial_candidate(drafts)
    assert runtime.cleanup(app_id)["state"] == "stopped"
    stop = runtime.runner.stop

    def full_catalog(*args):
        raise PublishError("app_catalog_capacity", 507)

    monkeypatch.setattr(runtime.runner, "start", full_catalog)
    monkeypatch.setattr(runtime.runner, "stop", full_catalog)
    with pytest.raises(PublishError) as rejected:
        approve(runtime, app_id, pending)
    assert rejected.value.code == "app_catalog_capacity"
    blocked = runtime.deployments.get(app_id)
    assert blocked["state"] == "draining" and blocked["pending"] == pending
    assert runtime.route(app_id) is None
    assert runtime.reconcile() == {app_id: "app_catalog_capacity"}
    with pytest.raises(PublishError) as pending_stop:
        approve(runtime, app_id, pending)
    assert pending_stop.value.code == "app_transition_pending"

    monkeypatch.setattr(runtime.runner, "stop", stop)
    assert runtime.stop(app_id, owner)["state"] == "stopped"


def test_late_start_response_cannot_resurrect_route_after_stop(instance, runtime, monkeypatch):
    drafts, _ = instance
    app_id, receipt = initial_candidate(drafts)
    runtime.cleanup(app_id)
    entered, returned = Event(), Event()
    start = runtime.runner.start

    def late_start(ticket, resources):
        entered.set()
        assert returned.wait(timeout=5)
        return start(ticket, resources)

    monkeypatch.setattr(runtime.runner, "start", late_start)
    with ThreadPoolExecutor() as executor:
        future = executor.submit(approve, runtime, app_id, receipt)
        try:
            assert entered.wait(timeout=5)
            assert runtime.stop(app_id, owner)["state"] == "stopped"
        finally:
            returned.set()
        with pytest.raises(PublishError) as error:
            future.result(timeout=5)
    assert error.value.code == "app_launch_superseded"
    assert runtime.route(app_id) is None
    assert runtime.deployments.get(app_id)["current"] is None


def test_delayed_health_failure_cannot_drain_newer_release(instance, runtime, monkeypatch):
    drafts, _ = instance
    app_id, _ = running(drafts, runtime)
    entered, returned = Event(), Event()
    health = runtime.runner.health

    def late_health(ticket):
        entered.set()
        assert returned.wait(timeout=5)
        raise RunnerUnavailable("synthetic timeout")

    monkeypatch.setattr(runtime.runner, "health", late_health)
    with ThreadPoolExecutor() as executor:
        future = executor.submit(runtime.route, app_id)
        try:
            assert entered.wait(timeout=5)
            revision = stage(runtime.deployments, app_id, 2)
            assert approve(runtime, app_id, revision)["state"] == "running"
        finally:
            returned.set()
        assert future.result(timeout=5) is None
    monkeypatch.setattr(runtime.runner, "health", health)
    assert runtime.route(app_id).digest == revision["digest"]


def test_relay_failure_closes_only_observed_app_then_full_disconnect_closes_remaining(instance, runtime, monkeypatch):
    drafts, _ = instance
    first, _ = running(drafts, runtime)
    second, _ = running(drafts, runtime, draft=new_draft(drafts, 2))
    ticket = runtime.route(first)
    assert runtime.request(ticket, "GET", "/results", None, b"")[0] == 500
    assert runtime.deployments.route(first) is not None

    def offline(*args):
        raise RunnerUnavailable("synthetic relay outage")

    monkeypatch.setattr(runtime.runner, "request", offline)
    with pytest.raises(PublishError) as error:
        runtime.request(ticket, "GET", "/results", None, b"")
    assert error.value.code == "app_runner_unavailable"
    assert runtime.deployments.route(first) is None
    assert runtime.deployments.route(second) is not None
    assert {fence.app_id for fence in runtime.disconnect()} == {first, second}
    assert runtime.deployments.route(second) is None
    assert runtime.reconcile() == {first: True, second: True}


def test_proxy_uses_the_admitted_generation_without_a_second_probe(instance, runtime):
    drafts, _ = instance
    app_id, _ = running(drafts, runtime)
    runtime.runner.commands.clear()
    admitted = runtime.route(app_id)
    assert runtime.request(admitted, "GET", "/", None, b"")[0] == 500
    assert runtime.runner.commands == [("health", admitted), ("request", admitted)]

    assert approve(runtime, app_id, stage(runtime.deployments, app_id, 2))["state"] == "running"
    runtime.runner.commands.clear()
    with pytest.raises(PublishError, match="app route unavailable"):
        runtime.request(admitted, "GET", "/", None, b"")
    assert runtime.runner.commands == []
