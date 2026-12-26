"""Pure business rules: no I/O, shared by both storage approaches."""

import hashlib
import json
import re
import uuid

from .errors import Invalid, InvalidTransition, VersionConflict

# Which status changes are legal. This is a product decision: edit to taste.
TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"in_progress", "closed"}),
    "in_progress": frozenset({"open", "done", "closed"}),
    "done": frozenset(),  # final: a regression is a new issue linked to this one
    "closed": frozenset({"open"}),
}

MAX_TITLE = 200
MAX_DESCRIPTION = 10_000
MAX_PAGE = 100
DEFAULT_PAGE = 25

_PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_IDEMPOTENCY_KEY = re.compile(r"[\x21-\x7e]{1,255}")


def check_transition(current: str, expected_version: int, version: int, new: str) -> None:
    # Version first: a stale caller's view of `current` can't be trusted.
    if expected_version != version:
        raise VersionConflict(f"expected version {expected_version}, current is {version}")
    if new not in TRANSITIONS[current]:
        raise InvalidTransition(f"cannot move from {current} to {new}")


def project_id(value: str) -> str:
    if not _PROJECT_ID.fullmatch(value):
        raise Invalid("malformed project id")
    return value


def issue_id(value: object) -> str:
    try:
        if not isinstance(value, str):
            raise ValueError
        return str(uuid.UUID(value))
    except ValueError:
        raise Invalid("malformed issue id") from None


def idempotency_key(value: str | None) -> str:
    if value is None or not _IDEMPOTENCY_KEY.fullmatch(value):
        raise Invalid("Idempotency-Key must be 1-255 printable ASCII characters")
    return value


def _text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise Invalid(f"{name} must be a string")
    if len(value) > limit:
        raise Invalid(f"{name} exceeds {limit} characters")
    # PostgreSQL rejects NUL, and lone surrogates cannot be encoded as UTF-8.
    if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
        raise Invalid(f"{name} contains unsupported characters")
    return value


def _object(body: object, allowed: set[str]) -> dict:
    if not isinstance(body, dict):
        raise Invalid("body must be a JSON object")
    if unknown := set(body) - allowed:
        raise Invalid(f"unknown fields: {', '.join(sorted(unknown))[:200]}")
    return body


def new_issue(body: object) -> tuple[str, str, str | None]:
    body = _object(body, {"title", "description", "regressionOf"})
    title = _text(body.get("title"), "title", MAX_TITLE).strip()
    if not title:
        raise Invalid("title is required")
    description = _text(body.get("description", ""), "description", MAX_DESCRIPTION)
    origin = body.get("regressionOf")
    if origin is not None:
        origin = issue_id(origin)
    return title, description, origin


def status_change(body: object) -> str:
    status = _object(body, {"status"}).get("status")
    if not isinstance(status, str) or status not in TRANSITIONS:
        raise Invalid(f"status must be one of: {', '.join(TRANSITIONS)}")
    return status


def expected_version(value: str | None) -> int:
    if value is None or not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise Invalid("expected version must be a positive integer")
    return int(value)


def page_size(value: str | None) -> int:
    if value is None:
        return DEFAULT_PAGE
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= MAX_PAGE:
        raise Invalid(f"limit must be between 1 and {MAX_PAGE}")
    return int(value)


def fingerprint(title: str, description: str, regression_of: str | None = None) -> str:
    """Identifies a create payload, so a reused key with new content is caught."""
    canonical = json.dumps([title, description] + ([regression_of] if regression_of else []))
    return hashlib.sha256(canonical.encode()).hexdigest()
