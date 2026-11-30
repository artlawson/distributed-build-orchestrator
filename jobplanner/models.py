from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

EventType = Literal["change-updated", "change-merged"]
BuildType = Literal["clean", "incremental"]
TrustLevel = Literal["trusted", "untrusted"]
PlanStatus = Literal["active", "duplicate", "stale"]
# When a step runs, judged after each earlier step has used up its own retries:
# "on_success" - only if every earlier step succeeded (a compile error or failed
#   smoke test therefore stops build/test, and artifact publication);
# "always" - regardless of earlier outcomes (publish what logs/results exist,
#   post the pass/fail status, clean up).
RunCondition = Literal["on_success", "always"]


@dataclass(frozen=True)
class ChangeEvent:
    event_type: EventType
    change_id: str
    revision: int
    project: str
    branch: str
    build_target: str
    commit_sha: str
    build_type: BuildType
    author_email: str | None = None
    timestamp: str | None = None


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int
    timeout_seconds: int
    retryable_failure_classes: tuple[str, ...]
    backoff_initial_seconds: int
    backoff_multiplier: float


@dataclass(frozen=True)
class Step:
    name: str
    trust: TrustLevel
    credential_ref: str | None
    description: str
    retry_policy: RetryPolicy
    run_if: RunCondition = "on_success"


@dataclass(frozen=True)
class Plan:
    plan_id: str
    change_id: str
    revision: int
    event_type: EventType
    # Execution inputs a dispatcher needs; all copied from the validated event,
    # so the plan stays a deterministic function of input + prior store state.
    project: str
    branch: str
    build_target: str
    commit_sha: str
    build_type: BuildType
    status: PlanStatus
    # True only for `active` plans. `duplicate` and `stale` plans are reported
    # (so callers can see why nothing happened) but must not be executed.
    dispatch: bool
    supersedes_plan_id: str | None
    steps: tuple[Step, ...]
