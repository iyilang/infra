#!/usr/bin/env bash
set -euo pipefail
image=${IYI_DOCS_PIPELINE_IMAGE:?missing pinned pipeline image}
[[ "$image" =~ ^us-central1-docker\.pkg\.dev/iyi-lang/iyi/docs-pipeline@sha256:[0-9a-f]{64}$ ]] || {
  echo 'The store check requires the resolved pipeline image digest.' >&2; exit 1;
}
tmp=$(mktemp -d)
holder=
trap '[[ -z "$holder" ]] || docker rm "$holder" >/dev/null 2>&1 || :; rm -rf "$tmp"' EXIT
holder=$(docker create "$image")
docker cp "$holder:/opt/docs/scripts/docs_store_mirror.py" "$tmp/"
docker cp "$holder:/opt/docs/scripts/docs_gcs.py" "$tmp/"
docker rm "$holder" >/dev/null
holder=
# Use the image's mirror implementation with the deployer's short-lived access token.
python3 - "$tmp" <<'PY'
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from docs_gcs import GCS
from docs_store_mirror import mirror

cached = ("", 0.0)
def token():
    global cached
    if time.monotonic() >= cached[1]:
        cached = (subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip(),
                  time.monotonic() + 3000)
    return cached[0]

mirror(GCS("iyi-iyi-lang-docs-objects", token=token), Path(sys.argv[1]) / "store")
PY
chmod -R a+rX "$tmp/store"
chmod a+x "$tmp"
# The reader validates the current pointer, index and every referenced object offline.
docker run --rm --network=none --user 10001:10001 --volume "$tmp/store:/docs-store:ro" \
  --env DOCS_DIR=/docs-store --entrypoint /opt/docs/bin/docs_read_current "$image" >"$tmp/result"
[[ $(wc -l <"$tmp/result") -eq 2 ]] || { echo 'Unexpected docs reader response.' >&2; exit 1; }
head -n 1 "$tmp/result" | jq -e '{generation, modules: (.modules | length), versions: ([.modules[].versions | length] | add // 0)} | select(.generation | type == "string" and length > 0)'
if [[ "${IYI_DOCS_REQUIRE_CATALOG:-false}" == true ]]; then
  python3 scripts/docs-catalog-coverage.py --index "$tmp/result"
fi
