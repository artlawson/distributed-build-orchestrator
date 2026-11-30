from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class StoredRevision:
    change_id: str
    revision: int
    event_type: str
    plan_id: str
    recorded_at: str


# Given the currently stored entry (or None), return (entry_to_write_or_None, result).
# Returning None as the entry leaves stored state untouched.
UpdateFn = Callable[[StoredRevision | None], tuple[StoredRevision | None, T]]


class PlanStore(Protocol):
    def get_latest(self, change_id: str) -> StoredRevision | None: ...

    def record(self, entry: StoredRevision) -> None: ...

    def update(self, change_id: str, fn: UpdateFn[T]) -> T:
        """Atomic read-modify-write for one change_id: `fn` sees the current entry
        and its decision is written with no other writer interleaving between the
        read and the write. This is what keeps two near-simultaneous deliveries for
        the same change from both reading the same prior and both recording
        themselves as latest. Maps to a Firestore transaction in production."""
        ...


class StoreCorruptError(Exception):
    """Raised when a persisted store file exists but doesn't parse as this
    store's shape."""


_STORED_FIELDS = ("change_id", "revision", "event_type", "plan_id", "recorded_at")
_STORED_EVENT_TYPES = ("change-updated", "change-merged")


def _record_problem(change_id: str, fields: object) -> str | None:
    """Why a persisted record can't be trusted as prior state, or None if it's
    well-formed. Valid JSON with wrong types (e.g. a string revision) would
    otherwise fail later, deep inside revision classification."""
    if not isinstance(fields, dict):
        return "must be a JSON object"
    if sorted(fields) != sorted(_STORED_FIELDS):
        return f"must have exactly the fields {list(_STORED_FIELDS)}"
    revision = fields["revision"]
    if not isinstance(revision, int) or isinstance(revision, bool) or revision <= 0:
        return "has an invalid 'revision' (must be a positive integer)"
    if fields["event_type"] not in _STORED_EVENT_TYPES:
        return f"has an invalid 'event_type' (must be one of {_STORED_EVENT_TYPES})"
    for name in ("change_id", "plan_id", "recorded_at"):
        value = fields[name]
        if not isinstance(value, str) or not value:
            return f"has an invalid {name!r} (must be a non-empty string)"
    if fields["change_id"] != change_id:
        return "has a 'change_id' that doesn't match its key"
    return None


class InMemoryStore:
    """Dict-backed store with no filesystem dependency, for fast unit tests."""

    def __init__(self) -> None:
        self._entries: dict[str, StoredRevision] = {}
        self._lock = threading.Lock()

    def get_latest(self, change_id: str) -> StoredRevision | None:
        with self._lock:
            return self._entries.get(change_id)

    def record(self, entry: StoredRevision) -> None:
        with self._lock:
            self._entries[entry.change_id] = entry

    def update(self, change_id: str, fn: UpdateFn[T]) -> T:
        with self._lock:
            new_entry, result = fn(self._entries.get(change_id))
            if new_entry is not None:
                self._entries[change_id] = new_entry
            return result


class JsonFileStore:
    """JSON-file-backed store. Missing file means no prior knowledge (empty store),
    not an error. Writes are atomic (temp file + os.replace) so a crash mid-write
    can't leave a half-written, unparseable file behind.

    Read-modify-write cycles (`record`, `update`) hold an exclusive advisory lock
    (fcntl.flock) on a sidecar `<path>.lock` file for the whole load+save, so
    concurrent processes sharing one store file serialize instead of losing
    updates. The lock lives on a sidecar because os.replace swaps the store
    file's inode, which would orphan a lock held on the store file itself.
    Plain reads take no lock: os.replace means they always see a complete file.
    POSIX-only (fcntl), matching the prototype's target environment.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock_path = path.with_name(f"{path.name}.lock")

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict[str, StoredRevision]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            msg = f"store file {self._path} is not valid UTF-8 JSON: {exc}"
            raise StoreCorruptError(msg) from exc

        if not isinstance(raw, dict):
            msg = f"store file {self._path} must contain a JSON object"
            raise StoreCorruptError(msg)

        entries: dict[str, StoredRevision] = {}
        for change_id, fields in raw.items():
            problem = _record_problem(change_id, fields)
            if problem is not None:
                msg = f"store file {self._path}: record {change_id!r} {problem}"
                raise StoreCorruptError(msg)
            entries[change_id] = StoredRevision(**fields)
        return entries

    def _save(self, entries: dict[str, StoredRevision]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {change_id: asdict(entry) for change_id, entry in entries.items()}
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._path.parent), prefix=f".{self._path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as tmp_file:
                json.dump(payload, tmp_file, indent=2, sort_keys=True)
            os.replace(tmp_name, self._path)
        except BaseException:
            os.unlink(tmp_name)
            raise

    def get_latest(self, change_id: str) -> StoredRevision | None:
        return self._load().get(change_id)

    def record(self, entry: StoredRevision) -> None:
        with self._exclusive():
            entries = self._load()
            entries[entry.change_id] = entry
            self._save(entries)

    def update(self, change_id: str, fn: UpdateFn[T]) -> T:
        with self._exclusive():
            entries = self._load()
            new_entry, result = fn(entries.get(change_id))
            if new_entry is not None:
                entries[change_id] = new_entry
                self._save(entries)
            return result
