"""Trusted status publisher: the last gate before a result reaches the
code-review platform.

A plan can be superseded at any point while it runs (a new revision is pushed,
or the change merges). Cancellation is cooperative and best-effort (see
docs/architecture.md section 4), so a superseded plan may still reach
`status_update`. The publisher therefore re-reads the store *immediately* before
posting and suppresses the update unless this plan is still the change's
latest, so a developer who pushed revision 2 shouldn't see revision 1's
"smoke test passed" land after the fact (barring the small window below).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from jobplanner.models import Plan
from jobplanner.store import PlanStore

PublishOutcome = Literal["posted", "suppressed"]


def is_plan_current(plan: Plan, store: PlanStore) -> bool:
    """True iff the store's latest entry for this change is this exact plan.

    Compares plan_id rather than revision so that a same-revision
    change-updated -> change-merged transition also retires the pre-merge plan.
    A redelivered (duplicate) plan shares the stored plan_id and so counts as
    current; a stale or superseded one does not.
    """
    latest = store.get_latest(plan.change_id)
    return latest is not None and latest.plan_id == plan.plan_id


def publish_status(
    plan: Plan, store: PlanStore, post: Callable[[Plan], None]
) -> PublishOutcome:
    """Post `plan`'s status via `post` only if the plan is still current.

    The currency check is deliberately the last thing before the outbound call,
    with nothing in between, so the window in which a newer revision can land
    unseen is just the gap between the store read and the platform API call.
    That gap can't be closed entirely - the post is an external side effect the
    store can't transact over. A status that slips through stays visible until
    the newer plan finishes and posts its own status, which may take a full
    build-and-test cycle.
    """
    if not is_plan_current(plan, store):
        return "suppressed"
    post(plan)
    return "posted"
