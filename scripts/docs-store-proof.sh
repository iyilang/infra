#!/usr/bin/env bash
set -euo pipefail
image=${IYI_DOCS_PIPELINE_IMAGE:?missing pinned pipeline image}
[[ "$image" =~ ^us-central1-docker\.pkg\.dev/iyi-lang/iyi/docs-pipeline@sha256:[0-9a-f]{64}$ ]] || {
  echo 'The store check requires the resolved pipeline image digest.' >&2; exit 1;
}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# Only repository-owned code receives credentials. It downscopes its GCS token
# to read-only bucket access; candidate image code receives files only.
python3 scripts/docs-store-mirror.py --out "$tmp/store" --generation "${TF_VAR_docs_pin_generation:-}"
chmod -R a+rX "$tmp/store"
chmod a+x "$tmp"
docker run --rm --network=none --user 10001:10001 --volume "$tmp/store:/docs-store:ro" \
  --env DOCS_DIR=/docs-store --entrypoint /opt/docs/bin/docs_read_current "$image" >"$tmp/result"
[[ $(wc -l <"$tmp/result") -eq 2 ]] || { echo 'Unexpected docs reader response.' >&2; exit 1; }
head -n 1 "$tmp/result" | jq -e '{generation, modules: (.modules | length), versions: ([.modules[].versions | length] | add // 0)} | select(.generation | type == "string" and length > 0)'
# A rollback can predate new catalog entries; validate the selected snapshot,
# not present-day coverage, before allowing the worker to install the pin.
if [[ "${IYI_DOCS_REQUIRE_CATALOG:-false}" == true && -z "${TF_VAR_docs_pin_generation:-}" ]]; then
  python3 scripts/docs-catalog-coverage.py --index "$tmp/result"
fi
