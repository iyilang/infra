#!/usr/bin/env bash
set -euo pipefail
images=${TF_VAR_service_images:?TF_VAR_service_images is required}
if jq -e 'has("iyi-probe-public")' <<<"$images" >/dev/null; then
  result=$(curl --fail --silent --show-error https://iyi-probe.web.app/public/_probe/health)
  [[ "$result" == ok ]] || { echo 'Probe health did not return ok.' >&2; exit 1; }
  echo 'Probe health: ok'
fi
if jq -e 'has("iyi-packs")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    curl --fail --silent --show-error https://iyi-packs.web.app/health >"$tmp/health"
    printf ok | cmp -s - "$tmp/health" || { echo 'Packs health did not return ok.' >&2; exit 1; }
    status=$(curl --silent --show-error --output "$tmp/body" --dump-header "$tmp/headers" --write-out '%{http_code}' https://iyi-packs.web.app/)
    [[ "$status" == 200 ]] || { echo "Packs returned HTTP $status." >&2; exit 1; }
    grep -iqE '^x-robots-tag:[[:space:]]*.*noindex' "$tmp/headers" || { echo 'Packs noindex header missing.' >&2; exit 1; }
    grep -Fq '<link rel="canonical" href="https://iyi-packs.web.app/">' "$tmp/body" || { echo 'Packs canonical link missing.' >&2; exit 1; }
    echo 'Packs health and homepage: ok'
  )
fi
