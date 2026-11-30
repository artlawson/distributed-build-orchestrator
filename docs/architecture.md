# Architecture: Android Build & Test Infrastructure

Labels used throughout:

- **IMPLEMENTED**: in `jobplanner/` and covered by the test suite.
- **PROPOSED**: the production design. Not deployed, not load-tested, and cost figures not
  validated against live pricing.
- **FUTURE**: deliberately deferred.

## 1. Purpose and design overview

Every update to a proposed change needs a build of the affected Android target and a smoke
test, with a status and links posted back to code review. Every merge needs a versioned
artifact build. The volume is small: 20–40 developers, about 50 updates a day, and bursts of
15 in 10 minutes. The jobs themselves are heavy: a 60-minute clean build producing 80 GB,
10–20 minute incremental builds, and a 15-minute smoke test on a compute-intensive worker.

The constraints that shape the design most:

- Code from a change must never see code-review, signing or cloud credentials.
- Workers accept no inbound connections from the internet.
- A 30-minute feedback target for most changes.
- Retention: artifacts for 30 days, logs and test results for 90 days.
- A budget of $12,000/month.

**Approach.** Use a small number of managed services. Give each job its own throwaway VM.
Keep every credential on a small trusted side. Make all job-state decisions against one
per-change record, so redeliveries and races have a single, predictable outcome. The cloud
is GCP, but that choice doesn't carry the design: each component has a direct AWS
equivalent (SQS, DynamoDB, EC2, S3).

```mermaid
flowchart LR
    CR["Code-review platform"]
    subgraph Trusted["Trusted zone: holds all credentials"]
        WH["Webhook receiver<br/>Cloud Run"]
        PS["Pub/Sub"]
        CP["Control plane<br/>Cloud Run + staging VM"]
        FS[("Firestore")]
        PUB["Publisher<br/>Cloud Run"]
        SM[("Secret Manager")]
    end
    subgraph VPC["Worker VPC: no external IPs, no NAT, egress allowlist"]
        W["Ephemeral GCE worker<br/>build + smoke test<br/>no service account"]
        RO[("Read-only cache disk<br/>+ dependency mirror")]
    end
    subgraph Storage["GCS"]
        JOB[("Job staging<br/>jobs/plan_id/attempt")]
        ART[("Artifacts: 30 days")]
        LOG[("Logs + results: 90 days")]
    end
    CR -->|webhook| WH --> PS --> CP
    CP <-->|classify, dispatch| FS
    CP -->|fetch patchset| CR
    CP -->|source bundle| JOB
    CP -->|create VM + signed URLs| W
    RO -.->|read-only| W
    W <-->|signed URLs only| JOB
    JOB -->|manifest notification| PUB
    PUB --> ART
    PUB --> LOG
    PUB <-->|plan still current?| FS
    PUB -->|status, if current| CR
    SM -.-> CP
    SM -.-> PUB
```

| Component | Responsibility | Trust |
|---|---|---|
| Webhook receiver (Cloud Run) | Verify the payload signature, normalize the payload to a `ChangeEvent`, publish it to Pub/Sub | Trusted |
| Pub/Sub | Absorb bursts. Delivery is at-least-once from here on | — |
| Control plane (Cloud Run + a small staging VM) | Classify events, check out source, dispatch workers, issue signed URLs, cancel superseded jobs, run the reconciler | Trusted |
| Firestore | The latest plan for each change, and a dispatch record for each job attempt | Trusted |
| Worker VMs (GCE) | Run `build` and `smoke_test`: the change's own code | **Untrusted** |
| Publisher (Cloud Run) | Validate worker outputs, copy and sign artifacts, post the status | Trusted |
| GCS | Per-job staging, artifacts (30 days), logs and results (90 days) | — |
| Cache disk, dependency mirror | Read-only inputs for workers, produced only by a trusted refresh pipeline | Read-only |

## 2. Event ingestion and job planning

The webhook receiver does as little as possible: verify, normalize, publish. Pub/Sub then
owns retries, so everything downstream must be idempotent.

**Plan identity (IMPLEMENTED).** `plan_id = sha256(change_id|revision|event_type)`,
truncated to 16 hex characters. A redelivered event maps to the same id, so it can be
recognized instead of producing a second job. I rejected a random UUID per event because
it would give every redelivery a new identity.

**Revision tracking (IMPLEMENTED logic, PROPOSED backend).** Each `change_id` has one record
holding the latest `revision`, `event_type` and `plan_id`. Order comes only from the
platform's revision number, never from timestamps, because clock skew and redelivery make
wall-clock time unreliable.

