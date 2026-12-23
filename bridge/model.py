"""Translate the providers' list responses into comparable observations."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

Provider = Literal["github", "gitlab"]


class Problem(Exception):
    """A failure whose message may safely appear on the terminal."""


def require(condition: bool, message: str = "Invalid provider response") -> None:
    """Reject invalid input without including provider data in diagnostics."""
    if not condition:
        raise Problem(message)


def number(value: Any) -> int:
    """Validate a positive SQLite integer, excluding booleans."""
    require(type(value) is int and 0 < value < 2**63)
    return int(value)


def _utc(value: Any) -> str:
    require(
        isinstance(value, str)
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
            r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
            value,
        )
        is not None
    )
    moment = datetime.fromisoformat(value)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Run:
    """One observed attempt. Attempt zero denotes an unversioned list entry."""

    run_id: int
    attempt: int
    created: str
    updated: str
    status: str
    conclusion: str


_TERMINAL = {
    "success": "success",
    "failure": "failure",
    "cancelled": "canceled",
    "skipped": "skipped",
    "timed_out": "failure",
    "startup_failure": "failure",
    "neutral": "neutral",
    "action_required": "manual",
    "stale": "stale",
}
_GL_TERMINAL = {
    "success": "success",
    "failed": "failure",
    "canceled": "canceled",
    "skipped": "skipped",
}
_GL_ACTIVE = {
    "created",
    "waiting_for_resource",
    "preparing",
    "pending",
    "running",
    "scheduled",
    "canceling",
}
_GH_ACTIVE = {"queued", "in_progress", "requested", "waiting", "pending"}


def _state(provider: Provider, item: dict[str, Any]) -> tuple[str, str]:
    status = item["status"]
    require(isinstance(status, str) and bool(status))
    if provider == "gitlab":
        if status in _GL_TERMINAL:
            return "completed", _GL_TERMINAL[status]
        if status == "manual":
            return "manual", "manual"
        return ("pending", "pending") if status in _GL_ACTIVE else ("unknown", "unknown")
    result = item["conclusion"]
    require(result is None or isinstance(result, str))
    if status == "completed":
        return "completed", _TERMINAL.get(result, "unknown") if result else "unknown"
    if status in _GH_ACTIVE and result is None:
        return "pending", "pending"
    return "unknown", "unknown"


def parse_page(provider: Provider, project: int, data: Any, size: int) -> list[Run]:
    """Validate every row, including project identity, before returning any rows."""
    try:
        if provider == "github":
            require(isinstance(data, dict))
            data = data["workflow_runs"]
        require(isinstance(data, list) and len(data) <= size)
        runs = []
        for item in data:
            require(isinstance(item, dict))
            native = item["repository"]["id"] if provider == "github" else item["project_id"]
            require(number(native) == project, "Project ID mismatch")
            attempt = 0
            if provider == "github" and "run_attempt" in item:
                attempt = number(item["run_attempt"])
            created, updated = _utc(item["created_at"]), _utc(item["updated_at"])
            require(created <= updated)
            runs.append(
                Run(number(item["id"]), attempt, created, updated, *_state(provider, item))
            )
        return runs
    except (ValueError, TypeError, KeyError, OverflowError):
        raise Problem("Invalid run fields") from None
