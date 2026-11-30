from __future__ import annotations

import re
from dataclasses import dataclass

from jobplanner.models import ChangeEvent

CHANGE_ID_RE = re.compile(r"^I[0-9a-f]{40}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
VALID_EVENT_TYPES = ("change-updated", "change-merged")
VALID_BUILD_TYPES = ("clean", "incremental")

# change-merged always uses a clean build (an explicit "incremental" is rejected):
# a versioned, released artifact needs a from-scratch verifiable build rather than
# inheriting whatever incremental cache produced the pre-merge smoke-test build.
_DEFAULT_BUILD_TYPE = {
    "change-updated": "incremental",
    "change-merged": "clean",
}


@dataclass(frozen=True)
class FieldError:
    field: str
    message: str


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    event: ChangeEvent | None
    errors: tuple[FieldError, ...]


def _require_str(raw: dict, field: str, errors: list[FieldError]) -> str | None:
    value = raw.get(field)
    if not isinstance(value, str) or not value.strip():
        msg = f"'{field}' is required and must be a non-empty string"
        errors.append(FieldError(field, msg))
        return None
    return value


def validate_event(raw: object) -> ValidationResult:
    errors: list[FieldError] = []

    if not isinstance(raw, dict):
        return ValidationResult(
            ok=False,
            event=None,
            errors=(FieldError("root", "event must be a JSON object"),),
        )

    event_type = raw.get("event_type")
    if event_type not in VALID_EVENT_TYPES:
        errors.append(
            FieldError(
                "event_type",
                f"must be one of {VALID_EVENT_TYPES}, got {event_type!r}",
            )
        )
        event_type = None

    change_id = _require_str(raw, "change_id", errors)
    if change_id is not None and not CHANGE_ID_RE.match(change_id):
        errors.append(
            FieldError(
                "change_id",
                "must match Gerrit Change-Id shape '^I[0-9a-f]{40}$'",
            )
        )

    revision_raw = raw.get("revision")
    revision: int | None = None
    if not isinstance(revision_raw, int) or isinstance(revision_raw, bool):
        errors.append(FieldError("revision", f"must be an int, got {revision_raw!r}"))
    elif revision_raw <= 0:
        errors.append(FieldError("revision", "must be a positive integer"))
    else:
        revision = revision_raw

    project = _require_str(raw, "project", errors)
    branch = _require_str(raw, "branch", errors)
    build_target = _require_str(raw, "build_target", errors)

    commit_sha = _require_str(raw, "commit_sha", errors)
    if commit_sha is not None and not COMMIT_SHA_RE.match(commit_sha):
        errors.append(FieldError("commit_sha", "must be a hex string, 7-40 characters"))

    build_type_raw = raw.get("build_type")
    build_type: str | None = None
    if build_type_raw is None:
        if event_type is not None:
            build_type = _DEFAULT_BUILD_TYPE[event_type]
    elif build_type_raw not in VALID_BUILD_TYPES:
        msg = f"must be one of {VALID_BUILD_TYPES}, got {build_type_raw!r}"
        errors.append(FieldError("build_type", msg))
    elif event_type == "change-merged" and build_type_raw != "clean":
        msg = "change-merged always uses a clean build; 'incremental' is not allowed"
        errors.append(FieldError("build_type", msg))
    else:
        build_type = build_type_raw

    author_email = raw.get("author_email")
    if author_email is not None and not isinstance(author_email, str):
        errors.append(FieldError("author_email", "must be a string if present"))
        author_email = None

    timestamp = raw.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, str):
        errors.append(FieldError("timestamp", "must be a string if present"))
        timestamp = None

    if errors:
        return ValidationResult(ok=False, event=None, errors=tuple(errors))

    assert event_type is not None
    assert change_id is not None
    assert revision is not None
    assert project is not None
    assert branch is not None
    assert build_target is not None
    assert commit_sha is not None
    assert build_type is not None

    event = ChangeEvent(
        event_type=event_type,  # type: ignore[arg-type]
        change_id=change_id,
        revision=revision,
        project=project,
        branch=branch,
        build_target=build_target,
        commit_sha=commit_sha,
        build_type=build_type,  # type: ignore[arg-type]
        author_email=author_email,
        timestamp=timestamp,
    )
    return ValidationResult(ok=True, event=event, errors=())
