# iyi infrastructure

Infrastructure configuration for the iyi module proxy, checksum service, and
probe. The configuration describes intended resources, not deployed services.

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

Try and Guides bootstrap is applied and `IYI_TRY_ACCOUNTS_READY` is `true`. The committed `deploy/try-guides.json` gate enables public release after the main deployment's checks pass. With `IYI_PUBLIC_BASE_URLS` unset, the release serves Guides at `https://iyi-guides.web.app/` and redirects `https://iyi-try.web.app/` to Guides. The permanent domains can be selected after Firebase verifies their ownership and certificates. Once `IYI_PUBLIC_BASE_URLS` names them, every main apply checks that readiness before Terraform runs, whether or not the public gate is open.

The public launch uses Firebase Hosting and the direct `run.app` URLs of `iyi-try` and `iyi-guides`. Once the gate opens, those URLs are public by design. All callers share one identity, so every request reports `{"ip":"unknown","source":"shared"}`. The global daily budget (`IYI_TRY_DAILY_RUNNER_SECONDS`, default 36,000) bounds the runner time that all callers share. No load balancer, per-IP limiter, or Cloud Armor is part of this launch. `iyi-try-runner` stays invokable only by the Try runtime account.

`try_accounts_ready` defaults to false. The Try and Guides runtime-account
lookups, Cloud Run services, Hosting sites, deploys, smoke checks, and retention
changes remain disabled until the three accounts exist. After the bootstrap
preflight and `--apply`, set the repository variable
`IYI_TRY_ACCOUNTS_READY` to `true` and merge a reviewed infra change. Changing
the variable alone does not trigger CI.

With the public gate open and both fronts already serving, an admitted main run
keeps the serving revisions and their public IAM bindings in place while it
stages tagged candidates at 0% traffic. It records the previous revisions and
the live Hosting versions in the Terraform state bucket before changing
traffic. The plan gate still rejects unexpected deletions and replacements.

The candidate front tags inherit the public services' IAM and are anonymously
reachable before promotion. Their random per-run tags are not an access
boundary: principals able to read Cloud Run service metadata or the state bucket
can see them. The runner keeps its invoker IAM check, and an anonymous request
to its candidate tag must return 403.

The retained `iyi-try-proof` service exercises the currently serving and
candidate Try images against the candidate runner using the existing Try
runtime service account. Its service-level invoker binding names the deployer;
inherited project-level principals may also have invocation rights. A
temporary runner custom audience lets the proof front mint a token for the
runner tag. The audience is removed before promotion; it is a service-level
setting, not part of an individual runner revision. The promoted runner
revision is the same immutable revision exercised through the proof service.

After the tagged proofs pass, the release promotes runner, Try and Guides in
that order, with a live smoke after each promotion. Hosting is then deployed
and the public routes are checked. The recorded serving revisions and live
Hosting versions are restored in reverse order if a pre-commit step fails or
is cancelled. A single durable commit decision follows the successful live
checks; recovery finishes bookkeeping rather than rolling back after that
decision. A failed rollback is reported as unverified.

This is a no-planned-closure rollout, not a guarantee against cold-start
failures or interrupted control-plane operations. If GitHub, GCP or the runner
is unavailable, or a run is force-cancelled, recovery can be delayed until
another admitted run or operator action. Cached responses can outlive a
traffic rollback. The in-memory runner budget resets on restart.

When the public gate is false, the emergency path still quarantines both
fronts. A first launch with both fronts private uses the private proof and
opens them only after the checks pass. Unknown or divergent state refuses
automatic promotion rather than closing a front that is already serving.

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

The recovery job uses a separate runner and depends on GitHub Actions, the
current main-ref read, cloud authentication and the durable release record.
If it cannot restore a pre-commit release, inspect the record and the live
traffic before taking an operator action. For emergency closure, use the
incident commands below. Do not set `try_accounts_ready` false as containment:
that asks Terraform to delete the protected Hosting sites.

`IYI_TRY_DAILY_RUNNER_SECONDS` sets the front's daily budget; its default is
36,000 seconds. The serving front and runner each have a service-level maximum
of one instance and runner concurrency is one. A tagged 0%-traffic runner
candidate has its own one-instance revision cap and can run beside the serving
runner during proof. [Cloud Run can temporarily exceed configured instance
maximums](https://cloud.google.com/run/docs/configuring/max-instances-limits#handle-traffic-spikes)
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
4. Set `IYI_PUBLIC_BASE_URLS` to `{"iyi-guides":"https://guides.iyi.dev","iyi-try":"https://try.iyi.dev"}` and merge a reviewed infra change. The next main apply checks custom-domain readiness before Terraform, even while the public gate is closed. It stops unless both domains are selected and show active ownership, an active host and an issued certificate. While the gate is open, the release also publishes the matching Try redirect and checks the permanent paths. When the gate is closed, quarantine must also prove refusal on associated domains whose ownership is active.

### Read-only release checks

During the first main run, compare the traffic targets to the previous
revisions before promotion, and to the candidate revisions after it. These
commands inspect the control plane; they do not by themselves prove which
revision served an individual Hosting request.

```sh
for service in iyi-try-runner iyi-try iyi-guides iyi-try-proof; do
  gcloud run services describe "$service" \
    --project=iyi-lang --region=us-central1 --account=jason@waldrip.net \
    --format='json(metadata.name,metadata.generation,status.observedGeneration,status.traffic,status.conditions)'
done
gcloud storage ls gs://iyi-lang-tfstate/try-release/ --account=jason@waldrip.net
gcloud storage cat gs://iyi-lang-tfstate/try-release/current.json \
  --account=jason@waldrip.net | jq '{tx, services: (.services | map_values(.revision))}'
curl --fail --silent --show-error --header 'Cache-Control: no-cache' \
  "https://iyi-guides.web.app/?release-check=$(date +%s)"
curl --fail --silent --show-error "https://iyi-try.web.app/health"
```

The CI run must also show the tagged proofs, each ordered promotion and the
public smoke passing. Inspect the run's recovery output if any step failed.
Cloud Run retains up to 1,000 revisions per service and automatically removes
older non-addressable revisions at the limit. Candidate tags and preview
channels are removed by the release, recovery or next-run preflight.

### Rollback

Set `"public": false` in `deploy/try-guides.json` in a reviewed change and merge it. The main apply closes both fronts before applying. If validation, build, or apply fails, the independent recovery job attempts the same closure on a fresh runner.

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

Closing IAM leaves the existing Hosting release in place, including the Try root redirect. Previously cached public pages may remain available after closure. Guides HTML advertises `max-age=300, s-maxage=600`; immutable assets can remain cached longer. That residual is accepted because the content is public by design.

Keep the custom-domain associations and DNS records in place during rollback. Removing a selected site or setting `IYI_CUSTOM_DOMAINS_ENABLED` to `false` after creating additional domains proposes deletion, which the deletion policy and plan gate refuse.

## Security and license

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
This repository is licensed under the [Apache License 2.0](LICENSE).
