#!/usr/bin/env bash
# Exit 0 when the selected domain must be proved, 3 when it is not exposed,
# and 1 when its exposure cannot be determined safely.
set -euo pipefail

if ! dns=$(python3 - <<'PY'
import socket
import sys

try:
    addresses = socket.getaddrinfo("docs.iyi.dev", 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
except socket.gaierror as exc:
    absent = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}
    if exc.errno in absent:
        print("absent")
    else:
        print("Cannot resolve docs.iyi.dev: " + str(exc), file=sys.stderr)
        sys.exit(1)
except OSError as exc:
    print("Cannot resolve docs.iyi.dev: " + str(exc), file=sys.stderr)
    sys.exit(1)
else:
    print("present" if any(item[0] in (socket.AF_INET, socket.AF_INET6) for item in addresses) else "absent")
PY
); then
  echo 'Cannot determine whether docs.iyi.dev resolves.' >&2
  exit 1
fi
if [[ "$dns" == absent ]]; then
  echo 'docs.iyi.dev not exposed yet: skipped'
  exit 3
fi
[[ "$dns" == present ]] || { echo 'Invalid Docs DNS result.' >&2; exit 1; }

token=$(gcloud auth print-access-token) || { echo 'Cannot read Hosting credentials.' >&2; exit 1; }
[[ -n "$token" && "$token" != *$'\n'* && "$token" != *'"'* ]] || { echo 'Invalid Hosting credentials.' >&2; exit 1; }
if ! response=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
  curl -q --config - --fail --silent --show-error --connect-timeout 5 --max-time 30 \
    --header 'X-Goog-User-Project: iyi-lang' \
    'https://firebasehosting.googleapis.com/v1beta1/projects/iyi-lang/sites/iyi-docs/customDomains/docs.iyi.dev'); then
  echo 'Cannot read the Docs custom domain.' >&2
  exit 1
fi
unset token
state=$(jq -ers '
  if length != 1 or (.[0] | type != "object") then error("invalid response") else .[0] |
    if (.name | type == "string" and (split("/") | length == 6 and .[0] == "projects" and
        (.[1] == "iyi-lang" or .[1] == "477913052471") and .[2] == "sites" and
        .[3] == "iyi-docs" and .[4] == "customDomains" and .[5] == "docs.iyi.dev")) and
        .deleteTime == null and (.hostState | type == "string")
    then .hostState else error("invalid domain") end
  end
' <<<"$response") || { echo 'Invalid Docs custom domain response.' >&2; exit 1; }
case "$state" in
  HOST_ACTIVE) exit 0 ;;
  HOST_UNHOSTED|HOST_MISMATCH) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3 ;;
  HOST_CONFLICT|HOST_UNREACHABLE) echo "Cannot verify Docs custom domain exposure: $state." >&2; exit 1 ;;
  *) echo 'Unknown Docs custom domain state.' >&2; exit 1 ;;
esac
