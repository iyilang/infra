# Cost controls

These controls describe proposed infrastructure, not observed production billing.

- [Cloud Run scaling](../terraform/resource.google_cloud_run_v2_service.services.tf) uses zero minimum instances and caps the proxy, checksum, and probe services.
- The [bootstrap](../bootstrap/bootstrap.sh) creates private object buckets with uniform access. Runtime writers receive object-creation permissions on their assigned bucket. A privileged storage administrator can still change or delete objects.
- The bootstrap's image repository policy keeps the five most recent versions per package and deletes older versions after 30 days. An active image outside the retained set can be deleted.
- [Request log exclusion](../terraform/resource.google_logging_project_exclusion.iyi.tf) is limited by filter to successful requests for the named iyi services. Error-level logs remain.
- The [bootstrap budget alert](../bootstrap/bootstrap.sh) tracks $200 per month for this project. It does not stop spending or disable billing, and alerts can lag actual spend.
  The human bootstrap needs billing-account budget-list and budget-create access. It leaves an incompatible existing budget unchanged for human review.
- Immutable public responses use `Cache-Control: public, max-age=31536000, immutable, s-maxage=31536000`. The probe measures whether Hosting caches them; no CDN result is assumed before measurement.
- [Hosting version retention](../scripts/set-hosting-retention.sh) requests a limit of 10 finalized versions per site after an approved deployment. The API operation and actual retention have not yet been exercised.
- [Newsletter database](../terraform/resource.google_sql_database_instance.newsletter.tf), when enabled, uses a dedicated `db-f1-micro` in Iowa, POSTGRES_16 and 10 GiB SSD. [Google's list prices](https://cloud.google.com/sql/pricing) are $0.0105 per hour for compute and $0.000232877 per GiB-hour for SSD: approximately $9.37 for 730 hours. Used backup storage is $0.000109589 per GiB-hour, with network charges additional. Shared-core instances have no Cloud SQL SLA. This is list pricing, not observed billing.

- Try's serving front and runner each have a service-level maximum of one
  instance. A tagged candidate with 0% traffic is outside that service-level
  maximum, so rollout also sets a maximum of one instance per Try or runner
  revision. A serving runner and a candidate runner can run at the same time.
  Guides revisions are capped at two instances each. The private proof service
  has a zero minimum and a one-instance maximum: it incurs no instance compute
  charges while scaled to zero, but requests, logs and network traffic may
  incur charges.
- The runner has two vCPUs, 2 GiB of memory and a 512 MiB in-memory scratch volume.
  The container memory ceiling is below the submission's 3 GiB address-space
  limit and the watchdog's 2.5 GiB RSS threshold. If memory is exhausted first,
  the request fails and Cloud Run replaces the instance; the watchdog is an
  availability control, not a guaranteed memory boundary.
- `IYI_TRY_DAILY_RUNNER_SECONDS` defaults to 36,000. Its front-process counter
  resets on restart. Instance limits constrain normal scaling, but Cloud Run
  can temporarily exceed them during a deployment or traffic spike. Neither
  the budget alert nor the in-memory counter is a hard billing cap.

## Privilege boundaries

The deployer receives no Owner, Editor, project IAM administration, or service-account administration role. The human bootstrap grants `actAs` on each fixed runtime account individually. Pull-request plans use a separate read-only Workload Identity principal, not the deployer service account.

Google provider v8.11.0 supports `invoker_iam_disabled` for Cloud Run. [Google's public-access documentation](https://cloud.google.com/run/docs/authenticating/public) says changing that setting also requires `run.services.setIamPolicy`. The approved custom role grants that one permission project-wide. It can change invoker IAM on any Cloud Run service in this project.

For the tainted-runner recovery only, the human bootstrap can grant the deployer
one custom role containing only `run.services.delete` on the existing
`iyi-try-runner` service. The preflight requires exactly that service policy
and refuses effective project-level delete. The deployer's existing project-wide
`run.services.setIamPolicy` permission can alter service IAM beyond invoker
bindings; the temporary role does not constrain that existing privilege.

[Firebase's permissions documentation](https://firebase.google.com/docs/projects/iam/permissions#firebase-hosting-permissions) says custom roles cannot control Hosting. The deployer therefore receives `roles/firebasehosting.admin` on the project. It can update or delete any Hosting site there, including the default site. A deleted Hosting site's ID cannot be reactivated. Terraform's `prevent_destroy` and plan gate stop Terraform deletion, not a direct API call by the deployer. The plan identity does not receive this role.

The deployer can create project log exclusions and enable project APIs. Those permissions have project-wide effect. Artifact Registry writer access is scoped to the one bootstrapped repository; state-object access is scoped to the state bucket. CI has no budget permissions. The deployment jobs and the plan gate are not substitutes for those IAM boundaries.

The existing Firebase admin service account holds project-wide token-creator permission. The deployer must not be able to impersonate it. Effective permission checks and the first CI plan remain unproven until the one-time bootstrap has run.

## Documentation pipeline

The builder runs at most two instances, each with 2 vCPU and 4 GiB. It scales
to zero, but CPU is allocated and instance-based billing applies for each
instance's lifetime, including startup and idle time. An instance can remain
idle for about 15 minutes after its last request. The worker runs at most
one instance with 1 vCPU and 2 GiB, scales to zero, and uses request-based
billing. Its daily builder budgets are 28,800 seconds total, 14,400 seconds for
requests, and 7,200 seconds per owner. Those limits apply to builder time, not
to a monetary charge or every component.

Actual cost depends on instance lifetimes, requests, storage, and other charges.
No production billing estimate has been verified. The existing budget alert
remains in place.

## Packs catalog

The planned packs database shares the newsletter Cloud SQL instance. A scheduled
Cloud Run job adds execution, Cloud Scheduler, database storage and GitHub API
usage. Actual charges depend on use and billing; the instance is provisioned
only when the newsletter provisioning flag is enabled.

## Newsletter database credential

The trusted main CI job initializes the database credential outside Terraform state only if the newsletter user and all secret versions are absent. If both exist and the latest version is enabled, it makes no changes. If exactly one exists, or initialization fails after SQL accepted the user creation but before the secret version was added, it stops for manual recovery. Never enable database wiring while the credential state is partial or uncertain.

To recover, a human must inspect the Cloud SQL user and secret version metadata, then deliberately set a fresh password and add a matching secret version without printing either. Verify a database login using the intended connector before enabling wiring. Rotation is a separate reviewed human operation that coordinates the password, secret version and a new Cloud Run revision; it can interrupt connections. Do not put the credential in Terraform.

The `database_provision` flag defaults false. Turning it off can unblock a failed creation only if neither SQL resource was recorded in Terraform state. If creation may have completed outside state, inspect Cloud SQL and state first: the plan gate forbids imports and deletes, so resolve adoption or cleanup in a separately reviewed change. If the instance is in state, setting the flag false proposes deletion and is refused by the plan gate and deletion protections. Fix forward instead.
