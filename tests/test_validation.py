from __future__ import annotations

from jobplanner.validation import validate_event
from tests.conftest import make_raw_event


def test_valid_change_updated_passes(raw_change_updated):
    result = validate_event(raw_change_updated)
    assert result.ok
    assert result.errors == ()
    assert result.event.event_type == "change-updated"
    assert result.event.change_id == raw_change_updated["change_id"]
    assert result.event.revision == 1
    assert result.event.commit_sha == raw_change_updated["commit_sha"]


def test_change_merged_build_type_defaults_to_clean(raw_change_merged):
    raw = dict(raw_change_merged)
    raw.pop("build_type", None)
    result = validate_event(raw)
    assert result.ok
    assert result.event.build_type == "clean"


def test_change_updated_build_type_defaults_to_incremental(raw_change_updated):
    raw = dict(raw_change_updated)
    raw.pop("build_type", None)
    result = validate_event(raw)
    assert result.ok
    assert result.event.build_type == "incremental"


def test_explicit_build_type_is_respected(raw_change_updated):
    raw = make_raw_event(build_type="clean")
    result = validate_event(raw)
    assert result.ok
    assert result.event.build_type == "clean"


def test_missing_change_id_is_a_field_error():
    raw = make_raw_event()
    del raw["change_id"]
    result = validate_event(raw)
    assert not result.ok
    assert any(e.field == "change_id" for e in result.errors)


def test_malformed_change_id_shape_is_a_field_error():
    raw = make_raw_event(change_id="not-a-gerrit-change-id")
    result = validate_event(raw)
    assert not result.ok
    assert any(e.field == "change_id" for e in result.errors)


def test_missing_revision_is_a_field_error():
    raw = make_raw_event()
    del raw["revision"]
    result = validate_event(raw)
    assert not result.ok
    assert any(e.field == "revision" for e in result.errors)


def test_zero_or_negative_revision_is_a_field_error():
    for bad_revision in (0, -1):
        result = validate_event(make_raw_event(revision=bad_revision))
        assert not result.ok
        assert any(e.field == "revision" for e in result.errors)


def test_revision_as_string_is_a_field_error():
    result = validate_event(make_raw_event(revision="abc"))
    assert not result.ok
    assert any(e.field == "revision" for e in result.errors)


def test_invalid_event_type_lists_allowed_values():
    result = validate_event(make_raw_event(event_type="change-abandoned"))
    assert not result.ok
    errors = [e for e in result.errors if e.field == "event_type"]
    assert len(errors) == 1
    assert "change-updated" in errors[0].message
    assert "change-merged" in errors[0].message


def test_multiple_missing_fields_are_all_collected_not_fail_fast():
    raw = make_raw_event()
    del raw["change_id"]
    del raw["revision"]
    del raw["project"]
    result = validate_event(raw)
    assert not result.ok
    fields = {e.field for e in result.errors}
    assert fields == {"change_id", "revision", "project"}


def test_non_dict_root_is_a_single_root_error():
    for bad_root in ([1, 2, 3], "not an object", 42, None):
        result = validate_event(bad_root)
        assert not result.ok
        assert result.event is None
        assert len(result.errors) == 1
        assert result.errors[0].field == "root"


def test_invalid_commit_sha_is_a_field_error():
    result = validate_event(make_raw_event(commit_sha="not-hex!!"))
    assert not result.ok
    assert any(e.field == "commit_sha" for e in result.errors)


def test_optional_fields_absent_is_still_valid():
    raw = make_raw_event()
    del raw["author_email"]
    del raw["timestamp"]
    result = validate_event(raw)
    assert result.ok
    assert result.errors == ()
    assert result.event.author_email is None
    assert result.event.timestamp is None


def test_change_merged_rejects_incremental_build_type():
    raw = make_raw_event(event_type="change-merged", build_type="incremental")
    result = validate_event(raw)
    assert not result.ok
    assert [e.field for e in result.errors] == ["build_type"]


def test_change_merged_accepts_explicit_clean_build_type():
    raw = make_raw_event(event_type="change-merged", build_type="clean")
    result = validate_event(raw)
    assert result.ok
    assert result.event.build_type == "clean"
