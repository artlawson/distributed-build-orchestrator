# Infrastructure

No Terraform/IaC is checked in here, deliberately — the exercise explicitly states "You do
**not** need to... provision cloud resources," and a non-deployable, never-applied Terraform
tree would just be unverified prose wearing `.tf` extensions, which isn't more credible than
actual prose.

The real infrastructure design — components, their interactions, security boundaries, and
cost — is in [`../docs/architecture.md`](../docs/architecture.md). If this moved to an actual
build-out, the expected IaC shape would mirror that document's components: a Pub/Sub
topic + Cloud Run service module for ingestion, a Firestore database + Cloud Run service +
trusted staging VM for the control plane, a Cloud Run service for the publisher, a worker
instance template (no managed instance group: the dispatcher creates each single-use VM
by name, Spot first with on-demand fallback),
GCS buckets with the lifecycle rules from the architecture doc (30-day artifacts, 90-day
logs and results, short-lived job staging),
and a trust-boundary/networking module: Secret Manager, a dedicated worker VPC with no NAT
and no default route, Private Google Access to the restricted VIP, a private DNS zone,
egress firewall rules, a VPC Service Controls perimeter, no service account on the worker
template, per-zone read-only cache disks, and the read-only dependency mirror instance.
