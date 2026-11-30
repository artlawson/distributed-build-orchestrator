"""Tests for jobplanner.planner.

Scope boundary: the prototype only *emits* retry-policy data per step (timeouts, max
attempts, retryable failure classes) - it does not execute jobs or simulate retries.
"Testing retries" here means asserting the emitted retry_policy/timeout fields are
correct per step type, not simulating actual job execution or retry attempts.
"""

from __future__ import annotations

import dataclasses
import json
import random
import threading
import time

import pytest

from jobplanner import planner as planner_module
from jobplanner.models import ChangeEvent
from jobplanner.planner import (
    ARTIFACT_PUBLISH_TIMEOUT_S,
    BUILD_TIMEOUT_CLEAN_S,
    BUILD_TIMEOUT_INCREMENTAL_S,
    CHECKOUT_TIMEOUT_S,
    INFRA_TRANSIENT,
    SMOKE_TEST_TIMEOUT_S,
    STATUS_UPDATE_TIMEOUT_S,
    build_steps,
    classify_revision,
    derive_plan_id,
    plan_event,
    plan_to_dict,
)
from jobplanner.store import InMemoryStore, JsonFileStore, StoredRevision

CHANGE_ID_A = "I" + "a1b2c3d4e5f60718293a4b5c6d7e8f9001122334"
CHANGE_ID_B = "I" + "deadbeefcafe0123456789abcdef0123456789ab"


def make_event(**overrides) -> ChangeEvent:
    base: dict = {
        "event_type": "change-updated",
        "change_id": CHANGE_ID_A,
        "revision": 1,
        "project": "platform/frameworks/base",
        "branch": "main",
        "build_target": "aosp_arm64-userdebug",
        "commit_sha": "a1b2c3d4e5f6",
        "build_type": "incremental",
        "author_email": "dev@example.com",
        "timestamp": "2026-11-06T12:00:00Z",
    }
    base.update(overrides)
    # Mirror validate_event(): merges default to (and require) a clean build.
    if base["event_type"] == "change-merged" and "build_type" not in overrides:
        base["build_type"] = "clean"
    return ChangeEvent(**base)


# --- derive_plan_id ---------------------------------------------------------------


def test_derive_plan_id_is_deterministic():
    a = derive_plan_id(CHANGE_ID_A, 1, "change-updated")
    b = derive_plan_id(CHANGE_ID_A, 1, "change-updated")
    assert a == b


def test_derive_plan_id_differs_by_change_id():
    a = derive_plan_id(CHANGE_ID_A, 1, "change-updated")
    b = derive_plan_id(CHANGE_ID_B, 1, "change-updated")
    assert a != b


def test_derive_plan_id_differs_by_revision():
    a = derive_plan_id(CHANGE_ID_A, 1, "change-updated")
    b = derive_plan_id(CHANGE_ID_A, 2, "change-updated")
    assert a != b


def test_derive_plan_id_differs_by_event_type():
    a = derive_plan_id(CHANGE_ID_A, 1, "change-updated")
    b = derive_plan_id(CHANGE_ID_A, 1, "change-merged")
    assert a != b


# --- plan_event / classify_revision ------------------------------------------------


def test_fresh_store_yields_active_with_no_supersede():
    store = InMemoryStore()
    plan = plan_event(make_event(), store)
    assert plan.status == "active"
    assert plan.supersedes_plan_id is None


def test_identical_event_replayed_is_a_duplicate():
    store = InMemoryStore()
    first = plan_event(make_event(), store)
    second = plan_event(make_event(), store)
    assert second.status == "duplicate"
    assert second.plan_id == first.plan_id
    assert second.supersedes_plan_id is None


def test_higher_revision_supersedes_the_prior_plan():
    store = InMemoryStore()
    first = plan_event(make_event(revision=1), store)
    second = plan_event(make_event(revision=2), store)
    assert second.status == "active"
    assert second.supersedes_plan_id == first.plan_id
    assert second.plan_id != first.plan_id


def test_lower_revision_is_stale_and_leaves_store_untouched():
    store = InMemoryStore()
    plan_event(make_event(revision=5), store)
    before = store.get_latest(CHANGE_ID_A)

    stale_plan = plan_event(make_event(revision=3), store)

    assert stale_plan.status == "stale"
    after = store.get_latest(CHANGE_ID_A)
    assert after == before