| Incoming event vs. stored record | Result | Store written? |
|---|---|---|
| No record, or a higher revision | `active`, with `supersedes_plan_id` set to the prior plan | Yes |
| Same revision, same event type | `duplicate` (same `plan_id`) | No |
| Same revision, `change-updated` → `change-merged` | `active` | Yes |
| Lower revision | `stale` | No |
| Anything after a merge, except a redelivery of that merge | `stale` (merge is terminal) | No |

**Dispatch contract (IMPLEMENTED).** Every plan carries the inputs a dispatcher needs
(`project`, `branch`, `build_target`, `commit_sha`, `build_type`) and a `dispatch` flag
that is `true` only for `active` plans. `duplicate` and `stale` plans are still returned,
so callers can see why nothing happened, but they must not be executed.

**Atomic update.** Reading the record, classifying the event and writing the result must be
one operation. Otherwise two deliveries in a burst can both read the same prior record and
both record themselves as latest. The prototype does this in `PlanStore.update`, using a
`threading.Lock` in memory and an `fcntl` lock on a sidecar file for `JsonFileStore`. That
lock only works on a single host. In production the same `update` would be a Firestore
transaction on the change's document.

**Known gap.** If an event repeats `(change_id, revision, event_type)` with a different
`commit_sha`, the prototype reports it as `duplicate`, because the stored record doesn't
keep the SHA. The proposed fix is to store the immutable fields, dead-letter any mismatch
with an alert, and have the trusted checkout confirm the SHA with the code-review API.

## 3. Build execution and security

The prototype already marks each step's trust level (IMPLEMENTED as plan data):

- `build` and `smoke_test` are **untrusted** and have `credential_ref: null`.
- `checkout`, `result_publication`, `artifact_publication`, `status_update` and `cleanup`
  run on the trusted side.

Everything below is **PROPOSED**.

**Trusted checkout.** The control plane fetches the patchset with a read-only SCM token from
Secret Manager. It writes a `git bundle` containing only the commits between the worker
image's pre-baked base tree and the event's `commit_sha`, and checks that the bundle's tip
is that SHA. A bundle holds git objects and refs only: no remotes, no config, no tokens. The
git mirror this needs doesn't fit in stateless Cloud Run, so it lives on a small trusted
staging VM. AOSP is multi-repo, so in practice there is one bundle per touched project.

**Ephemeral workers.** Each job attempt gets a fresh GCE VM, deleted when the attempt ends;
warm-pool VMs are single-use too. A VM rather than a container, because untrusted code on a
shared kernel makes escape a real risk. Build and smoke test share the VM, so the 80 GB
build tree never leaves it. A merge build uploads only the selected release artifacts to
its staging prefix, for the trusted publisher to validate and publish (§4).

**No privileged credentials on workers.** Workers have no service account (so the metadata
server has no token to hand out) and no SSH keys, so untrusted code can't call any GCP API
as an identity. Workers do hold temporary access capabilities: the job's signed URLs. These
are delivered through instance metadata, which untrusted code can read, so metadata must
hold nothing beyond them.

**Signed URLs.** All worker I/O goes through V4 signed URLs issued at dispatch. A signed URL
is a bearer capability: whoever holds it can use it, for one object and one method inside
the job's own prefix, until it expires at the step's timeout plus a margin. Signed URLs
can't be revoked:

- **Download URLs.** Deleting the object makes a download URL useless, and `cleanup`
  deletes the staged input.
- **Upload URLs** stay usable until they expire. They are signed with
  `x-goog-if-generation-match: 0`, which only stops them overwriting an object that
  exists. If the object has been deleted, a still-valid upload URL can recreate it, so this
  doesn't block late uploads. This needs confirming in the same deployment test as the
  perimeter below.
- **Late uploads**, including recreated objects. Once an attempt has left `running`, the
  publisher ignores anything new under its prefix, and the reconciler deletes it, with the
  lifecycle rule as backstop.

Everything a worker uploads is treated as untrusted data.

**Network restrictions:**

- **Routing.** Workers live in a dedicated VPC with no external IPs and no Cloud NAT. The
  default `0.0.0.0/0` route is deleted. In its place is one static route: `199.36.153.4/30`
  (`restricted.googleapis.com`), with the default internet gateway as next hop. Private
  Google Access needs that route to reach the restricted endpoint. A private DNS zone maps
  `*.googleapis.com` to that range.
- **Egress.** Allowed only on port 443, to Google's restricted API endpoint (via Private
  Google Access) and to the dependency mirror.
- **Ingress.** Worker VMs accept no inbound connections, and worker-to-worker traffic is
  blocked. The one inbound allow rule in the VPC is for the dependency mirror: TCP 443, only
  from the worker subnet. The mirror serves read-only GET requests, so workers can fetch
  from it but can't change it.
