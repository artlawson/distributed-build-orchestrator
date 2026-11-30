from __future__ import annotations

from jobplanner.models import ChangeEvent, Plan
from jobplanner.planner import plan_event
from jobplanner.publisher import is_plan_current, publish_status
from jobplanner.store import InMemoryStore, PlanStore

CHANGE_ID = "I" + "a1b2c3d4e5f60718293a4b5c6d7e8f9001122334"


def make_event(**overrides) -> ChangeEvent:
    base: dict = {
        "event_type": "change-updated",
        "change_id": CHANGE_ID,
        "revision": 1,
        "project": "platform/frameworks/base",
        "branch": "main",
        "build_target": "aosp_arm64-userdebug",
        "commit_sha": "a1b2c3d4e5f6",
        "build_type": "incremental",
    }
    base.update(overrides)
    # Mirror validate_event(): merges default to (and require) a clean build.
    if base["event_type"] == "change-merged" and "build_type" not in overrides:
        base["build_type"] = "clean"
    return ChangeEvent(**base)


class RecordingPoster:
    def __init__(self) -> None:
        self.posted: list[str] = []

    def __call__(self, plan: Plan) -> None:
        self.posted.append(plan.plan_id)


def test_current_plan_is_posted():
    store = InMemoryStore()
    plan = plan_event(make_event(), store)
    poster = RecordingPoster()
    assert publish_status(plan, store, poster) == "posted"
    assert poster.posted == [plan.plan_id]


def test_plan_superseded_by_newer_revision_is_suppressed():
    store = InMemoryStore()
    old = plan_event(make_event(revision=1), store)
    plan_event(make_event(revision=2), store)
    poster = RecordingPoster()
    assert publish_status(old, store, poster) == "suppressed"
    assert poster.posted == []


def test_pre_merge_plan_is_suppressed_once_same_revision_merges():
    store = InMemoryStore()
    updated = plan_event(make_event(event_type="change-updated", revision=3), store)
    plan_event(make_event(event_type="change-merged", revision=3), store)
    assert not is_plan_current(updated, store)


def test_stale_plan_is_suppressed():
    store = InMemoryStore()
    plan_event(make_event(revision=5), store)
    stale = plan_event(make_event(revision=3), store)
    assert stale.status == "stale"
    assert publish_status(stale, store, RecordingPoster()) == "suppressed"


def test_duplicate_delivery_shares_plan_id_and_counts_as_current():
    store = InMemoryStore()
    plan_event(make_event(), store)
    dup = plan_event(make_event(), store)
    assert dup.status == "duplicate"
    assert is_plan_current(dup, store)


def test_plan_with_no_stored_entry_is_not_current():
    planning_store = InMemoryStore()
    plan = plan_event(make_event(), planning_store)
    assert not is_plan_current(plan, InMemoryStore())


def test_currency_is_checked_at_post_time_not_at_plan_time():
    """The check must read the store when publish_status runs: a plan that was
    current when it was dispatched but superseded while it ran is suppressed."""
    store = InMemoryStore()
    plan = plan_event(make_event(revision=1), store)
    assert is_plan_current(plan, store)  # current at dispatch
    plan_event(make_event(revision=2), store)  # new patchset lands mid-run
    assert publish_status(plan, store, RecordingPoster()) == "suppressed"


def test_check_is_the_last_store_read_before_posting():
    """No store write may slip in between the currency check and the post; this
    asserts the post happens directly after a read that saw this plan as latest."""
    events: list[str] = []
    inner = InMemoryStore()
    plan = plan_event(make_event(), inner)

    class TracingStore:
        def get_latest(self, change_id):
            events.append("read")
            return inner.get_latest(change_id)

        def record(self, entry):
            inner.record(entry)

        def update(self, change_id, fn):
            return inner.update(change_id, fn)

    store: PlanStore = TracingStore()
    publish_status(plan, store, lambda p: events.append("post"))
    assert events == ["read", "post"]