def test_same_revision_different_event_type_is_active_not_duplicate():
    store = InMemoryStore()
    updated = plan_event(make_event(event_type="change-updated", revision=3), store)
    merged = plan_event(make_event(event_type="change-merged", revision=3), store)
    assert merged.status == "active"
    assert merged.supersedes_plan_id == updated.plan_id


def test_timestamp_is_ignored_for_ordering():
    store = InMemoryStore()
    plan_event(make_event(revision=1, timestamp="2026-11-06T23:59:59Z"), store)
    # Higher revision but an earlier-looking/garbled timestamp - revision wins.
    second = plan_event(make_event(revision=2, timestamp="2000-01-01T00:00:00Z"), store)
    assert second.status == "active"


def test_classify_revision_directly_covers_all_branches():
    prior = StoredRevision(
        change_id=CHANGE_ID_A,
        revision=3,
        event_type="change-updated",
        plan_id="plan-x",
        recorded_at="2026-11-06T00:00:00+00:00",
    )
    same_type = make_event(revision=3, event_type="change-updated")
    diff_type = make_event(revision=3, event_type="change-merged")

    assert classify_revision(None, make_event(revision=1)) == "active"
    assert classify_revision(prior, make_event(revision=4)) == "active"
    assert classify_revision(prior, same_type) == "duplicate"
    assert classify_revision(prior, diff_type) == "active"
    assert classify_revision(prior, make_event(revision=2)) == "stale"

    merged_prior = dataclasses.replace(prior, event_type="change-merged")
    assert classify_revision(merged_prior, diff_type) == "duplicate"
    assert classify_revision(merged_prior, same_type) == "stale"
    assert classify_revision(merged_prior, make_event(revision=4)) == "stale"


# --- change-merged is terminal -----------------------------------------------------


def test_updated_rev3_then_merged_rev3_activates_the_merge():
    store = InMemoryStore()
    updated = plan_event(make_event(event_type="change-updated", revision=3), store)
    merged = plan_event(make_event(event_type="change-merged", revision=3), store)
    assert merged.status == "active"
    assert merged.supersedes_plan_id == updated.plan_id
    assert store.get_latest(CHANGE_ID_A).plan_id == merged.plan_id


def test_merged_rev3_then_updated_rev3_does_not_reactivate():
    store = InMemoryStore()
    merged = plan_event(make_event(event_type="change-merged", revision=3), store)
    late = plan_event(make_event(event_type="change-updated", revision=3), store)
    assert late.status == "stale"
    assert late.supersedes_plan_id is None
    assert store.get_latest(CHANGE_ID_A).plan_id == merged.plan_id


def test_merged_rev3_then_updated_rev4_does_not_reactivate():
    store = InMemoryStore()
    merged = plan_event(make_event(event_type="change-merged", revision=3), store)
    late = plan_event(make_event(event_type="change-updated", revision=4), store)
    assert late.status == "stale"
    assert store.get_latest(CHANGE_ID_A).plan_id == merged.plan_id


def test_duplicate_merge_event_is_duplicate_and_leaves_store_untouched():
    store = InMemoryStore()
    first = plan_event(make_event(event_type="change-merged", revision=3), store)
    before = store.get_latest(CHANGE_ID_A)
    second = plan_event(make_event(event_type="change-merged", revision=3), store)
    assert second.status == "duplicate"
    assert second.plan_id == first.plan_id
    assert store.get_latest(CHANGE_ID_A) == before


def test_merge_at_a_different_revision_after_merge_is_stale():
    store = InMemoryStore()
    plan_event(make_event(event_type="change-merged", revision=3), store)
    for revision in (2, 4):
        event = make_event(event_type="change-merged", revision=revision)
        late = plan_event(event, store)
        assert late.status == "stale"


# --- concurrent planning ------------------------------------------------------------