- **Exfiltration.** A worker could still send data to an attacker-owned bucket through the
  same Google endpoint. A VPC Service Controls perimeter around our buckets is meant to block
  that. **This is unverified:** a deployment test needs to show that our signed URLs work
  inside the perimeter and that outside buckets are refused. If they aren't, the trusted side
  would have to move inputs and outputs on and off the VM by disk.

These rules assume **hermetic builds**, which still has to be validated against the real
build. Toolchains are baked into the image, and the remaining dependencies come from a
static mirror refreshed only by the trusted pipeline. A missing dependency fails the build.
Every job can read the whole mirror, so it must hold nothing sensitive.

**Build cache.** The shared cache comes only from builds of merged code. The trusted side
snapshots those outputs into a versioned disk, and pre-merge workers attach it `READ_ONLY`.
Workers write their own cache entries to local scratch, which is deleted with the VM, so one
change can't poison another change's build. A balanced persistent disk allows at most 10
read-only attachments, so there is one cache disk per zone and a cap of 10 workers per zone.

**What isolation does not guarantee.** A malicious change runs on the same VM as its own test
harness, so it can make its own smoke test report "passed." What isolation does prevent is
stealing credentials, tampering with other changes' builds or results, and publishing
artifacts. A pre-merge status is therefore advisory. Human review stays the merge gate, and
artifacts come only from merged code.

## 4. Results, reliability, and recovery

**Worker outcomes (PROPOSED).** When a step fails *deterministically* (a compile error or a
failing test), the worker stops running steps but still uploads its logs and any results.
It then writes the manifest, recording each step's outcome and exit code. That is a
reported failure: the publisher publishes the logs and posts a failed status, with no retry.
If no manifest arrives, the worker crashed, was preempted, or hung. The reconciler fails
that attempt as `infra_transient` once it passes its deadline. Either way, outcomes in a
manifest are claims from untrusted code (§3), so they are advisory.

**Trusted publication (PROPOSED).** A worker uploads its outputs first, and the manifest
last, under a separate `manifests/` prefix. The publisher's GCS notification
watches only that prefix, so no other upload triggers it. The manifest is a claim from
untrusted code, and the publisher can crash partway, so publication is a retryable sequence
in which every step is safe to repeat:

1. **Claim.** A transaction moves the attempt from `running` to `publishing`, with a short
   lease. It also allows re-claiming a `publishing` attempt whose lease has expired. Any
   other state means the attempt was already handled, and the publisher does nothing.
2. **Validate.** The manifest must match its schema, and every listed object must exist with
   the expected size and checksum. The publisher records each object's generation.
3. **Copy.** Logs and results go to the 90-day bucket. For merges, the staged release
   artifacts (listed and checksummed in the manifest) are signed and go to the 30-day
   bucket. Each copy reads the recorded source generation, so a file can't
   be swapped after it was checked. Each copy writes to a deterministic destination, so
   redoing a copy that already succeeded is harmless.
4. **Post** the status, if the plan is still current (below). A retry may post the same
   status twice, which is harmless.
5. **Complete.** Only after the required copies and the post succeed does a transaction move
   the attempt from `publishing` to `completed`.

If the publisher crashes, a redelivered notification or the reconciler re-claims the attempt
once its lease expires and starts again from step 1. A missing or invalid manifest fails the
attempt; it is never success.

**Freshness before posting (IMPLEMENTED).** `publish_status` calls `is_plan_current`
immediately before posting and suppresses the status if the change has moved on. It compares
plan ids, not revisions, so a merge at the same revision also retires the pre-merge plan. A
small window remains between that check and the API call. A stale status that slips through
stays visible until the newer plan finishes and posts its own, which can take a full build
and test cycle.

**Dispatch (PROPOSED).** Each attempt has a Firestore record that moves through `queued →
allocated → running → publishing → completed | failed | cancelled`. Before creating a VM,
the dispatcher runs one transaction that checks two things: the plan is still current, and
the attempt is still `queued`. The VM's name is derived from `plan_id` and the attempt
number, so a redelivered dispatch message gets "already exists" back from GCE and can't
create a second VM.

**Cancellation (PROPOSED).** The prototype only emits `supersedes_plan_id`, and the control
plane acts on it:

- **Superseded while queued:** the dispatcher's freshness check stops it from ever getting a
  VM.
- **Superseded while running:** the control plane writes a cancel marker that the worker
  polls between steps through a signed URL. A step that has already started finishes first
  (see the tradeoff in §5).

