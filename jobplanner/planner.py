from __future__ import annotations

import hashlib
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Literal

from jobplanner.models import ChangeEvent, Plan, PlanStatus, RetryPolicy, Step
from jobplanner.store import PlanStore, StoredRevision

INFRA_TRANSIENT = "infra_transient"
DETERMINISTIC = "deterministic"

# Timeouts below are the scenario's own stated durations plus a buffer, not
# arbitrary numbers. Only infra_transient failures (worker preemption, network
# blips, a step hitting its own timeout) are retryable - a deterministic failure
# (compile error, failing test) is never retried, since redoing a real code
# defect burns worker-minutes and delays feedback without changing the outcome.
CHECKOUT_TIMEOUT_S = 300
BUILD_TIMEOUT_CLEAN_S = 4200  # 60 min stated clean-build time + ~17% buffer
BUILD_TIMEOUT_INCREMENTAL_S = 1500  # 20 min stated upper bound + 25% buffer
SMOKE_TEST_TIMEOUT_S = 1200  # 15 min stated + ~33% buffer
RESULT_PUBLISH_TIMEOUT_S = 300
ARTIFACT_PUBLISH_TIMEOUT_S = 600  # copy + sign artifacts; the 80GB tree stays on the VM
STATUS_UPDATE_TIMEOUT_S = 120
CLEANUP_TIMEOUT_S = 180

_INFRA_RETRYABLE = (INFRA_TRANSIENT,)


def derive_plan_id(change_id: str, revision: int, event_type: str) -> str:
    """Deterministic identifier: identical (change_id, revision, event_type)
    always yields the same plan_id, which is what makes duplicate delivery safe
    to replay. A random UUID per call was considered and rejected - it would
    mint a "new" id for identical content on every redelivery, defeating
    idempotency by construction.
    """
    digest = hashlib.sha256(
        f"{change_id}|{revision}|{event_type}".encode()
    ).hexdigest()
    return f"plan-{digest[:16]}"


def _build_timeout(build_type: str) -> int:
    if build_type == "clean":
        return BUILD_TIMEOUT_CLEAN_S
    return BUILD_TIMEOUT_INCREMENTAL_S


def _checkout_step() -> Step:
    return Step(
        name="checkout",
        trust="trusted",
        credential_ref="scm-read-token",
        description=(
            "Trusted side fetches the proposed change's source with a "
            "short-lived, read-only SCM token and stages a per-job source "
            "bundle; the untrusted worker only receives a signed read URL for "
            "that bundle. Reads bytes only - never executes the change's code."
        ),
        retry_policy=RetryPolicy(
            max_attempts=3,
            timeout_seconds=CHECKOUT_TIMEOUT_S,
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=5,
            backoff_multiplier=2.0,
        ),
    )


def _build_step(build_type: str) -> Step:
    return Step(
        name="build",
        trust="untrusted",
        credential_ref=None,
        description=(
            f"Compile the affected Android target ({build_type} build). "
            "Executes the change's own code - holds no privileged credentials, "
            "only scoped, expiring signed URLs for its own job prefix."
        ),
        retry_policy=RetryPolicy(
            max_attempts=2,
            timeout_seconds=_build_timeout(build_type),
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=30,
            backoff_multiplier=2.0,
        ),
    )


def _smoke_test_step() -> Step:
    return Step(
        name="smoke_test",
        trust="untrusted",
        credential_ref=None,
        description=(
            "Run the automated Android smoke test against the build output "
            "on a compute-intensive test worker. Executes the change's own "
            "code - no privileged credentials, only its job's signed URLs."
        ),
        retry_policy=RetryPolicy(
            max_attempts=2,
            timeout_seconds=SMOKE_TEST_TIMEOUT_S,
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=30,
            backoff_multiplier=2.0,
        ),
    )


def _result_publication_step() -> Step:
    return Step(
        name="result_publication",
        trust="trusted",
        credential_ref="result-storage-token",
        description=(
            "Trusted side copies build logs (and, for updates, smoke-test "
            "results) from the job's staging prefix to durable storage so the "
            "status update can link to them. Runs after a failed build or "
            "smoke test too, "
            "publishing whatever logs and results exist. Also attempted for a "
            "superseded or cancelled plan (best-effort: only outputs the worker "
            "managed to upload), whose status update is suppressed."
        ),
        retry_policy=RetryPolicy(
            max_attempts=3,
            timeout_seconds=RESULT_PUBLISH_TIMEOUT_S,
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=5,
            backoff_multiplier=2.0,
        ),
        run_if="always",
    )


def _artifact_publication_step() -> Step:
    return Step(
        name="artifact_publication",
        trust="trusted",
        credential_ref="artifact-publish-token",
        description=(
            "Validate, sign and publish the release artifacts the worker staged "
            "(selected outputs, not the 80GB build tree). Runs only after a "
            "successful merge build."
        ),
        retry_policy=RetryPolicy(
            max_attempts=3,
            timeout_seconds=ARTIFACT_PUBLISH_TIMEOUT_S,
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=10,
            backoff_multiplier=2.0,
        ),
    )