def test_concurrent_plan_event_never_overwrites_newer_state(tmp_path, monkeypatch):
    """Many deliveries for one change, in shuffled order, each planned from its own
    JsonFileStore instance (as separate CLI processes would be). classify_revision is
    slowed to widen the read-to-write window: without the store's atomic update, a
    lower revision that read an old prior would overwrite a higher one. With it, the
    final state is always the highest revision, and exactly one plan per revision
    is ever active."""
    real_classify = planner_module.classify_revision

    def slow_classify(prior, event):
        time.sleep(0.002)
        return real_classify(prior, event)

    monkeypatch.setattr(planner_module, "classify_revision", slow_classify)
    path = tmp_path / "store.json"
    revisions = list(range(1, 31)) * 2  # every revision delivered twice
    random.Random(1234).shuffle(revisions)
    results: list = []
    results_lock = threading.Lock()

    def deliver(revision):
        plan = plan_event(make_event(revision=revision), JsonFileStore(path))
        with results_lock:
            results.append(plan)

    threads = [threading.Thread(target=deliver, args=(r,)) for r in revisions]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    latest = JsonFileStore(path).get_latest(CHANGE_ID_A)
    assert latest.revision == max(revisions)
    newest = max(revisions)
    assert latest.plan_id == derive_plan_id(CHANGE_ID_A, newest, "change-updated")
    active_revisions = [p.revision for p in results if p.status == "active"]
    assert len(active_revisions) == len(set(active_revisions))


