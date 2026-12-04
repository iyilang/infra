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

As of 2026-12-03, Try and Guides bootstrap is applied and `IYI_TRY_ACCOUNTS_READY` is `true`. Public access is gated by `deploy/try-guides.json`, whose `public` value is `false` on this branch, so merging this change leaves Try and Guides closed to anonymous callers.

The public launch uses Firebase Hosting and the direct `run.app` URLs of `iyi-try` and `iyi-guides`. Once the gate opens, those URLs are public by design. All callers share one identity, so every request reports `{"ip":"unknown","source":"shared"}`. The global daily budget (`IYI_TRY_DAILY_RUNNER_SECONDS`, default 36,000) bounds the runner time that all callers share. No load balancer, per-IP limiter, or Cloud Armor is part of this launch. `iyi-try-runner` stays invokable only by the Try runtime account.

`try_accounts_ready` defaults to false. The Try and Guides runtime-account
lookups, Cloud Run services, Hosting sites, deploys, smoke checks, and retention
changes remain disabled until the three accounts exist. After the bootstrap
preflight and `--apply`, set the repository variable
`IYI_TRY_ACCOUNTS_READY` to `true` and merge a reviewed infra change. Changing
the variable alone does not trigger CI.

Each main-branch deployment first closes Try and Guides to anonymous callers. The closure removes the `allUsers` and `allAuthenticatedUsers` invoker bindings from both services, enforces invoker IAM, and checks that anonymous requests to both `run.app` health endpoints and both temporary Hosting health endpoints are refused. The apply job then applies the images and runs the authenticated previews. The deploy step publishes the live Try and Guides Hosting configurations only while the public gate is `true`.

Anonymous access first becomes possible at the step `Open Try and Guides to anonymous callers`. That step runs after the smoke checks and the newsletter credential step, and before containment. It adds `allUsers` with `roles/run.invoker` to `iyi-try`, then to `iyi-guides`, and it refuses to open if `iyi-try-runner` already has a public member. The next step, `Smoke anonymous Try and Guides`, checks what anonymous callers see. The runner refuses them. Both fronts answer their health endpoints, Guides serves with noindex, and the Try root redirects to `https://guides.iyi.dev/`. The identity check reports the shared identity for normal requests through Hosting and for forged address headers sent through Hosting and directly to the front. That smoke starts no runner work, so it spends no daily budget. The containment step, the last step in the job, closes both services again after any failure or cancellation.

A run lost between the open step and containment leaves both services open until an operator closes them with the rollback commands below. Every main-branch run also closes Try and Guides from the closure until the open step. That window is the price of proving each deployment before anonymous callers reach it, and its length is not yet measured.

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
the no-egress control. Public traffic depends on the shared-identity smoke, not on a client-IP boundary.
The temporary Hosting sites send `X-Robots-Tag: noindex, nofollow`. Custom domains are created only when
`IYI_CUSTOM_DOMAINS_ENABLED` is `true`.
The [cutover guide](docs/CUTOVER.md) covers domains and checksum identity.

### Launch order and rollback

Before the gate opens, these must be true, in this order:

1. `iyilang/try#11` (runner memory accounting) and `iyilang/guides#16` (English learning examples) are merged, and `deploy/images.json` pins their merged commits. This change does not move the pins.
2. Set the repository variable `IYI_CUSTOM_DOMAINS_ENABLED` to `true`, then merge a reviewed change. Firebase creates the custom domains for `guides.iyi.dev` and `try.iyi.dev`. The same flag also creates `proxy.iyi.dev` and `sum.iyi.dev`, which the configuration already lists, so finish those two first or accept that they wait for DNS.
3. Read the records Firebase requires for each domain, from the Firebase console (Hosting, Custom domains) or from `terraform output -json custom_domain_dns_updates` with read access to the Terraform state. Add those records at the DNS host for `iyi.dev` and keep every existing record, including mail records. Add to an existing TXT set rather than replacing it. The record types and values come from Firebase, never from this repository.
4. Wait until Firebase reports ownership active and an issued certificate for both domains.
5. Set the repository variable `IYI_PUBLIC_BASE_URLS` to `{"iyi-guides":"https://guides.iyi.dev","iyi-try":"https://try.iyi.dev"}`. The next main push applies it, so canonical and discovery links use the custom domains before the gate opens.
6. Merge a reviewed change that sets `"public": true` in `deploy/try-guides.json`. That merge runs the main apply, which opens Try and Guides only after its checks pass.

### Rollback

Closing comes first, and CI can do it. Set `"public": false` in `deploy/try-guides.json` in a reviewed change and merge it. The main apply closes both services before it deploys anything, and it verifies the refusal.

If CI cannot run, a person with deployer access closes both services with these commands. They change only IAM and the invoker check. A remove command for a binding that is already absent may report an error, so read its output before assuming a failure.

```sh
for service in iyi-try iyi-guides; do
  for member in allUsers allAuthenticatedUsers; do
    gcloud run services remove-iam-policy-binding "$service" --project=iyi-lang --region=us-central1 \
      --member="$member" --role=roles/run.invoker --quiet
  done
  gcloud run services update "$service" --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet
done
curl -sS -o /dev/null -w '%{http_code}\n' "$(gcloud run services describe iyi-try --project=iyi-lang --region=us-central1 --format='value(status.url)')/health"
curl -sS -o /dev/null -w '%{http_code}\n' "$(gcloud run services describe iyi-guides --project=iyi-lang --region=us-central1 --format='value(status.url)')/health"
curl -sS -o /dev/null -w '%{http_code}\n' https://iyi-guides.web.app/health
```

Each verification request must return 401 or 403, or 404 when no live release exists. Ingress needs no change: both fronts already accept all traffic by design, and the runner keeps its IAM requirement.

DNS is the effective rollback for the custom domains. Remove the records added for `guides.iyi.dev` and `try.iyi.dev`, then remove those domains in the Firebase console. Do not set `IYI_CUSTOM_DOMAINS_ENABLED` to `false` to undo them: Terraform would plan to destroy the associations, and their `PREVENT` deletion policy and the plan gate refuse that. Removing a domain from Terraform state is outside this rail.

The Try root redirect stays in the last live release of `iyi-try` until a later release replaces it. The redirect answers without calling the runner, so keeping it while the gate is closed exposes nothing. Visitors it sends to Guides are refused there until the gate opens. To remove the redirect, roll back the `iyi-try` Hosting release in the Firebase console (Hosting, `iyi-try`, Release history).

## Security and license

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
This repository is licensed under the [Apache License 2.0](LICENSE).
