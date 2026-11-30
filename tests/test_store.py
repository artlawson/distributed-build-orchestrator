from __future__ import annotations

import dataclasses
import json
import threading
import time
from typing import Any

import pytest

from jobplanner.store import (
    InMemoryStore,
    JsonFileStore,
    StoreCorruptError,
    StoredRevision,
)

CHANGE_ID = "I" + "a1b2c3d4e5f60718293a4b5c6d7e8f9001122334"


def _entry(**overrides: Any) -> StoredRevision:
    base = StoredRevision(
        change_id=CHANGE_ID,
        revision=1,
        event_type="change-updated",
        plan_id="plan-abc123",
        recorded_at="2026-11-06T12:00:00+00:00",
    )
    return dataclasses.replace(base, **overrides)


_STORE_FACTORIES = [lambda path: InMemoryStore(), lambda path: JsonFileStore(path)]


@pytest.mark.parametrize("store_factory", _STORE_FACTORIES)
def test_get_latest_unknown_change_id_is_none(tmp_path, store_factory):
    store = store_factory(tmp_path / "store.json")
    assert store.get_latest("unknown") is None


@pytest.mark.parametrize("store_factory", _STORE_FACTORIES)
def test_record_then_get_latest_round_trips(tmp_path, store_factory):
    store = store_factory(tmp_path / "store.json")
    entry = _entry()
    store.record(entry)
    assert store.get_latest(CHANGE_ID) == entry


@pytest.mark.parametrize("store_factory", _STORE_FACTORIES)
def test_record_twice_overwrites_to_the_newest(tmp_path, store_factory):
    store = store_factory(tmp_path / "store.json")
    store.record(_entry(revision=1, plan_id="plan-one"))
    store.record(_entry(revision=2, plan_id="plan-two"))
    latest = store.get_latest(CHANGE_ID)
    assert latest.revision == 2
    assert latest.plan_id == "plan-two"


def test_json_file_store_persists_across_separate_instances(tmp_path):
    path = tmp_path / "store.json"
    JsonFileStore(path).record(_entry())
    # A fresh instance at the same path simulates a second, separate CLI invocation.
    reloaded = JsonFileStore(path)
    assert reloaded.get_latest(CHANGE_ID) == _entry()


def test_json_file_store_missing_file_behaves_as_empty(tmp_path):
    path = tmp_path / "does-not-exist.json"
    store = JsonFileStore(path)
    assert store.get_latest(CHANGE_ID) is None


def test_json_file_store_raises_on_corrupt_json(tmp_path):
    path = tmp_path / "store.json"
    path.write_text("{not valid json")
    store = JsonFileStore(path)
    with pytest.raises(StoreCorruptError):
        store.get_latest(CHANGE_ID)


def test_json_file_store_raises_when_shape_is_wrong(tmp_path):
    path = tmp_path / "store.json"
    path.write_text('["this", "is", "a", "list", "not", "an", "object"]')
    store = JsonFileStore(path)
    with pytest.raises(StoreCorruptError):
        store.get_latest(CHANGE_ID)


# --- atomic update ----------------------------------------------------------------


@pytest.mark.parametrize("store_factory", _STORE_FACTORIES)
def test_update_passes_current_entry_and_writes_returned_entry(tmp_path, store_factory):
    store = store_factory(tmp_path / "store.json")
    store.record(_entry(revision=1))
    seen: list[StoredRevision | None] = []

    def bump(prior):
        seen.append(prior)
        return dataclasses.replace(prior, revision=prior.revision + 1), "bumped"

    assert store.update(CHANGE_ID, bump) == "bumped"
    assert seen == [_entry(revision=1)]
    assert store.get_latest(CHANGE_ID).revision == 2


@pytest.mark.parametrize("store_factory", _STORE_FACTORIES)
def test_update_returning_none_leaves_store_untouched(tmp_path, store_factory):
    path = tmp_path / "store.json"
    store = store_factory(path)
    assert store.update(CHANGE_ID, lambda prior: (None, prior)) is None
    assert store.get_latest(CHANGE_ID) is None
    if isinstance(store, JsonFileStore):
        assert not path.exists()


def test_json_file_store_update_serializes_concurrent_writers(tmp_path):
    """Each worker uses its own JsonFileStore instance (as separate CLI processes
    would) and does a read-modify-write increment. Without the file lock, two
    workers read the same revision and one increment is lost."""
    path = tmp_path / "store.json"
    JsonFileStore(path).record(_entry(revision=1))
    workers, per_worker = 8, 25

    def bump(prior):
        # Widen the race window so a missing lock would reliably lose updates.
        time.sleep(0.0005)
        return dataclasses.replace(prior, revision=prior.revision + 1), None

    def work():
        store = JsonFileStore(path)
        for _ in range(per_worker):
            store.update(CHANGE_ID, bump)

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final = JsonFileStore(path).get_latest(CHANGE_ID)
    assert final.revision == 1 + workers * per_worker


def test_non_utf8_store_file_raises_store_corrupt_error(tmp_path):
    path = tmp_path / "store.json"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(StoreCorruptError):
        JsonFileStore(path).get_latest("anything")


def _store_with_record(tmp_path, **overrides):
    record = {
        "change_id": "Iabc",
        "revision": 1,
        "event_type": "change-updated",
        "plan_id": "plan-0123456789abcdef",
        "recorded_at": "2026-11-06T12:00:00+00:00",
    }
    record.update(overrides)
    record = {k: v for k, v in record.items() if v is not _MISSING}
    path = tmp_path / "store.json"
    path.write_text(json.dumps({"Iabc": record}))
    return JsonFileStore(path)


_MISSING = object()


@pytest.mark.parametrize(
    "overrides",
    [
        {"revision": "invalid"},
        {"revision": True},
        {"revision": 0},
        {"revision": None},
        {"event_type": "change-abandoned"},
        {"plan_id": None},
        {"plan_id": ""},
        {"recorded_at": 5},
        {"change_id": "Iother"},
        {"plan_id": _MISSING},
        {"unexpected": "field"},
    ],
)
def test_malformed_stored_record_raises_store_corrupt_error(tmp_path, overrides):
    store = _store_with_record(tmp_path, **overrides)
    with pytest.raises(StoreCorruptError):
        store.get_latest("Iabc")


def test_well_formed_stored_record_loads(tmp_path):
    entry = _store_with_record(tmp_path).get_latest("Iabc")
    assert entry is not None
    assert entry.revision == 1
