# Android Build & Test Infrastructure — Take-Home Submission

A deterministic JSON-to-job-plan prototype for the Android build/test orchestration
take-home exercise, plus the production architecture it previews.

- **Prototype**: `jobplanner/` — a stdlib-only Python CLI that accepts a code-review change
  event as JSON and produces a deterministic job plan. Runs entirely locally, no cloud
  credentials required.
- **Architecture proposal**: [`docs/architecture.md`](docs/architecture.md) — the production
  system this prototype's planning logic is a preview of.
- **Runbook**: [`docs/runbook.md`](docs/runbook.md) — operational failure modes and the
  concrete response for each.
- **AI usage**: [`AI-NOTES.md`](AI-NOTES.md).

## Prerequisites

- Python 3.12+ on macOS or Linux (no other runtime dependency to run the CLI itself). The
  local JSON store uses POSIX `fcntl` locking, so native Windows is not supported.
- `pytest`/`ruff`/`mypy` are only needed to run the tests/linting — see setup below.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Running the prototype

No install is actually required to run the CLI — it's stdlib-only:

```bash
python3 -m jobplanner examples/change-updated.json
```

This prints a JSON job plan to stdout and exits `0`. The plan carries the execution inputs
(`commit_sha`, `project`, `branch`, `build_target`, `build_type`), its `status`, and a
`dispatch` flag: only `active` plans have `dispatch: true`. A `duplicate` or `stale` plan is
reported so you can see why nothing happened, but must not be executed.

The full lifecycle of one change, run against the same local store so state carries across
runs the way it would across separate webhook deliveries (use a store path that doesn't
exist yet, or the first run will already be a `duplicate`):

```bash
# A fresh change: plan is "active"
python3 -m jobplanner examples/change-updated.json --store /tmp/demo-store.json

# Redeliver the identical event: safe, marked "duplicate", same plan_id
python3 -m jobplanner examples/change-updated.json --store /tmp/demo-store.json

# A newer patchset for the same change: "active", supersedes_plan_id points at the first plan
python3 -m jobplanner examples/change-updated-new-revision.json --store /tmp/demo-store.json

# The change merges at revision 2: "active" clean build, supersedes the revision-2 plan
python3 -m jobplanner examples/change-merged.json --store /tmp/demo-store.json

# Malformed input: exit code 1, field-level errors, no traceback
python3 -m jobplanner examples/invalid-event.json --store /tmp/demo-store.json
```

Exit codes: `0` for any valid input (an `active`/`duplicate`/`stale` status are all
legitimate outcomes, not errors), `1` for a validation failure, `2` for an operational
failure (unreadable or non-UTF-8 event file, malformed JSON, a store path that can't be
read or written, a corrupt store file or a stored record with invalid fields). Every
failure is a structured JSON error, never a traceback.

## Running the tests

```bash
pytest -v
```

100 tests across `tests/test_validation.py`, `tests/test_store.py`, `tests/test_planner.py`,
`tests/test_publisher.py`, and `tests/test_cli.py`. Also checked clean on every change:

```bash
ruff check jobplanner tests
mypy jobplanner
```

## Repository layout

```
.
├── README.md
├── AI-NOTES.md
├── docs/
│   ├── architecture.md      # production system design
│   └── runbook.md           # operational runbook
├── examples/                # sanitized sample events
├── infra/                   # why there's no Terraform here, and what it would contain
├── jobplanner/               # the prototype
└── tests/
```

## Assumptions

- **Code-review platform is Gerrit-shaped**: a stable `change_id` (Change-Id, constant
  across patchsets) plus an incrementing integer `revision` (patchset number). This is what
  makes "stable identifier for dedup" and "is this newer" independently answerable without
  conflating them — a GitHub-PR-shaped event (PR number + commit SHA) can't offer the same
  clean split, since a SHA has no total order. See `docs/architecture.md` §6 (provider
  portability) for what changes if the real platform differs.
- **Revision ordering comes only from the platform's own `revision` integer**, never from
  `timestamp` — clock skew and at-least-once redelivery make wall-clock time an unsound
  ordering signal.
- **The prototype emits retry-policy *data*, it doesn't execute jobs.** "Testing retries"
  means asserting the emitted timeout/max-attempts/retryable-class fields per step are
  correct, not simulating actual job execution or retry attempts — this scope boundary is
  stated explicitly in `tests/test_planner.py`'s module docstring.
- **`change-merged` is terminal for a change.** After it is recorded, an exact redelivery
  of the merge is `duplicate`, and every other event (including a `change-updated` at the
  same or a higher revision) is `stale` and never reactivates the change. Gerrit rejects
  new patchsets on merged changes, so such events can only be late or anomalous
  deliveries.
- **A `change-merged` event always uses a clean build**: it defaults to `clean`, and an
  explicit `incremental` is rejected as a validation error, since a versioned, released artifact should be built from scratch rather than inheriting
  whatever incremental cache produced the pre-merge smoke-test build.
- Dedup/revision-replacement needs *some* persisted state across separate invocations (the
  normal real-world shape, "run this once per incoming webhook event") — a pure stateless
  function of one input event structurally cannot satisfy that requirement. The prototype
  uses a small local JSON file (`--store`, default `./.jobplanner_store.json`) standing in
  for what would be a real database (Firestore, per `docs/architecture.md`) in production.

## What I'd improve with more time

- Wire the prototype's `PlanStore` protocol to a real backend (even just SQLite). The
  read-classify-write cycle is already atomic (`PlanStore.update`; `JsonFileStore` holds an
  `fcntl` lock on a sidecar `.lock` file across load+save), but a real transactional backend
  would exercise the same contract across hosts, not just processes on one machine.
- Add a property-based test (e.g. Hypothesis) for `classify_revision` instead of enumerated
  cases — the state space (prior/absent × revision ordering × event-type match) is small but
  a generative test would catch an edge case an enumerated list missed.
- Flesh out the cancellation protocol sketched in `docs/architecture.md` §4 into something
  concrete enough to prototype (e.g. an actual polling interface a worker process would call
  between steps), rather than describing it only in prose.
- Validate the cost estimate in `docs/architecture.md` against live GCP pricing rather than
  the scenario-derived approximation it currently is.
