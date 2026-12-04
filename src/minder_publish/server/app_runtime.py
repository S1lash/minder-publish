"""Advance authorized app transitions across the separate private runner."""

from __future__ import annotations

from dataclasses import asdict

from minder_publish.errors import PublishError

from .app_runner_client import RunnerUnavailable


class AppRuntime:
    def __init__(self, deployments, runner, *, gateway_probe):
        self.deployments = deployments
        self.runner = runner
        self.gateway_probe = gateway_probe

    def start(self, app_id, revision_id, digest, authorize, *, expected_version, allow_updates_until=None):
        """Open a route only after exact owner/delegate approval and two readiness checks."""
        fence = self.deployments.begin(
            app_id, revision_id, digest, authorize,
            expected_version=expected_version, allow_updates_until=allow_updates_until,
        )
        state, current = self.deployments.runtime_intent(app_id)
        if current != fence:
            raise PublishError("app_launch_superseded", 409)
        if state == "replacing":
            fence = self._stop_at_runner(fence)
        resources = self.deployments.get(app_id)["resources"]
        ticket = self.deployments.launch(fence) if fence is not None else None
        if ticket is None:
            self._retry_cleanup(app_id)
            raise PublishError("app_launch_superseded", 409)
        applied = False
        failure = None
        try:
            started = self._call(self.runner.start, ticket, resources)
            self._require_receipt(started, ticket, "ready")
            if self._call(self.gateway_probe, ticket) is not True:
                raise PublishError("app_gateway_probe_failed", 503)
            applied = self.deployments.confirm_ready(ticket, application_ready=True, gateway_ready=True)
            if not applied:
                raise PublishError("app_launch_superseded", 409)
        except PublishError as error:
            failure = error.code
            raise
        finally:
            if not applied:
                self.deployments.abort(ticket, reason=failure)
                self._retry_cleanup(app_id)
        return self.deployments.get(app_id)

    def stop(self, app_id, authorize):
        fence = self.deployments.stop(app_id, authorize)
        self._cleanup(fence)
        return self.deployments.get(app_id)

    def delete(self, fence, unreferenced_digests):
        receipt = self._call(self.runner.delete, fence, unreferenced_digests)
        self._require_receipt(receipt, fence, "deleted")

    def revoke(self, app_id, authorize):
        fence = self.deployments.revoke(app_id, authorize)
        if fence is not None:
            self._cleanup(fence)
        return self.deployments.get(app_id)

    def cleanup(self, app_id):
        """Retry a pending stop after adoption, runner loss, or an interrupted request."""
        _, fence = self.deployments.runtime_intent(app_id)
        self._cleanup(fence)
        return self.deployments.get(app_id)

    def reconcile(self):
        """Detect lost runtimes and retry cleanup without authorizing any start."""
        running = self.deployments.running_tickets()
        if running:
            self.observe(running)
        results = {}
        for fence in self.deployments.cleanup_fences():
            try:
                results[fence.app_id] = self._cleanup(fence)
            except PublishError as error:
                results[fence.app_id] = error.code
        return results

    def observe(self, expected):
        """Fence a missing exact launch only after a valid runner snapshot."""
        try:
            capacity, running = self.runner.runtime_state()
        except RunnerUnavailable:
            return None, None
        if running is not None:
            for ticket in expected.values():
                if ticket is not None and ticket not in running:
                    self.deployments.runtime_lost(ticket)
        return capacity, running

    def disconnect(self):
        """Close every route in one transaction after confirmed runner contact loss."""
        return self.deployments.reconcile()

    def route(self, app_id):
        """Return a ticket only after a fresh exact health receipt."""
        ticket = self.deployments.route(app_id)
        if ticket is None:
            return None
        try:
            receipt = self._call(self.runner.health, ticket)
            self._require_receipt(receipt, ticket, "ready")
        except PublishError:
            self.deployments.runtime_lost(ticket)
            return None
        return ticket if self.deployments.route(app_id) == ticket else None

    def request(self, ticket, method, target, content_type, body):
        """Forward an admitted request using the same generation the runner proved live."""
        if self.deployments.route(ticket.app_id) != ticket:
            raise PublishError("app_route_unavailable", 503)
        try:
            return self.runner.request(ticket, method, target, content_type, body)
        except OSError:
            self.deployments.runtime_lost(ticket)
            raise PublishError("app_runner_unavailable", 503) from None

    def _cleanup(self, fence):
        state, current = self.deployments.runtime_intent(fence.app_id)
        if state != "draining" or current != fence:
            return state == "stopped"
        return self._stop_at_runner(fence) is not None

    def _retry_cleanup(self, app_id):
        try:
            self.cleanup(app_id)
        except PublishError:
            # An unconfirmed stop stays durable and can be retried during reconciliation.
            pass

    def _stop_at_runner(self, fence):
        try:
            receipt = self._call(self.runner.stop, fence)
            self._require_receipt(receipt, fence, "stopped")
        except PublishError:
            self.deployments.runtime_lost(fence)
            raise
        return self.deployments.confirm_stopped(fence)

    @staticmethod
    def _require_receipt(receipt, fence, proof):
        expected = asdict(fence) | {proof: True}
        if (
            type(receipt) is not dict or receipt.keys() != expected.keys()
            or any(type(receipt[key]) is not type(value) or receipt[key] != value for key, value in expected.items())
        ):
            raise PublishError("app_runner_receipt_invalid", 503)

    @staticmethod
    def _call(command, *arguments):
        try:
            return command(*arguments)
        except OSError:
            raise PublishError("app_runner_unavailable", 503) from None
