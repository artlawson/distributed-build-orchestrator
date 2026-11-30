from __future__ import annotations

import pytest

from jobplanner.store import InMemoryStore

CHANGE_ID_A = "I" + "a1b2c3d4e5f60718293a4b5c6d7e8f9001122334"
CHANGE_ID_B = "I" + "deadbeefcafe0123456789abcdef0123456789ab"


def make_raw_event(**overrides) -> dict:
    base: dict = {
        "event_type": "change-updated",
        "change_id": CHANGE_ID_A,
        "revision": 1,
        "project": "platform/frameworks/base",
        "branch": "main",
        "build_target": "aosp_arm64-userdebug",
        "commit_sha": "a1b2c3d4e5f6",
        "author_email": "dev@example.com",
        "timestamp": "2026-11-06T12:00:00Z",
    }
    base.update(overrides)
    return base


@pytest.fixture
def raw_change_updated() -> dict:
    return make_raw_event()


@pytest.fixture
def raw_change_merged() -> dict:
    return make_raw_event(event_type="change-merged")


@pytest.fixture
def memory_store() -> InMemoryStore:
    return InMemoryStore()
