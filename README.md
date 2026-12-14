# iyi infrastructure

Infrastructure configuration for the iyi module proxy, checksum service, and
probe. The configuration describes intended resources, not deployed services.

## Packs catalog

`deploy/packs.json` keeps database provisioning and reader wiring disabled by default.
Once the shared Cloud SQL instance and bootstrap permissions are in place, the
catalog runs as a scheduled Cloud Run job with a separate image and identity.
The website remains on its existing catalog until the reader flag is enabled.
See [cutover](docs/CUTOVER.md) for ordering and rollback.

## CI

The Terraform workflow validates every pull request. For a pull request from a
branch in this repository, the plan job authenticates with a read-only
Workload Identity principal, checks the plan, and posts a summary to the PR.
Fork pull requests run the credential-free validation job only.

Validation wraps each check with the pinned stoop action. Terraform initialization
runs every time to prepare providers for the checks, and image builds and cloud
operations run every time because they produce artifacts or change or inspect
live state. The action lets only default-branch runs record proofs; pull requests
can read but do not write them. Validation has no OIDC permission, so its cache
is unattested and pull requests reject it and run the checks. Main can reuse its
own proofs. PR skips require an attested recording path that preserves the
credential-free validation boundary.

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

Try and Guides bootstrap is applied and `IYI_TRY_ACCOUNTS_READY` is `true`. The committed `deploy/try-guides.json` gate enables public release after the main deployment's checks pass. With `IYI_PUBLIC_BASE_URLS` unset, the release serves Guides at `https://iyi-guides.web.app/` and the Try playground at `https://iyi-try.web.app/`. The permanent domains can be selected after Firebase verifies their ownership and certificates. Once `IYI_PUBLIC_BASE_URLS` names them, every main apply checks that readiness before Terraform runs, whether or not the public gate is open.

The public launch uses Firebase Hosting and the direct `run.app` URLs of `iyi-try` and `iyi-guides`. Once the gate opens, those URLs are public by design. All callers share one identity, so every request reports `{"ip":"unknown","source":"shared"}`. The global daily budget (`IYI_TRY_DAILY_RUNNER_SECONDS`, default 36,000) bounds the runner time that all callers share. No load balancer, per-IP limiter, or Cloud Armor is part of this launch. `iyi-try-runner` stays invokable only by the Try runtime account.

`try_accounts_ready` defaults to false. The Try and Guides runtime-account
lookups, Cloud Run services, Hosting sites, deploys, smoke checks, and retention
changes remain disabled until the three accounts exist. After the bootstrap
preflight and `--apply`, set the repository variable
`IYI_TRY_ACCOUNTS_READY` to `true` and merge a reviewed infra change. Changing
the variable alone does not trigger CI.

`deploy/try-release.json` selects the release path and currently sets `zero_downtime` to `false`. In closed mode, the main run removes public IAM members from both fronts, verifies that uncached origin requests are refused, releases any traffic pins, plans and applies Terraform, and proves private previews. Hosting publishes Try and Guides only when the public gate is true; with ready accounts and that gate true, the run opens the fronts and checks the anonymous paths after the existing checks. If traffic already follows LATEST and there is no pending release, reconciliation and unpin leave it unchanged.

When `zero_downtime` is enabled and both fronts and the runner meet the driver's safety checks, the run pins their serving revisions before planning. After apply, it stages candidates and proves and releases the runner, Try, and Guides in that order. The runner compatibility proof uses the old Try image against the candidate runner; the candidate Try image is proven through its tag after the runner is promoted. A direct-service smoke precedes transaction commit. Hosting deploys after commit, followed by a Hosting route smoke. Hosting is outside the traffic transaction, so a Hosting failure does not roll back the committed service revisions. The flag remains false until a separate reviewed change enables it.

With the flag enabled, first launch, closed or mixed fronts, and other non-eligible states use the closed path. An unverifiable prior rollback refuses the zero-downtime path. The release driver records active work in the state bucket; recovery checks record ownership before rolling back. The main revision is checked through the start of the runner release and before quarantine, but not between runner promotion and commit.