def _status_update_step() -> Step:
    return Step(
        name="status_update",
        trust="trusted",
        credential_ref="code-review-status-token",
        description=(
            "Report pass or fail status back to the code-review platform "
            "with links to logs and results; a failed build or test still "
            "posts a failed status. The trusted publisher re-checks "
            "that this plan is still the change's latest immediately before "
            "posting, and suppresses the update if it has been superseded. "
            "Cheap and critical for developer feedback - retried aggressively."
        ),
        retry_policy=RetryPolicy(
            max_attempts=5,
            timeout_seconds=STATUS_UPDATE_TIMEOUT_S,
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=2,
            backoff_multiplier=2.0,
        ),
        run_if="always",
    )


def _cleanup_step() -> Step:
    return Step(
        name="cleanup",
        trust="trusted",
        credential_ref=None,
        description=(
            "Delete the worker VM and its disks, and delete the job's staged "
            "input so its signed download URLs have nothing left to serve "
            "(upload URLs can't be revoked and lapse at expiry). Always runs "
            "regardless of upstream step outcomes; best-effort."
        ),
        retry_policy=RetryPolicy(
            max_attempts=3,
            timeout_seconds=CLEANUP_TIMEOUT_S,
            retryable_failure_classes=_INFRA_RETRYABLE,
            backoff_initial_seconds=5,
            backoff_multiplier=2.0,
        ),
        run_if="always",
    )


def _require_clean_merge(event: ChangeEvent) -> None:
    """Merges always build clean. validate_event() already rejects an explicit
    "incremental" merge; this guards the planner's own entry points against a
    directly constructed ChangeEvent that bypassed validation."""
    if event.event_type == "change-merged" and event.build_type != "clean":
        msg = f"change-merged requires build_type 'clean', got {event.build_type!r}"
        raise ValueError(msg)


def build_steps(event: ChangeEvent) -> tuple[Step, ...]:
    _require_clean_merge(event)
    if event.event_type == "change-updated":
        return (
            _checkout_step(),
            _build_step(event.build_type),
            _smoke_test_step(),
            _result_publication_step(),
            _status_update_step(),
            _cleanup_step(),
        )
    # change-merged
    return (
        _checkout_step(),
        _build_step(event.build_type),
        # Before result_publication, so that its on_success condition depends
        # only on checkout and build, not on log copying.
        _artifact_publication_step(),
        _result_publication_step(),
        _status_update_step(),
        _cleanup_step(),
    )


def classify_revision(
    prior: StoredRevision | None, event: ChangeEvent
) -> Literal["active", "duplicate", "stale"]:
    """Ordering is decided solely by the platform-provided `revision` integer -
    never by `timestamp`. Wall-clock time is informational/logging-only: clock
    skew and at-least-once redelivery make it an unsound ordering signal,
    whereas `revision` is a value the platform itself increments monotonically
    per change.

    `stale` covers every event that must not become the change's latest plan:
    a lower revision, or anything arriving after the change has merged.
    """
    if prior is not None and prior.event_type == "change-merged":
        # Merged is terminal for a change_id: nothing reactivates it, not even a
        # change-updated at the same or a higher revision (Gerrit rejects new
        # patchsets on a merged change, so such an event is a late or anomalous
        # delivery). Only an exact redelivery of the merge itself is recognized.
        if event.event_type == "change-merged" and event.revision == prior.revision:
            return "duplicate"
        return "stale"
    if prior is None or event.revision > prior.revision:
        return "active"
    if event.revision == prior.revision:
        if event.event_type == prior.event_type:
            return "duplicate"
        # Same revision, different event_type (e.g. change-updated rev 3
        # already active, then change-merged rev 3 arrives - Gerrit merges the
        # last patchset, so this is a real transition, not an anomaly).
        return "active"
    return "stale"


def plan_event(event: ChangeEvent, store: PlanStore) -> Plan:
    # Built (and the clean-merge rule checked) before the store is touched, so an
    # invalid event never mutates stored state.
    steps = build_steps(event)
    plan_id = derive_plan_id(event.change_id, event.revision, event.event_type)

    ## applies classification result
    def decide(
        prior: StoredRevision | None,
    ) -> tuple[StoredRevision | None, tuple[PlanStatus, str | None]]:
        status = classify_revision(prior, event)
        if status != "active":
            # duplicate/stale events never mutate stored state.
            return None, (status, None)
        entry = StoredRevision(
            change_id=event.change_id,
            revision=event.revision,
            event_type=event.event_type,
            plan_id=plan_id,
            recorded_at=datetime.now(UTC).isoformat(),
        )
        return entry, (status, prior.plan_id if prior is not None else None)

    # Classification and the write happen inside one atomic store update, so a
    # concurrent delivery for the same change can't read the same prior between
    # our read and our write (which would let both claim to be latest).
    status, supersedes_plan_id = store.update(event.change_id, decide)

    return Plan(
        plan_id=plan_id,
        change_id=event.change_id,
        revision=event.revision,
        event_type=event.event_type,
        project=event.project,
        branch=event.branch,
        build_target=event.build_target,
        commit_sha=event.commit_sha,
        build_type=event.build_type,
        status=status,
        dispatch=status == "active",
        supersedes_plan_id=supersedes_plan_id,
        steps=steps,
    )


def plan_to_dict(plan: Plan) -> dict:
    return asdict(plan)
