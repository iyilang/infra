# Domain cutover

This guide describes the gates for moving the package stack from temporary Firebase Hosting hostnames to custom domains. The site IDs and URLs below describe intended endpoints, not evidence that any site is deployed.

## Packs catalog database

Keep `deploy/packs.json` disabled until the shared newsletter instance is
provisioned and the bootstrap permissions and GitHub token are in place.
The packs credential step creates the writer only when its user and secret are
both absent. Partial credential state requires manual recovery. No passwords
or database URLs should be printed.

Enable `database_provision` and pin the `packs-catalog` image separately from
the website image. Cloud Scheduler runs the catalog job at 00:17, 06:17,
12:17, and 18:17 UTC. Wait for a successful job execution before setting
`database_ready` and switching the website image. The reader credential is
created with the `packs_read` database role only after a successful execution.
The apply provisions that credential after the plan gate and before deploying
the website revision. Its image builds without catalog data or a GitHub token.
The deployed `/health/catalog` response includes `refreshed_at` and reports
staleness with HTTP 503. Smoke warns on a stale catalog and fails if the refresh
time is missing or the health response is invalid.

Pause the scheduled job by setting `catalog_paused` to true. To undo the website
cutover, revert its image and reader flag changes through CI. For later schema
changes, release the catalog job first and let it migrate before releasing the
website image. Schema changes must remain compatible with the website revision
currently serving traffic.

After the catalog job exists, an owner can grant its service account job-level
invocation access proactively or if Scheduler receives a 403. The project IAM
condition may not take effect because Cloud Run is absent from the IAM
Conditions supported services list:

```sh
gcloud run jobs add-iam-policy-binding iyi-packs-catalog --region us-central1 --project iyi-lang --member=serviceAccount:iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com --role=roles/run.invoker
```

## Residual risks

The deployer retains project-wide `run.jobs.run`, a pre-existing permission; the
same CI identity can update the job. Scheduler uses the catalog job service
account, which has invoker access to that job. The writer is a default Cloud SQL
user with `cloudsqlsuperuser` privileges on the shared instance, including the
newsletter database. The job image is pinned and reviewed, and the job has no
inbound service. Adopting existing same-named users or secrets is an owner-only
action; the credential script checks the state described above, not provenance.

## Temporary endpoints

Each site has two Firebase Hosting hostnames:

| Site | Temporary hostnames |
| --- | --- |
| Proxy | `https://iyi-proxy.web.app`, `https://iyi-proxy.firebaseapp.com` |
| Checksum service | `https://iyi-sum.web.app`, `https://iyi-sum.firebaseapp.com` |
| Probe | `https://iyi-probe.web.app`, `https://iyi-probe.firebaseapp.com` |
| Try | `https://iyi-try.web.app`, `https://iyi-try.firebaseapp.com` |
| Guides | `https://iyi-guides.web.app`, `https://iyi-guides.firebaseapp.com` |

Keep responses on both hostnames for every site marked `noindex` while they are temporary. An `X-Robots-Tag: noindex` response header can cover non-HTML responses as well as pages. Do not rely on a `robots.txt` block as a substitute: a crawler must be able to read the response to see its `noindex` instruction.

When the public gate is true, the live Hosting deploy rewrites all Try paths, including `/`, to the Try service. The root serves the playground, and the API, MCP endpoint, `openapi.json`, and problem pages remain available. In closed mode, Hosting deploys before the Cloud Run IAM grants and the public smoke follows those grants. In zero-downtime mode, Hosting deploys after the Cloud Run release commits and its routes are smoked after publication; it is outside the traffic rollback. Both checks cover the playground and its noindex header on the temporary Hosting hostname and, when configured and active, the permanent hostname.

## Prepare the custom domains

Custom domains are selected by site in `deploy/custom-domains.json`. The legacy `custom_domains_enabled` flag defaults to `false`; setting it to `true` adds every configured domain. Enable associations only through the reviewed CI path.

Use the [Firebase Hosting custom domain setup](https://firebase.google.com/docs/hosting/custom-domain) for each site. Obtain the actual records and challenge from Firebase at cutover; do not invent or reuse verification values.

1. Add the ownership TXT record Firebase provides and retain it as instructed by Firebase.
2. Follow Firebase's selected setup flow for certificate provisioning. Advanced setup may provide an ACME DNS TXT challenge or an HTTP challenge file.
3. Add the A or AAAA records Firebase requests for that flow and remove conflicting records only as directed. Preserve unrelated DNS records, including mail records.
4. Confirm ownership, certificate provisioning, and the Firebase domain status before routing users to the custom hostname.

Google's Firebase Hosting documentation does not establish a general requirement to set Cloudflare records to DNS-only during certificate provisioning. That requirement is unverified; check the current provider guidance and the actual Firebase status for the domain.

## Switch public URLs

Set the `public_base_urls` input for each service to its intended public origin. The service configuration supplies the corresponding `PUBLIC_BASE_URL` environment variable. Confirm the application uses that value before changing traffic:

- Canonical links and sitemap URLs point to the permanent hostname.
- Open Graph URLs point to the permanent hostname.
- Client and release configuration uses the intended proxy and checksum endpoints.

The proxy and checksum URLs are transport endpoints; changing them does not change module identity or the identity recorded in `iyi.sum`. Do not rewrite module paths or checksum identity merely because a service hostname changes.

Keep `noindex` in place until the permanent hostname, metadata, certificate, and application behavior are ready. Once indexing is intentionally enabled for a permanent hostname, keep temporary hostnames marked `noindex` or redirect them to their corresponding permanent URLs. Verify the response for each hostname; do not assume a site-wide header can distinguish them.

## Checksum signing identity

Until production is ready, use only the clearly named staging key and a staging log. Never present staging checkpoints as production checkpoints.

This configuration creates no production signing key, checkpoint, or log before namespace readiness. A maintainer must explicitly choose the production signing key name before signing the first production checkpoint. The key name cannot change after a production checkpoint has been published. A later proxy or checksum URL change does not change that signing identity.

`production_namespace_ready` defaults to `false`. A production cutover requires a chosen key name and separately provisioned production storage and secret resources. The flag does not generate a production key or publish a checkpoint. Keep staging and production identities separate.

The main-branch CI job generates and validates the staging key in memory,
then sends it directly to Secret Manager. Terraform does not handle the key.