Failed and normally cancelled admitted apply jobs attempt in-job recovery. A separate recovery runner also handles failed validation, build, or apply jobs, serialized with apply. In closed mode, recovery checks the main revision and quarantines without reading the state bucket. In zero-downtime mode, recovery rolls back only the run's own active record without a main-tip check; quarantine still requires the current main revision. If GitHub or cloud authentication is unavailable, quarantine may be impossible. If the state store is unavailable, zero-downtime recovery cannot read the record, and the next main run must reconcile it. A force-cancel can prevent both recovery jobs from running.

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

The recovery job uses a separate runner and depends on GitHub Actions and cloud
authentication. Quarantine also depends on the current main-ref read; zero-downtime
rollback needs the state store. If it cannot close both fronts, use the incident commands below. Do not set
`try_accounts_ready` false as containment: that asks Terraform to delete the
protected Hosting sites.

`IYI_TRY_DAILY_RUNNER_SECONDS` sets the front's daily budget; its default is
36,000 seconds. The front and runner each have a configured maximum of one
instance, and runner concurrency is one. [Cloud Run can temporarily exceed the
configured instance maximum](https://cloud.google.com/run/docs/configuring/max-instances-limits#handle-traffic-spikes)
during traffic spikes or deployments. The in-memory budget resets on a front
restart and does not impose a persistent spending cap.

The runner requires Cloud Run invoker IAM and grants the front runtime account
access. Its ingress is `ALL` because the front calls its `run.app` URL without
VPC egress; an internal-only setting would reject that path. No VPC egress
policy is configured, so the runner's per-submission syscall confinement is
the no-egress control. Public traffic depends on the shared-identity smoke, not on a client-IP boundary.
The temporary Hosting sites send `X-Robots-Tag: noindex, nofollow`. The
committed `deploy/custom-domains.json` selects individual custom domains;
`IYI_CUSTOM_DOMAINS_ENABLED=true` adds every configured domain whose site exists.
Try and Guides domains remain deferred until their accounts are ready.
The [cutover guide](docs/CUTOVER.md) covers domains and checksum identity.

### Launch order and rollback

For the Hosting-hostname launch:

1. `iyilang/try#11` (runner memory accounting) and `iyilang/guides#16` (English learning examples) are merged, and `deploy/images.json` pins their merged commits. This change does not move the pins.
2. Leave `IYI_PUBLIC_BASE_URLS` unset, or explicitly set both Try and Guides to their `web.app` origins.
3. Merge a reviewed change that sets `"public": true` in `deploy/try-guides.json`. The main apply opens Try and Guides only after its checks pass.

For the later custom-domain cutover:

1. `deploy/custom-domains.json` selects `guides.iyi.dev` and `try.iyi.dev`. Leave `IYI_CUSTOM_DOMAINS_ENABLED` unset so it does not also select `proxy.iyi.dev` and `sum.iyi.dev`.
2. Read the current records Firebase requires from the Firebase console or from `terraform output -json custom_domain_dns_updates`. Add them at the DNS host for `iyi.dev`, preserving existing records, including mail records and existing TXT values.
3. Wait until Firebase reports active ownership, host and issued certificate for both domains. Firebase can remove a domain whose ownership is not verified within 30 days.
4. Set `IYI_PUBLIC_BASE_URLS` to `{"iyi-guides":"https://guides.iyi.dev","iyi-try":"https://try.iyi.dev"}` and merge a reviewed infra change. The next main apply first runs the custom-origin readiness check, even while the public gate is closed. It stops unless both domains are selected and show active ownership, an active host and an issued certificate. Only after that check does Terraform change `GUIDES_URL` and `TRY_URL`. While the gate is open, the same apply also publishes the Try playground and checks the permanent paths. Do not merge a change while a custom domain has active ownership but a provisioning certificate: quarantine cannot prove its refusal, and the main run stops before it deploys, in any mode.

### Rollback

To close the public release, merge a reviewed change setting `"public": false` in `deploy/try-guides.json`. To leave the zero-downtime path while keeping the public release enabled, set `"zero_downtime": false` in `deploy/try-release.json` instead. The next main run reconciles the prior transaction, closes both fronts, verifies and removes recorded pins, then deploys through the closed path. An unknown tag, audience, or unreadable state can still refuse the run and needs investigation.

For a failed zero-downtime run, inspect `try-release/active.json`, `current.json`, and the run's history in `gs://iyi-lang-tfstate` and verify the serving revisions. The recovery helper rolls an owned uncommitted record back in reverse service order; a committed record stays committed. A failed rollback can require quarantine, and a verdict that cannot identify a safe state refuses rather than patching an unknown revision. A Hosting failure after commit requires its own corrective deployment.

Before enabling zero-downtime, capture the current Cloud Run traffic, IAM, audience and Hosting rewrite state. On the first staged run, monitor the public Try and Guides paths and check the run's step outcomes, single 100% revision targets, absence of temporary tags and runner audiences, unchanged IAM, the committed history record and absence of `active.json`. An inert-template-change run is needed to exercise candidate proofs and promotions; a no-candidate rehearsal cannot prove those paths.

If CI cannot close the release, an authorized incident operator can run the following in Cloud Shell. It removes every service-level public IAM member and enables invoker checks on both fronts.

```sh
set -uo pipefail
failed=0
for service in iyi-try iyi-guides; do
  if policy=$(gcloud run services get-iam-policy "$service" --project=iyi-lang --region=us-central1 --format=json) &&
     bindings=$(jq -r '.bindings[]? | .role as $role | (.members // [])[] |
       select(. == "allUsers" or . == "allAuthenticatedUsers") | [$role, .] | @tsv' <<<"$policy"); then
    if [[ -n "$bindings" ]]; then
      while IFS=$'\t' read -r role member; do
        gcloud run services remove-iam-policy-binding "$service" --project=iyi-lang --region=us-central1 \
          --member="$member" --role="$role" --all --quiet || echo "Removal failed; checking $service again." >&2
      done <<<"$bindings"
    fi
  else
    echo "Could not read public IAM members on $service." >&2
    failed=1
  fi
  gcloud run services update "$service" --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet || failed=1
  if ! policy=$(gcloud run services get-iam-policy "$service" --project=iyi-lang --region=us-central1 --format=json) ||
     ! jq -e 'type == "object" and all(.bindings[]?; all((.members // [])[]; . != "allUsers" and . != "allAuthenticatedUsers"))' <<<"$policy" >/dev/null; then
    echo "Public IAM removal is not verified on $service." >&2
    failed=1
  fi
done
if (( failed )); then echo "Closure is not verified; investigate both services and sites." >&2; exit 1; fi
```

Verify `/health` and a dynamic path (`/openapi.json` for Try, `/installing` for Guides) through both direct `run.app` and existing Hosting hostnames. Use a unique query string and `Cache-Control: no-cache` on each request. Each response must be 401 or 403, with no positive `Age` or hit marker in `Via` or `X-Cache` headers; a 404, DNS failure, or failed request does not prove origin closure. Check associated custom domains too, except those Firebase explicitly reports as `OWNERSHIP_MISSING` or `OWNERSHIP_PENDING`. A missing or unknown ownership field still requires a probe, and an unreadable domain listing fails closure verification. If a site has no live Hosting release, verify its absence through the Hosting API rather than treating a 404 as origin proof.

Closing IAM leaves the existing Hosting release in place. Previously cached public pages may remain available after closure. Guides HTML advertises `max-age=300, s-maxage=600`; immutable assets can remain cached longer. That residual is accepted because the content is public by design.

Keep the custom-domain associations and DNS records in place during rollback. Removing a selected site or setting `IYI_CUSTOM_DOMAINS_ENABLED` to `false` after creating additional domains proposes deletion, which the deletion policy and plan gate refuse.

## Security and license

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
This repository is licensed under the [Apache License 2.0](LICENSE).