def test_concurrent_late_updates_never_reactivate_merged(tmp_path, monkeypatch):
    """Terminal-state check under concurrent delivery: a burst of late updates,
    including higher revisions, all classify as stale against the merged entry."""
    real_classify = planner_module.classify_revision

    def slow_classify(prior, event):
        time.sleep(0.002)
        return real_classify(prior, event)

    monkeypatch.setattr(planner_module, "classify_revision", slow_classify)
    path = tmp_path / "store.json"
    plan_event(make_event(event_type="change-merged", revision=3), JsonFileStore(path))

    def deliver(revision):
        plan_event(make_event(revision=revision), JsonFileStore(path))

    threads = [threading.Thread(target=deliver, args=(r,)) for r in range(1, 11)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    latest = JsonFileStore(path).get_latest(CHANGE_ID_A)
    assert latest.event_type == "change-merged"
    assert latest.revision == 3


# --- build_steps ---------------------------------------------------------------


def test_change_updated_step_order():
    steps = build_steps(make_event(event_type="change-updated"))
    assert [s.name for s in steps] == [
        "checkout",
        "build",
        "smoke_test",
        "result_publication",
        "status_update",
        "cleanup",
    ]


def test_change_merged_step_order():
    steps = build_steps(make_event(event_type="change-merged", build_type="clean"))
    assert [s.name for s in steps] == [
        "checkout",
        "build",
        "artifact_publication",
        "result_publication",
        "status_update",
        "cleanup",
    ]


def test_failure_path_run_conditions():
    # A build/test failure stops later work steps (including artifact
    # publication), but results, status and cleanup still run.
    expected = {
        "change-updated": {
            "checkout": "on_success",
            "build": "on_success",
            "smoke_test": "on_success",
            "result_publication": "always",
            "status_update": "always",
            "cleanup": "always",
        },
        "change-merged": {
            "checkout": "on_success",
            "build": "on_success",
            "artifact_publication": "on_success",
            "result_publication": "always",
            "status_update": "always",
            "cleanup": "always",
        },
    }
    for event_type, run_ifs in expected.items():
        steps = build_steps(make_event(event_type=event_type))
        assert {s.name: s.run_if for s in steps} == run_ifs


def test_trust_boundary_separation():
    steps = {s.name: s for s in build_steps(make_event(event_type="change-updated"))}

    for untrusted_name in ("build", "smoke_test"):
        step = steps[untrusted_name]
        assert step.trust == "untrusted"
        assert step.credential_ref is None

    for trusted_name in ("checkout", "result_publication", "status_update"):
        step = steps[trusted_name]
        assert step.trust == "trusted"
        assert step.credential_ref is not None

    assert steps["cleanup"].trust == "trusted"
    assert steps["cleanup"].credential_ref is None


def test_trust_boundary_separation_for_merged_artifact_publication():
    steps = {s.name: s for s in build_steps(make_event(event_type="change-merged"))}
    assert steps["artifact_publication"].trust == "trusted"
    assert steps["artifact_publication"].credential_ref is not None


def test_retry_policy_numbers_match_the_scenario_derived_table():
    event = make_event(event_type="change-updated", build_type="incremental")
    steps = {s.name: s for s in build_steps(event)}

    checkout = steps["checkout"].retry_policy
    assert checkout.timeout_seconds == CHECKOUT_TIMEOUT_S == 300
    assert checkout.max_attempts == 3
    assert checkout.retryable_failure_classes == (INFRA_TRANSIENT,)

    build = steps["build"].retry_policy
    assert build.timeout_seconds == BUILD_TIMEOUT_INCREMENTAL_S == 1500
    assert build.max_attempts == 2

    smoke = steps["smoke_test"].retry_policy
    assert smoke.timeout_seconds == SMOKE_TEST_TIMEOUT_S == 1200
    assert smoke.max_attempts == 2

    status = steps["status_update"].retry_policy
    assert status.timeout_seconds == STATUS_UPDATE_TIMEOUT_S == 120
    assert status.max_attempts == 5


def test_clean_build_uses_the_clean_timeout():
    event = make_event(event_type="change-merged", build_type="clean")
    steps = {s.name: s for s in build_steps(event)}
    assert steps["build"].retry_policy.timeout_seconds == BUILD_TIMEOUT_CLEAN_S == 4200


def test_artifact_publication_timeout():
    steps = {s.name: s for s in build_steps(make_event(event_type="change-merged"))}
    artifact_timeout = steps["artifact_publication"].retry_policy.timeout_seconds
    assert artifact_timeout == ARTIFACT_PUBLISH_TIMEOUT_S == 600


def test_no_step_is_retryable_on_deterministic_failures():
    for event_type in ("change-updated", "change-merged"):
        for step in build_steps(make_event(event_type=event_type)):
            assert "deterministic" not in step.retry_policy.retryable_failure_classes


# --- plan_to_dict / determinism ---------------------------------------------------


def test_plan_to_dict_is_json_round_trippable():
    store = InMemoryStore()
    plan = plan_event(make_event(), store)
    as_dict = plan_to_dict(plan)
    # dataclasses.asdict() keeps tuples (e.g. `steps`), but JSON has no tuple
    # type - round-tripping turns them into lists, so compare via json.dumps on
    # both sides (where tuples and lists serialize identically) rather than `==`
    # directly on the Python objects.
    round_tripped = json.loads(json.dumps(as_dict))
    assert json.dumps(round_tripped, sort_keys=True) == json.dumps(
        as_dict, sort_keys=True
    )


def test_identical_input_against_two_fresh_stores_is_byte_identical():
    plan_a = plan_event(make_event(), InMemoryStore())
    plan_b = plan_event(make_event(), InMemoryStore())
    assert json.dumps(plan_to_dict(plan_a), sort_keys=True) == json.dumps(
        plan_to_dict(plan_b), sort_keys=True
    )


# --- execution metadata / dispatch contract ---------------------------------------


def test_plan_carries_execution_metadata_from_the_event():
    event = make_event(build_type="clean")
    plan_dict = plan_to_dict(plan_event(event, InMemoryStore()))
    for field in ("project", "branch", "build_target", "commit_sha", "build_type"):
        assert plan_dict[field] == getattr(event, field)


def test_only_active_plans_are_marked_for_dispatch():
    store = InMemoryStore()
    first = plan_event(make_event(revision=2), store)
    duplicate = plan_event(make_event(revision=2), store)
    stale = plan_event(make_event(revision=1), store)
    assert (first.status, first.dispatch) == ("active", True)
    assert (duplicate.status, duplicate.dispatch) == ("duplicate", False)
    assert (stale.status, stale.dispatch) == ("stale", False)


# --- clean-only merges at the planner's own entry points --------------------------


def test_plan_event_rejects_incremental_merge_without_touching_the_store():
    store = InMemoryStore()
    event = make_event(event_type="change-merged", build_type="incremental")
    with pytest.raises(ValueError, match="clean"):
        plan_event(event, store)
    assert store.get_latest(event.change_id) is None


def test_build_steps_rejects_incremental_merge():
    with pytest.raises(ValueError, match="clean"):
        build_steps(make_event(event_type="change-merged", build_type="incremental"))
