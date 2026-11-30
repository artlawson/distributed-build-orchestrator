from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jobplanner.cli import EXIT_OK, EXIT_OPERATIONAL_ERROR, EXIT_VALIDATION_ERROR, run

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"


def test_happy_path_against_example_event(tmp_path):
    store_path = tmp_path / "store.json"
    exit_code, output = run(
        [str(EXAMPLES_DIR / "change-updated.json"), "--store", str(store_path)]
    )
    assert exit_code == EXIT_OK
    assert output["status"] == "active"
    assert output["plan_id"]


def test_missing_required_argument_does_not_raise_systemexit():
    # argparse's own default behavior is sys.exit(2) + a stderr print on bad
    # CLI args - that would break run()'s "no printing, no process exit" contract.
    # No event_path at all:
    exit_code, output = run([])
    assert exit_code == EXIT_OPERATIONAL_ERROR
    assert "error" in output


def test_unknown_flag_does_not_raise_systemexit(tmp_path):
    exit_code, output = run(
        [str(EXAMPLES_DIR / "change-updated.json"), "--not-a-real-flag"]
    )
    assert exit_code == EXIT_OPERATIONAL_ERROR
    assert "error" in output


def test_nonexistent_event_file_is_an_operational_error(tmp_path):
    store_path = tmp_path / "store.json"
    missing_path = tmp_path / "missing.json"
    exit_code, output = run([str(missing_path), "--store", str(store_path)])
    assert exit_code == EXIT_OPERATIONAL_ERROR
    assert "error" in output


def test_malformed_json_syntax_is_an_operational_error(tmp_path):
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json at all")
    store_path = tmp_path / "store.json"
    exit_code, output = run([str(bad_file), "--store", str(store_path)])
    assert exit_code == EXIT_OPERATIONAL_ERROR
    assert "error" in output


def test_invalid_event_is_a_validation_error_with_no_traceback(tmp_path):
    store_path = tmp_path / "store.json"
    exit_code, output = run(
        [str(EXAMPLES_DIR / "invalid-event.json"), "--store", str(store_path)]
    )
    assert exit_code == EXIT_VALIDATION_ERROR
    assert "errors" in output
    assert len(output["errors"]) > 0
    for error in output["errors"]:
        assert "field" in error
        assert "message" in error
    # No traceback-shaped keys ever leak into the structured output.
    assert "traceback" not in output
    assert "Traceback" not in str(output)


def test_duplicate_delivery_across_two_separate_invocations(tmp_path):
    store_path = tmp_path / "store.json"
    args = [str(EXAMPLES_DIR / "change-updated.json"), "--store", str(store_path)]

    first_exit, first_output = run(args)
    second_exit, second_output = run(args)

    assert first_exit == EXIT_OK
    assert second_exit == EXIT_OK
    assert first_output["status"] == "active"
    assert second_output["status"] == "duplicate"
    assert second_output["plan_id"] == first_output["plan_id"]


def test_newer_revision_supersedes_across_two_separate_invocations(tmp_path):
    store_path = tmp_path / "store.json"

    first_exit, first_output = run(
        [str(EXAMPLES_DIR / "change-updated.json"), "--store", str(store_path)]
    )
    new_revision_path = EXAMPLES_DIR / "change-updated-new-revision.json"
    second_exit, second_output = run(
        [str(new_revision_path), "--store", str(store_path)]
    )

    assert first_exit == EXIT_OK
    assert second_exit == EXIT_OK
    assert first_output["status"] == "active"
    assert second_output["status"] == "active"
    assert second_output["supersedes_plan_id"] == first_output["plan_id"]
    assert second_output["plan_id"] != first_output["plan_id"]


def test_full_lifecycle_update_duplicate_supersede_merge(tmp_path):
    store = ["--store", str(tmp_path / "store.json")]
    statuses = []
    plan_ids = []
    for name in (
        "change-updated.json",
        "change-updated.json",
        "change-updated-new-revision.json",
        "change-merged.json",
    ):
        exit_code, output = run([str(EXAMPLES_DIR / name), *store])
        assert exit_code == EXIT_OK
        statuses.append((output["status"], output["dispatch"]))
        plan_ids.append((output["plan_id"], output["supersedes_plan_id"]))
    assert statuses == [
        ("active", True),
        ("duplicate", False),
        ("active", True),
        ("active", True),
    ]
    # The merge supersedes the latest pre-merge plan (revision 2).
    assert plan_ids[3][1] == plan_ids[2][0]


# --- filesystem errors: exit 2 with a structured error, never a traceback ---------


def _assert_operational_error(exit_code, output):
    assert exit_code == EXIT_OPERATIONAL_ERROR
    assert set(output) == {"error"}


def test_store_path_that_is_a_directory_is_an_operational_error(tmp_path):
    store_dir = tmp_path / "store_dir"
    store_dir.mkdir()
    args = [str(EXAMPLES_DIR / "change-updated.json"), "--store", str(store_dir)]
    _assert_operational_error(*run(args))


def test_store_parent_that_is_a_file_is_an_operational_error(tmp_path):
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("")
    store = str(not_a_dir / "store.json")
    _assert_operational_error(
        *run([str(EXAMPLES_DIR / "change-updated.json"), "--store", store])
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_store_directory_is_an_operational_error(tmp_path):
    read_only = tmp_path / "ro"
    read_only.mkdir()
    read_only.chmod(0o555)
    try:
        store = str(read_only / "store.json")
        _assert_operational_error(
            *run([str(EXAMPLES_DIR / "change-updated.json"), "--store", store])
        )
    finally:
        read_only.chmod(0o755)


def test_non_utf8_event_file_is_an_operational_error(tmp_path):
    event = tmp_path / "event.json"
    event.write_bytes(b"\xff\xfe")
    store = str(tmp_path / "store.json")
    _assert_operational_error(*run([str(event), "--store", store]))


def test_non_utf8_store_file_is_an_operational_error(tmp_path):
    store = tmp_path / "store.json"
    store.write_bytes(b"\xff\xfe")
    _assert_operational_error(
        *run([str(EXAMPLES_DIR / "change-updated.json"), "--store", str(store)])
    )


def test_store_record_with_wrong_types_is_an_operational_error(tmp_path):
    # Valid JSON, but a string revision: must not reach classification.
    change_id = "Ia1b2c3d4e5f60718293a4b5c6d7e8f9001122334"
    store = tmp_path / "store.json"
    record = {
        "change_id": change_id,
        "revision": "invalid",
        "event_type": "change-updated",
        "plan_id": "p",
        "recorded_at": "x",
    }
    store.write_text(json.dumps({change_id: record}))
    _assert_operational_error(
        *run([str(EXAMPLES_DIR / "change-updated.json"), "--store", str(store)])
    )
