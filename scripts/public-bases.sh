#!/usr/bin/env bash
# Resolve the two approved public origins and validate custom-domain readiness.
set -euo pipefail

bases=${TF_VAR_public_base_urls-'{}'}
public_mode=$(jq -ers '
  if length != 1 or (.[0] | type != "object") then error("invalid base URLs") else .[0] |
    if ((has("iyi-guides") or has("iyi-try")) | not) or
       (."iyi-guides" == "https://iyi-guides.web.app" and ."iyi-try" == "https://iyi-try.web.app")
    then "default"
    elif ."iyi-guides" == "https://guides.iyi.dev" and ."iyi-try" == "https://try.iyi.dev"
    then "custom"
    else error("invalid Try and Guides base URLs") end
  end' <<<"$bases" 2>/dev/null) || {
  echo 'Try and Guides base URLs must both be omitted, both be their Hosting origins, or both be their permanent origins.' >&2
  exit 1
}

case "${1:-resolve}" in
  resolve)
    if [[ "$public_mode" == default ]]; then
      echo 'default https://iyi-guides.web.app https://iyi-try.web.app'
    else
      echo 'custom https://guides.iyi.dev https://try.iyi.dev'
    fi
    ;;
  active)
    [[ "$public_mode" == custom ]] || { echo 'Custom domains are not configured.' >&2; exit 1; }
    token=$(timeout 30s gcloud auth print-access-token) || { echo 'Cannot read Hosting credentials.' >&2; exit 1; }
    [[ -n "$token" && "$token" != *$'\n'* && "$token" != *'"'* ]] || { echo 'Invalid Hosting credentials.' >&2; exit 1; }
    for entry in 'iyi-guides guides.iyi.dev' 'iyi-try try.iyi.dev'; do
      read -r site domain <<<"$entry"
      if ! result=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
        curl --config - --fail --silent --show-error --connect-timeout 5 --max-time 30 \
          --header 'X-Goog-User-Project: iyi-lang' \
          "https://firebasehosting.googleapis.com/v1beta1/projects/iyi-lang/sites/$site/customDomains/$domain"); then
        echo "Cannot read custom domain $domain." >&2
        exit 1
      fi
      if ! jq -se --arg site "$site" --arg domain "$domain" '
        length == 1 and (.[0] |
          type == "object" and
          (.name | type == "string" and (split("/") | length == 6 and .[0] == "projects" and
            (.[1] == "iyi-lang" or .[1] == "477913052471") and .[2] == "sites" and
            .[3] == $site and .[4] == "customDomains" and .[5] == $domain)) and
          .deleteTime == null and .ownershipState == "OWNERSHIP_ACTIVE" and
          .hostState == "HOST_ACTIVE" and (.cert.state == "CERT_ACTIVE" or .cert.state == "CERT_EXPIRING_SOON"))
      ' <<<"$result" >/dev/null 2>&1; then
        echo "Custom domain $domain is not active with an issued certificate." >&2
        exit 1
      fi
      echo "Custom domain $domain is active."
    done
    ;;
  *) echo 'usage: public-bases.sh [resolve|active]' >&2; exit 2 ;;
esac
