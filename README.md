# iyi infrastructure

Infrastructure configuration for the iyi module proxy, checksum service, and
probe. The configuration describes intended resources, not deployed services.

## CI

The Terraform workflow validates every pull request. For a pull request from a
branch in this repository, the plan job authenticates with a read-only
Workload Identity principal, checks the plan, and posts a summary to the PR.
Fork pull requests run the credential-free validation job only.

The PR job checks whether the remote state object exists without reading it. If
it does not, the job posts that the first `main` apply must initialize state
and succeeds without running a plan. An existing-state PR plan uses
`-lock=false` to avoid giving the PR identity write access. It also uses `-refresh=false`: the Firebase Hosting API answers the
federated token the PR identity presents with HTTP 401 (measured in PR #5, where
Cloud Run answered 200 to the same token), so a refresh fails on every Hosting
site. The PR plan therefore compares the configuration to the last applied state
and cannot see changes made outside Terraform; the `main` job refreshes. It is advisory and
can reflect stale state during a concurrent apply; the `main` job runs its own
plan with locking, checks it, and then applies it.

Failed Terraform commands print bounded, redacted diagnostics. The plan JSON,
saved plan, and state are not printed. Redaction covers known credential
patterns, not every possible secret, so never put private values in inputs.

The plan principal can read Terraform state. The configuration will record
project and resource identifiers, service-account metadata, image references,
public base URLs, bucket and secret names, and deployment settings. The budget
and private signing keys are outside Terraform. Do not put credentials or
private values in image references, URLs, resource labels, or other inputs.

On a push to `main`, the apply job builds and pushes the probe image, plans
and applies infrastructure, then deploys Firebase Hosting configuration. The
proxy and checksum Hosting configurations are deployed when their images are
configured. Neither deploys nor Terraform plans run from a workstation.

## One-time trust bootstrap

CI cannot authenticate until its Workload Identity provider and state bucket
exist. A maintainer reviews `bootstrap/bootstrap.sh --dry-run`, then runs the
script's `--apply` mode once using an authenticated gcloud CLI account. The
script does not use Application Default Credentials. It creates the fixed
trust resources and resource-scoped bindings printed by the dry run.

The script prints the project, provider, and deployer service-account values
for the repository variables. A maintainer can set them with the printed
`gh variable set` commands. The billing account ID is supplied to the script
at runtime. The script does not write it to local files or logs; Google Cloud
may retain billing resource names in its own audit logs.

Before `--apply`, and before re-running it against a project that already has runtime accounts, complete this operator preflight. The script reads what it can and reports drift; it cannot read inherited grants, so steps 2 and 4 are manual.

1. Billing link. `gcloud billing projects describe iyi-lang --format=json` must show `billingEnabled: true` and the billing account you will supply. The script enables the Cloud Billing API it reads, then refuses any other account before changing the budget, without printing either ID.
2. Inherited grants. `gcloud projects get-ancestors iyi-lang --format=json` lists the organization and folders above the project. For each one, run `gcloud organizations get-iam-policy ORGANIZATION_ID --format=json` or `gcloud resource-manager folders get-iam-policy FOLDER_ID --format=json`. No binding may name a runtime account (`iyi-try`, `iyi-try-runner`, `iyi-guides`, or any account in the script) as a member.
3. Runtime accounts. `--check` reports as drift any project role on a runtime account, any account grant beyond the deployer's `roles/iam.serviceAccountUser`, and any user-managed key. Review each by hand. The script never removes a grant or key.
4. Registry cleanup. `gcloud artifacts repositories describe iyi --project=iyi-lang --location=us-central1 --format=json` should show active cleanup policies. If they are absent or in dry-run mode, `--apply` stops. Pass `--activate-registry-cleanup` only after reviewing images older than 30 days that deployments and rollbacks still use, because activation deletes them.

The budget belongs to the human bootstrap rather than the CI identity because
it is administered through the billing account. Re-running the bootstrap
checks the existing budget and refuses an incompatible or ambiguous match.
To change a budget, review it in the Cloud Billing console or use the
`gcloud billing budgets update` command template printed on a mismatch.

The bootstrap and CI permissions are documented in [docs/COST.md](docs/COST.md).

## Try and guides readiness

