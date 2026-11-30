# AI-NOTES.md

## Tools and what I used them for

**ChatGPT**:
- Planning and brainstorming architectural approaches.
- Discussing GCP services, alternatives and tradeoffs.
- Getting up to speed on infrastructure concepts I knew less well.
- Reviewing the proposed architecture against the assignment: cost, runtime estimates,
  security and reliability.

**Claude Code**:
- Generating and refining the `jobplanner` prototype and its tests.
- Drafting and revising the architecture and runbook docs.
- Reviewing code and docs for consistency with the requirements.
- Investigating issues: running `ruff`, `mypy` and `pytest` repeatedly and fixing what they
  flagged.
- Reading one of my earlier repos so this one reuses the same dev-tooling conventions.

Specific contributions:

- **Test suite.** The tests were generated from a list of cases agreed during a planning
  pass, before any code existed. Today that is 100 tests across validation, store, planner,
  publisher and CLI.
- **Cost estimate.** Claude Code produced the cost estimate from the stated workload plus an
  assumed merge volume.
- **Planning-state design.** AI's first framing was a stateless planner. Working through the
  newer-revision requirement showed that a stateless function can't know what was planned on
  an earlier run. I switched to a small persisted `PlanStore`, so "deterministic" means same
  input plus same prior state.
- **Plan id.** I rejected a random UUID in favour of
  `sha256(change_id|revision|event_type)`, because a random id would make every redelivery
  look new.
- **Event shape.** I kept AI's Gerrit-shaped event model. A commit SHA has no order, but a
  patchset number does.

## Where my judgment changed the outcome

- **Scope of the architecture doc.** The AI-assisted draft grew to about 8,200 words, which
  is out of proportion for a four-hour exercise. I had it condensed to the key decisions,
  trust boundaries, failure handling and tradeoffs, with each part labelled as implemented
  or proposed.
- **No frontend.** We considered a dashboard to make the project easier to demo. I left it
  out. The assignment evaluates the architecture and a deterministic planner, and a UI would
  have added code and tests without covering any requirement better.
- **The 30-minute target.** Clean builds take about 60 minutes, so the system can't promise
  30-minute feedback for every change. I made the doc treat 30 minutes as a target for
  typical cached incremental builds and state the clean-build exception plainly. Caching,
  incremental builds and warm workers improve typical latency, but they don't remove that
  limit. Whether the target is met for most changes is still unverified and needs
  benchmarking.

## How I validated the work

**Executed and verified locally:**
- `.venv/bin/pytest -q`: 100 passed. `ruff check .` and `mypy jobplanner tests` are clean.
- The CLI examples run as described: `active`, then `duplicate` on redelivery, then
  supersession on a newer revision, then the merge superseding that, and exit code 1 with
  field errors on invalid input.
- **A bug found in the tests themselves.** One check compared a dict containing tuples with
  its JSON round-trip, where tuples become lists. I fixed it by comparing both sides with
  `json.dumps`.

**Reviewed with AI against the assignment brief:**
- Both event types and their required steps.
- Idempotency and supersession.
- Timeouts, retry policy and cleanup, asserted per step in the tests.
- Consistent trusted and untrusted labels on each step.
- Mismatches between code comments and the docs, which I corrected.

**Not validated:** none of the GCP infrastructure was deployed. Cancellation, dispatch and
reconciliation exist only as a design. Runtime and cost figures are estimates derived from
the stated workload; only the on-demand VM rate was checked against Google's published
pricing.
