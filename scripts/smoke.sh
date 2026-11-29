#!/usr/bin/env bash
set -euo pipefail
images=${TF_VAR_service_images:?TF_VAR_service_images is required}
if jq -e 'has("iyi-probe-public")' <<<"$images" >/dev/null; then
  result=$(curl --fail --silent --show-error https://iyi-probe.web.app/public/_probe/health)
  [[ "$result" == ok ]] || { echo 'Probe health did not return ok.' >&2; exit 1; }
  echo 'Probe health: ok'
fi
if jq -e 'has("iyi-packs")' <<<"$images" >/dev/null; then
  curl --fail --silent --show-error https://iyi-packs.web.app/health
fi