Cancellation is cooperative: the control plane can't stop a step from inside the VM. A
worker that ignores the marker or overruns its step timeout has its VM deleted. Logs and
results from cancelled or superseded attempts are kept on a best-effort basis. Whatever the
worker uploaded before stopping is copied to the 90-day bucket, but its status is not
posted. A VM deleted at its timeout may leave only the serial output captured before
deletion.

**Retries, timeouts and failure paths (IMPLEMENTED as plan data).** Timeouts are the
scenario's stated durations plus a buffer. Each step's `run_if` says whether it runs after
an earlier step has failed.

| Step | Timeout | Max attempts | `run_if` |
|---|---|---|---|
| checkout | 5 min | 3 | `on_success` |
| build | 25 min incremental / 70 min clean | 2 | `on_success` |
| smoke_test | 20 min | 2 | `on_success` |
| result_publication | 5 min | 3 | `always` |
| artifact_publication (merge only) | 10 min | 3 | `on_success` |
| status_update | 2 min | 5 | `always` |
| cleanup | 3 min | 3 | `always` |

Only `infra_transient` failures (preemption, network errors, timeouts) are retried, each as
a new attempt on a new VM. A step counts as failed only once its retries are used up.
Compile errors and failing tests are `deterministic` and never retried, because a rerun only
burns time. After a deterministic failure:

- The `on_success` steps stop: no further build or test, and no artifact publication, so
  artifacts are published only after a successful merge build.
- The `always` steps still run: the available logs and results are published, a failed
  status is posted if the plan is still current, and cleanup runs.

The prototype records these rules as plan data; executing them is PROPOSED.

**Cleanup and reconciliation (PROPOSED).** A worker without credentials can't delete itself,
so `cleanup` is a trusted step: it deletes the VM and the job's staged input. A reconciler on
Cloud Scheduler backs that up every few minutes. It compares dispatch records with running
VMs and staging objects, deletes overdue or orphaned VMs (after capturing serial output),
fails overdue attempts with no manifest as `infra_transient`, re-drives attempts whose
`publishing` lease has expired, and recycles idle warm VMs. VMs labelled for quarantine
during an investigation are exempt. When a failed attempt has no retries left, the
reconciler marks the plan failed. The publisher then posts a failed status if the plan is
still current, linking whatever exists: the serial output it captured, and any logs the
worker uploaded.
Each action checks the dispatch record first, so it is safe to repeat. GCS lifecycle rules
are the backstop if the reconciler is down.

| Failure | Response |
|---|---|
| Spot preemption or VM disappears | Reconciler fails the attempt as `infra_transient`; retry runs on-demand |
| Worker hangs past its timeout | VM deleted, counts as `infra_transient` |
| Compile error or failing test | Reported in the manifest with logs; no retry; failed status posted with links |
| Code-review API down | Status retried with backoff, which delays feedback |
| Control plane crashes mid-dispatch | Redelivery reuses the same VM name, so no duplicate VM |
| Publisher crashes mid-publication | Attempt stays `publishing`; once the lease expires it is re-claimed and every step reruns safely |

## 5. Performance, costs, and tradeoffs

**30-minute feedback target.** The steps run strictly in order, because the smoke test
needs the build's output.

| Case | Build | Test | Overhead | Total |
|---|---|---|---|---|
| Fast incremental | 10 min | 15 min | ~3 min | ~28 min |
| Midpoint incremental | 15 min | 15 min | ~3 min | ~33 min |
| Slow incremental | 20 min | 15 min | ~3 min | ~38 min |
| Clean build | 60 min | 15 min | ~3 min | ~78 min |

So the 30-minute feedback target is **unverified**, and nothing here shows it is met for
most changes. It can only be met when incremental builds, helped by the cache, stay at
about 12 minutes or less, and when jobs don't wait in a queue. None of those have been
measured. A clean
build can never meet it, so those builds post a "clean build, longer than usual" status
instead of silently missing the target.

What helps:

- The read-only shared cache, which matters most.
- A warm pool of two single-use Spot VMs during weekday hours, which removes about 4 minutes
  of VM boot from most daytime jobs.
- Small source bundles.
- Uploading only logs and results before merge.

Merge builds and artifact publication don't count toward the 30-minute feedback target.
Bursts add queueing on top: a 15-update burst can exceed the balanced cap of 14 workers,
and any wait for a free slot adds directly to that job's feedback time, which raises the
risk of missing the target.
Skipping superseded revisions shrinks a burst in practice.

**Incremental vs. clean (IMPLEMENTED).** Updates default to incremental and may request
`clean`. Merges always build clean, so that a released artifact doesn't inherit a cache
built from unreviewed state. An explicit `incremental` on a merge is rejected as a
validation error. Deciding automatically when an update needs a clean build is left open.

