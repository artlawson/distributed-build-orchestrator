from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import NoReturn

from jobplanner.planner import plan_event, plan_to_dict
from jobplanner.store import JsonFileStore, StoreCorruptError
from jobplanner.validation import validate_event

DEFAULT_STORE_PATH = Path("./.jobplanner_store.json")

EXIT_OK = 0
EXIT_VALIDATION_ERROR = 1
EXIT_OPERATIONAL_ERROR = 2


class ArgumentError(Exception):
    """Raised instead of argparse's default sys.exit(2) + stderr print, so
    run() never prints or exits the process, even for malformed CLI args."""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        usage = self.format_usage().strip()
        raise ArgumentError(f"{usage}\n{self.prog}: error: {message}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _ArgumentParser(
        prog="jobplanner",
        description="Produce a deterministic job plan from a code-review change event.",
    )
    parser.add_argument(
        "event_path", type=Path, help="Path to a change event JSON file"
    )
    parser.add_argument(
        "--store",
        type=Path,
        default=DEFAULT_STORE_PATH,
        help=f"Path to the local plan store (default: {DEFAULT_STORE_PATH})",
    )
    return parser.parse_args(argv)


def load_event_json(path: Path) -> tuple[object | None, str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"could not read {path}: {exc}"
    except UnicodeDecodeError as exc:
        return None, f"{path} is not valid UTF-8: {exc}"
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, f"{path} is not valid JSON: {exc}"


def run(argv: list[str]) -> tuple[int, dict]:
    """No printing and no sys.exit: returns (exit_code, output_dict) so tests can
    call this directly instead of spawning a subprocess. Not pure - it reads the
    event file and reads/writes the store file."""
    try:
        args = parse_args(argv)
    except ArgumentError as exc:
        return EXIT_OPERATIONAL_ERROR, {"error": str(exc)}

    raw, load_error = load_event_json(args.event_path)
    if load_error is not None:
        return EXIT_OPERATIONAL_ERROR, {"error": load_error}

    result = validate_event(raw)
    if not result.ok:
        return EXIT_VALIDATION_ERROR, {
            "errors": [{"field": e.field, "message": e.message} for e in result.errors]
        }

    assert result.event is not None
    try:
        store = JsonFileStore(args.store)
        plan = plan_event(result.event, store)
    except StoreCorruptError as exc:
        return EXIT_OPERATIONAL_ERROR, {"error": str(exc)}
    except OSError as exc:
        # Store path unreadable/unwritable (a directory, missing permissions, a
        # parent that is a file, ...): operational, not an input-validation error.
        return EXIT_OPERATIONAL_ERROR, {"error": f"store {args.store}: {exc}"}

    return EXIT_OK, plan_to_dict(plan)


def main(argv: list[str] | None = None) -> None:
    exit_code, output = run(sys.argv[1:] if argv is None else argv)
    print(json.dumps(output, indent=2))
    sys.exit(exit_code)
