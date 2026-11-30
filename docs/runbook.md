# Operational Runbook

Operator actions for the failure modes most specific to this design (see
`docs/architecture.md` for the components referenced below). Generic cloud-ops concerns
(e.g. "a Cloud Run revision failed to deploy") aren't repeated here.

## Queue backlog / burst exceeds normal capacity

**Symptom**: Pub/Sub subscription backlog growing, dispatch-to-start latency rising above
normal, developers reporting feedback arriving well past 30 minutes.

1. Check the number of running workers against the dispatcher's worker cap (14 in the
   balanced configuration, `docs/architecture.md` §5). If it is pinned at the cap, raise the
   cap temporarily. Each zone is limited to 10 workers by the cache disk's read-only
   attachment limit (§3), so going beyond that means adding a zone with its own cache disk.
2. Check for Spot capacity exhaustion in the region. The dispatcher already falls back to
   on-demand when no Spot VM starts within about 2 minutes. If Spot keeps failing, switch
   new workers to on-demand until capacity returns, rather than paying the fallback delay on
   every job.
3. If neither resolves it quickly, communicate a "queued, longer than usual" status update
   for affected changes rather than letting them silently miss the 30-minute feedback
   target with no explanation — the publisher's `status_update` path should support this as
   a distinct state, not just success/failure.

## Stuck or preempted worker

**Symptom**: a job's step has exceeded its timeout, or the worker VM disappeared
mid-job (spot preemption).

The periodic reconciler (`docs/architecture.md` §4) normally handles this on its own. It
fails the attempt as `infra_transient`, captures serial output and deletes the VM. Step in
by hand only if the reconciler isn't keeping up, or the same plan keeps failing.

1. Check whether the failure is classified `infra_transient` (preemption, timeout, network)
   per the prototype's retry-policy table — if so, and `max_attempts` isn't exhausted, let
   the normal retry fire.
2. If retries are exhausted, or the failure is a real `deterministic` failure (compile error,
   failing test) misclassified as infra — mark the job failed, delete the VM (don't leave it
   running and billing), and publish a status update with the real error, not a generic
   retry-exhausted message.
3. Before assuming "just infra flakiness," check the logs: a worker that's merely slow
   (legitimately long build) looks similar to one that's hung on the change's own code; the
   step timeouts in the retry table (`docs/architecture.md` §4) are the operator's primary
   signal here, not intuition.

## Credential rotation

**Symptom**: scheduled rotation, or a suspected leak of a checkout/status/artifact
credential.

1. Update the credential's value in Secret Manager (new version).
2. The trusted services that hold credentials (the control plane for the SCM token, the
   publisher for code-review and signing credentials, the webhook receiver for the webhook
   secret) pick up the new version on their next read — no redeploy required, since they
   read from Secret Manager at call time, not at startup.
3. Revoke the old version only after confirming the new one works end-to-end (one real
   status-update call succeeds).
4. **Workers never held any of these credentials** (per the trust-boundary design) — there
   is nothing to rotate on the worker side. Their only access is the job's signed URLs:
   bearer capabilities scoped to one object each, which expire on their own. If a worker-side leak is suspected, that's
   the sandbox-escape runbook below, not this one.

## Retention cleanup appears to have stopped

**Symptom**: bucket size growing without bound; artifacts older than 30/90 days still
present.

1. GCS lifecycle rules are **declarative, server-side policy** — not a cron job that can
   crash or get stuck. There's no process to restart.
2. Audit the bucket's lifecycle configuration directly (`gsutil lifecycle get` / console) —
   the most likely cause is a policy that was edited/removed, not a "job" failing.
3. Check bucket-size monitoring alerts for when growth started; correlate against any recent
   infrastructure change (a Terraform apply, a manual console edit).
4. Once the policy is fixed, no catch-up purge is normally needed: lifecycle rules apply to
   every object in the bucket that meets their conditions, including objects that already
   existed. Enforcement is asynchronous, though. A new or changed rule can take up to about
   24 hours to take effect, and deletions then happen in the background. Purge by hand only
   if storage cost or a retention commitment can't wait that long.

## Untrusted-code sandbox escape (suspected or confirmed)

**Symptom**: evidence that a worker VM's isolation was breached — e.g. unexpected outbound
connections, unexpected processes, an alert from host-level monitoring.

1. **Quarantine, don't delete**: stop (not terminate) the affected VM and any other VMs
   provisioned from the same image/batch, preserving disk state for forensics. Label them for
   quarantine first: the reconciler otherwise deletes overdue or orphaned VMs, and it skips
   labelled ones. Remove the label only when the investigation is finished.
2. **Rotate reachable secrets as a precaution** regardless of whether exposure is confirmed —
   the cost of unnecessary rotation is far lower than the cost of an actually-compromised
   credential going unrotated. Workers shouldn't have held any secrets by design (see
   Credential rotation above), so this step doubles as a verification of that design
   assumption.
3. **Audit VPC flow logs, VPC Service Controls violation logs, and the signed URLs issued
   for the job.** Confirm that the VM had no service account, that its traffic only went to
   the restricted Google API address (and the mirror), and that its signed URLs named only
   its own `jobs/<plan_id>/<attempt>/` prefix. This incident is exactly the test of whether
   the trust-boundary design held. Preserve a copy of that job's staged objects for the
   investigation, then delete them so its download URLs have nothing left to serve. Its upload URLs stay usable until they expire (they can't be
   revoked), so keep deleting anything new under the prefix until the last one has expired.
   The publisher ignores uploads for an attempt that is no longer `running`.
4. **Check the shared build cache wasn't the vector**: pre-merge VMs attach it
   `READ_ONLY`. If the affected job was a trusted post-merge cache build, roll the cache
   disk back to the previous version.
5. **File a postmortem before resuming any job on that worker image** — identify whether the
   escape was a toolchain/kernel vulnerability (needs an image/patch fix) versus a
   configuration gap (needs an isolation-boundary fix) before putting the image back into
   rotation.
