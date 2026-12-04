"""Safe structured client and API failures."""

from __future__ import annotations

import re
from typing import Any

_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.\[\]-]{0,127}")
_RETRY_DELAY = re.compile(r"[0-9]{1,9}")
_STATUS_DETAIL = {
    401: "The instance rejected this connection’s credentials.",
    403: "This connection does not have permission for the requested action.",
    404: "The requested item is unavailable.",
    409: "The current state conflicts with this request.",
    410: "The requested item is no longer available.",
    413: "The request exceeds the instance’s size limit.",
    422: "Some values in the request are invalid.",
    429: "The instance is limiting requests.",
    507: "The instance does not have enough capacity for this action.",
}
_STATUS_ACTION = {
    401: "Reconnect to the same instance with valid credentials.",
    403: "Check the permissions of the selected connection.",
    409: "Check the latest state before submitting the change again.",
    413: "Review the limits and choose a smaller input.",
    429: "Wait before trying again.",
    507: "Check Usage before trying again.",
}
_DOMAIN_DETAIL = {
    "publication_exists": "This link name is already in use.",
    "reserved_key": "This link name is reserved.",
    "revision_conflict": "The material changed before the update was applied.",
    "upload_job_expired": "This browser upload request has expired.",
    "publication_already_committed": "The material has already been published.",
    "app_runner_unavailable": "Publish could not reach the application runner.",
    "app_deployment_stale": "The application changed before this update was applied.",
    "app_not_found": "This application is unavailable to this connection.",
}
_DOMAIN_ACTION = {
    "publication_exists": "Choose another link name.",
    "reserved_key": "Choose another link name.",
    "upload_job_expired": "Request a new browser upload.",
    "publication_already_committed": "Check the browser upload status for the confirmed link.",
    "app_runner_unavailable": "Check application status before retrying a change.",
    "app_deployment_stale": (
        "Run app status and review the current release. For a new update, use the current version and a new request ID."
    ),
    "app_not_found": "Check the application link and ask the owner to verify this device has access.",
}
_ACTION_LABEL = {
    "change_key": "Choose another link name.",
    "upgrade_client": "Update the client before trying again.",
    "reauthenticate": "Confirm your identity in the owner cabinet.",
}


def _plain_text(value) -> bool:
    return value is None or (
        isinstance(value, str)
        and len(value) <= 2048
        and (not value or value.isprintable())
    )


def _problem_dict(value, status: int) -> dict:
    if not isinstance(value, dict):
        return {}
    code, field = value.get("code"), value.get("field")
    if (
        not isinstance(code, str)
        or not _ERROR_CODE.fullmatch(code)
        or (
            "status" in value
            and (type(value["status"]) is not int or value["status"] != status)
        )
        or (
            field is not None
            and (not isinstance(field, str) or not _FIELD_NAME.fullmatch(field))
        )
        or not _plain_text(value.get("detail"))
        or not _plain_text(value.get("action"))
    ):
        return {}
    return value


class ClientError(Exception):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        status: int = 0,
        field: str | None = None,
        actual: Any = None,
        limit: Any = None,
        action: str | None = None,
    ):
        self.code, self.detail, self.status = code, detail, status
        self.field, self.actual, self.limit, self.action = field, actual, limit, action
        super().__init__(detail)

    @classmethod
    def from_problem(
        cls, status: int, body, *, fallback_code="http_error", retry_after=None
    ):
        """Use only the API problem shape and avoid displaying upstream failures verbatim."""
        problem = _problem_dict(body, status)
        code = problem.get("code", fallback_code)
        detail = problem.get("detail")
        if status >= 500 or not detail or detail == code.replace("_", " "):
            detail = _DOMAIN_DETAIL.get(code) or _STATUS_DETAIL.get(
                status, "The instance could not complete the request."
            )
        action = problem.get("action") or _DOMAIN_ACTION.get(code) or _STATUS_ACTION.get(status)
        if (
            code == "app_runtime_capacity"
            and status == 507
            and problem.get("field") == "slots"
        ):
            limit = problem.get("limit")
            if type(limit) is int and limit > 0:
                detail = f"The limit for running applications is {limit}."
                action = "Stop a running application before starting another."
        if status == 429 and retry_after and _RETRY_DELAY.fullmatch(retry_after):
            seconds = int(retry_after)
            if seconds:
                unit = "second" if seconds == 1 else "seconds"
                action = f"Wait at least {seconds} {unit} before trying again."
        return cls(
            code,
            detail,
            status=status,
            field=problem.get("field"),
            actual=problem.get("actual"),
            limit=problem.get("limit"),
            action=action,
        )

    @property
    def definitive_rejection(self) -> bool:
        return 400 <= self.status < 500 and self.code != "http_error"

    @property
    def action_label(self):
        return _ACTION_LABEL.get(self.action, self.action)

    def as_dict(self) -> dict:
        sensitive = self.field and any(
            word in self.field.lower()
            for word in ("password", "token", "secret", "authorization")
        )
        return {
            key: value
            for key, value in {
                "code": self.code,
                "detail": self.detail,
                "status": self.status,
                "field": self.field,
                "actual": "[redacted]" if sensitive else self.actual,
                "limit": self.limit,
                "action": self.action,
            }.items()
            if value is not None
        }

    @property
    def exit_code(self) -> int:
        if self.status in (401, 403):
            return 3
        if self.status in (404, 410):
            return 4
        if self.status == 409:
            return 5
        if self.status in (413, 422, 429, 507):
            return 6
        if self.code in ("transport_error", "timeout"):
            return 7
        return 2 if self.status < 500 else 1