**Cost (PROPOSED estimate).** The model's assumptions:

- About 50 updates and an *assumed* 10 merges a day, over 30 calendar days.
- 90% of updates incremental, 10% clean.
- Workers are `n2-standard-48` VMs. I size up from the scenario's 32 vCPU because the build
  and the compute-intensive smoke test share a VM, and Google's own AOSP build timings
  suggest 60 minutes on 32 cores is optimistic. The shape is Intel N2 because GCE nested
  virtualization, which an emulator smoke test needs, is Intel-only.

On-demand pricing ($2.33/h) was cross-checked against Google's published rates. **Spot
pricing is unverified**: trackers give $0.76–1.40/h, and I modelled $1.10/h.

| | Low-cost | **Balanced (recommended)** | Reliability-first |
|---|---|---|---|
| Warm pool | 2 Spot, 12 h weekdays | 2 Spot, 14 h weekdays | 4 on-demand + 1 overnight |
| Merge builds | Spot | On-demand | On-demand |
| Worker cap (zones) | 8 (1) | 14 (2) | 24 (3) |
| Worker compute | ~$2,430 | ~$3,150 | ~$7,460 |
| Everything else | ~$470 | ~$930 | ~$1,460 |
| **Monthly total** | **≈ $2,900** | **≈ $4,100** | **≈ $8,900** |

"Everything else" covers cache disks and snapshots, base images, the staging and mirror VMs,
GCS, the Cloud Run services and Firestore, networking, and monitoring.

The balanced configuration comes to about $3,650–4,500 across the Spot price range, and
about $5,550 if Spot capacity were unavailable entirely. Every configuration fits under
$12,000. Spare budget should go to more cores or a faster cache before more idle VMs,
because the build itself is what uses up most of the 30-minute feedback target.

The biggest unknowns are the real build time on this machine shape, and cache-disk read
throughput when 10 builders share one disk. Both need benchmarking.

**Key decisions:**

| Decision | Chosen | Rejected | Why |
|---|---|---|---|
| Isolation | Ephemeral VM per attempt | Containers, gVisor/Kata | A VM boundary is simpler to reason about than a sandboxed shared kernel. Boot time is covered by the warm pool |
| Job state | Firestore transaction per change | Cloud SQL | Pure key-value access by `change_id`, no joins, no instance to size or patch |
| Cancellation | Cooperative, between steps | Killing a step mid-run | Interrupting a compiler mid-write risks corrupt state. A few wasted worker-minutes are cheap |
| Dependencies | Static read-only mirror | Pull-through proxy | A proxy is an egress path for untrusted code |
| Cache | Shared read-only, built from merged code | Shared writable | Writable shared cache allows cross-change poisoning |
| Capacity | Queue plus a small warm pool | Provisioning for peak | Reliability-first costs ~$4,800 more to save ~4 min of boot |

## 6. Prototype scope and future improvements

**IMPLEMENTED** (100 tests): input validation with field-level errors (including
clean-only merges), deterministic plan ids, `active`/`duplicate`/`stale` classification
with supersession, the `dispatch` flag and execution metadata on each plan, the atomic store
update, per-step trust and credential labels, timeouts, retry policies and `run_if`
failure-path conditions, the pre-post freshness check, and exit code 2 with a structured
error for file and store failures (including stored records with invalid fields).

**PROPOSED, not deployed:** the Firestore store, and everything from ingestion through
workers, networking, signed URLs, publication, cancellation and the reconciler. Every cost
figure is an estimate. No Terraform is checked in (see `infra/README.md`).

**FUTURE and deferred:** conflicting-redelivery detection (§2); validating VPC Service
Controls behaviour and build hermeticity; benchmarking build time and cache throughput;
access control for people using the control plane; multi-region failover; a second
code-review integration.

**Assumptions:** the platform is Gerrit-shaped (a stable Change-Id plus an increasing
patchset number); merge volume is estimated, not from the brief; a trusted pipeline, not
designed here, builds the worker image with the toolchain and a recent base tree.

**Provider portability.** Three parts depend on the code-review provider:

- The webhook receiver's signature check and parsing.
- The trusted checkout's fetch.
- The publisher's status API call.

Everything else works only on `ChangeEvent` and plan ids: classification, dispatch, workers,
storage and retention. Switching providers means rewriting those three adapters. The one
real dependency is ordering: the adapter must supply a revision number that increases with
each update. GitHub-style commit SHAs have no order. If a new provider can't supply that
number, the classification rule is the one place the planning logic would change. No
generic multi-provider framework is built.