As of 2026-12-02, Try and Guides bootstrap is applied and `IYI_TRY_ACCOUNTS_READY` is `true`; deployment and public access remain gated.

`try_accounts_ready` defaults to false. The Try and Guides runtime-account
lookups, Cloud Run services, Hosting sites, deploys, smoke checks, and retention
changes remain disabled until the three accounts exist. After the bootstrap
preflight and `--apply`, set the repository variable
`IYI_TRY_ACCOUNTS_READY` to `true` and merge a reviewed infra change. Changing
the variable alone does not trigger CI. Each main-branch deployment first closes
existing Try and Guides services to anonymous callers and applies new images
with invoker IAM enforced. CI then tests authenticated Hosting previews,
including the runner, hello, and the shared identity on normal and forged-header
requests. A passing proof does not enable anonymous invocation or deploy live
Try or Guides Hosting. Before public launch, a load-balancer boundary must be
built and proven to overwrite the client identity, deny direct `run.app`
bypass, and prevent equivalent spoofing through internal ingress.

The deployer receives invoker access to the two private services for this
proof. Run 47009769314 verified that Hosting forwards the proof identity to a
private backend. The preview smoke alone does not prove platform scratch
enforcement, OOM replacement, PID identity, or cleanup between submissions.

The failed first runner start left `iyi-try-runner` tainted in Terraform state.
The plan gate permits a delete-then-create only for that exact resource when
Terraform's `action_reason` is `replace_because_tainted`, its before-state has
deletion protection off and no ready revision or URI (null in the unrefreshed
PR plan, empty in the refreshed main plan), and its invoker check is
enabled. The checked main apply also requires a different resolved image digest
and verifies the live runner has no ready revision or traffic, exactly the
temporary service-scoped delete grant, and no effective project-level delete.
Advisory PR plans contain tags and cannot prove the digest changed. The
allowlisted invoker creates remain permitted; IAM updates and all other
deletions and replacements remain forbidden.

After this recovery change merges, a human runs
`bootstrap/bootstrap.sh --dry-run --grant-runner-recovery-delete`, then
`bootstrap/bootstrap.sh --apply --grant-runner-recovery-delete` in the command
palette. The opt-in role contains only `run.services.delete` and is bound only
to the deployer on the existing runner service. Cloud Run does not support a
project-level `resource.name` condition for this operation. A PR plan reports a
missing grant as a notice; the checked main apply refuses it. After the runner
becomes healthy, run `bootstrap/bootstrap.sh --apply --revoke-runner-recovery-delete`
and remove this recovery exception together. The service-scoped binding is
expected to disappear when the old service is deleted; verify it on the new
service. Revoking an already absent binding is a no-op. The unbound custom role
remains in the project.

The final apply step attempts to close and verify both services after a failed
or cancelled run. GitHub cannot guarantee that step after force cancellation,
runner loss, or an authentication failure. In those cases an authorized
incident operator must independently use the Cloud Run console to enable
invoker IAM and restrict ingress to internal for both `iyi-try` and
`iyi-guides` in `us-central1`. Verify that anonymous requests to both run.app
health endpoints and both Hosting health endpoints are refused. If either
remains reachable, contain the public route separately and investigate effective
IAM and Hosting access. Do not flip `try_accounts_ready` false as containment:
that asks Terraform to delete the protected Hosting sites.

`IYI_TRY_DAILY_RUNNER_SECONDS` sets the front's daily budget; its default is
36,000 seconds. The front runs one instance and the runner runs at most one
instance with concurrency one. The budget is in memory and resets on a front
restart, so it is not a persistent spending limit.

The runner requires Cloud Run invoker IAM and grants the front runtime account
access. Its ingress is `ALL` because the front calls its `run.app` URL without
VPC egress; an internal-only setting would reject that path. No VPC egress
policy is configured, so the runner's per-submission syscall confinement is
the no-egress control. The deployed probe and the Hosting client-IP boundary
must pass review before public traffic. The temporary Hosting sites send
`X-Robots-Tag: noindex, nofollow`; no links or custom domains are created here.
The [cutover guide](docs/CUTOVER.md) covers domains and checksum identity.

## Security and license

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
This repository is licensed under the [Apache License 2.0](LICENSE).
