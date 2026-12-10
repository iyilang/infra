# syntax=docker/dockerfile:1.10
FROM ubuntu:24.04 AS toolchain
RUN apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 update && apt-get install -y --no-install-recommends ca-certificates curl git build-essential libsqlite3-dev && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://raw.githubusercontent.com/iyilang/iyi/v0.22.0/install.sh | IYI_VERSION=0.22.0 IYI_PREFIX=/opt/iyi sh
ENV PATH=/opt/iyi/bin:$PATH
ENV IYI_CACHE_DIR=/iyi-cache

FROM toolchain AS build
WORKDIR /src
COPY . .
COPY --from=infra scripts/catalog_guard.py /tmp/catalog_guard.py
RUN make check && make test && make build && ./bin/migrate up
# python3 is installed after the iyi compile steps: its tzdata dependency made iyi check fail on /UTC.
RUN apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
RUN --mount=type=secret,id=github_token,env=GITHUB_TOKEN <<'UPDATE'
set -eu
if [ -z "${GITHUB_TOKEN:-}" ]; then
  # No catalog token for this build (a pull request, or any event other than a push to main):
  # keep the migration-seeded catalog, checked for integrity and README bounds only.
  python3 /tmp/catalog_guard.py --seed data/packs.db
  exit 0
fi
attempt=1
failures=0
waited=0
while :; do
  # Each attempt starts from the migrated schema: a half-run never leaves a partial catalog behind.
  rm -f data/packs.db data/packs.db-wal data/packs.db-shm
  ./bin/migrate up
  status=0
  ./bin/update > /tmp/update.log 2>&1 || status=$?
  echo "bin/update attempt $attempt exit $status"
  python3 -c 'import os; data=open("/tmp/update.log", errors="replace").read(); data=data if len(data) <= 65536 else data[:57344] + "\n...[truncated]...\n" + data[-8192:]; print(data.replace(os.environ["GITHUB_TOKEN"], "[redacted]"))'
  if [ "$status" -eq 0 ]; then
    python3 /tmp/catalog_guard.py data/packs.db
    rm -f /tmp/update.log
    exit 0
  fi
  # update.iyi reports GitHub's requested wait in its 403/429 error message.
  # A wait exceeding either limit fails instead of retrying before GitHub allows it.
  delay=$(python3 -c 'import re; data=open("/tmp/update.log", errors="replace").read(); match=re.search(r"^update: GitHub refused .+ \((?:403|429)\):[^\n]*?\btry again in ([0-9]+)s\b", data, re.IGNORECASE | re.MULTILINE); n=(match.group(1).lstrip("0") or "0") if match else ""; print((int(n) + 5 if len(n) <= 3 else 901) if match else "")')
  if [ -z "$delay" ]; then
    failures=$((failures + 1))
    if [ "$failures" -ge 8 ]; then
      echo "bin/update failed on 8 non-rate-limit attempts" >&2
      exit "$status"
    fi
    delay=20
  fi
  if [ "$delay" -gt 900 ] || [ "$delay" -gt $((900 - waited)) ]; then
    echo "bin/update retry delay $delay seconds exceeds the per-wait or remaining total wait budget" >&2
    exit "$status"
  fi
  echo "bin/update attempt $attempt failed; retrying in $delay seconds"
  sleep "$delay"
  waited=$((waited + delay))
  attempt=$((attempt + 1))
done
UPDATE

# Docs fetch from the toolchain stage, never from build, so packages' source
# does not enter the docs filesystem. Each allowlisted version is fetched into
# a fresh scratch project with a fresh cache; only the module checkout and the
# cache entries it needs are kept.
FROM toolchain AS docs-fetch
ENV GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
COPY <<'ALLOWLIST' /docs/allowlist.txt
github.com/iyilang/db v0.1.0
github.com/iyilang/db v0.1.1
github.com/iyilang/db v0.2.0
github.com/iyilang/db v0.3.0
github.com/iyilang/db v0.4.0
github.com/iyilang/db v0.5.0
github.com/iyilang/db v0.6.0
github.com/iyilang/mysql v0.2.0
github.com/iyilang/mysql v0.3.0
github.com/iyilang/pg v0.2.0
github.com/iyilang/pg v0.2.1
github.com/iyilang/pg v0.3.0
github.com/iyilang/pg v0.3.1
github.com/iyilang/pg v0.4.0
github.com/iyilang/pg v0.5.0
github.com/iyilang/pg v0.6.0
github.com/iyilang/sqlite v0.2.0
github.com/iyilang/sqlite v0.3.0
github.com/iyilang/sqlite v0.3.1
github.com/iyilang/sqlite v0.4.0
github.com/iyilang/sqlite v0.5.0
github.com/iyilang/sqlite v0.6.0
github.com/jwaldrip/markd v0.1.0
github.com/sdogruyol/iyi-web v0.1.0
github.com/sdogruyol/iyi-web v0.1.1
github.com/sdogruyol/iyi-web v0.2.0
github.com/sdogruyol/iyi-web v0.3.0
github.com/sdogruyol/iyi-web v0.4.0
github.com/sdogruyol/iyi-web v0.5.0
github.com/sdogruyol/iyi-web v0.5.1
github.com/sdogruyol/iyi-web v0.6.0
github.com/sdogruyol/iyi-web v0.7.0
github.com/sdogruyol/iyi-web v0.8.0
ALLOWLIST
RUN <<'FETCH'
set -eu
mkdir -p /docs/src /docs/cache/mod
while read -r path version; do
  [ -n "$path" ] || continue
  work=$(mktemp -d)
  cache=$(mktemp -d)
  cd "$work"
  IYI_CACHE_DIR="$cache" iyi init docs-scratch
  IYI_CACHE_DIR="$cache" iyi get "$path@$version"
  mkdir -p "/docs/src/$path"
  cp -a "$cache/mod/$path@$version" "/docs/src/$path/$version"
  cp -an "$cache/mod/." /docs/cache/mod/
  cd /
  rm -rf "$work" "$cache"
  echo "fetched $path $version"
done < /docs/allowlist.txt
FETCH

# No secret is mounted here, and the network is off, so package macros run
# with no credentials and cannot reach the network. A version that does not
# build leaves <v>.error.txt with the reason and no <v>.json.
FROM docs-fetch AS docs
RUN --network=none <<'DOCS'
set -u
mkdir -p /docs/out
while read -r path version; do
  [ -n "$path" ] || continue
  dir="/docs/out/$path/@v"
  mkdir -p "$dir"
  IYI_CACHE_DIR=/docs/cache IYI_MOD_MIRROR=/nonexistent timeout 600 iyi doc --json "/docs/src/$path/$version" > "$dir/$version.json" 2> "$dir/$version.stderr"
  status=$?
  if [ "$status" -eq 0 ]; then
    rm -f "$dir/$version.stderr"
    echo "built $path $version"
  else
    rm -f "$dir/$version.json"
    {
      cat "$dir/$version.stderr"
      if [ "$status" -eq 124 ]; then
        echo "iyi doc --json timed out after 600 seconds"
      else
        echo "iyi doc --json exited with status $status"
      fi
    } > "$dir/$version.error.txt"
    rm -f "$dir/$version.stderr"
    echo "FAILED $path $version: exit $status"
  fi
done < /docs/allowlist.txt
cd /docs/out
awk '{ print $1 }' /docs/allowlist.txt | sort -u > packages.txt
while read -r path; do
  awk -v p="$path" '$1 == p { print $2 }' /docs/allowlist.txt | sort -V > "$path/@v/list"
done < packages.txt
echo "Versions that did not build:"
find . -name '*.error.txt' | sort
DOCS

FROM ubuntu:24.04
RUN for attempt in 1 2 3; do apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 update && apt-get install -y --no-install-recommends ca-certificates libsqlite3-0 && break; if [ "$attempt" -eq 3 ]; then echo "runtime apt failed on all 3 attempts" >&2; exit 1; fi; echo "runtime apt attempt $attempt failed; retrying in 10 seconds" >&2; sleep 10; done && rm -rf /var/lib/apt/lists/* && useradd --system --uid 10001 app
WORKDIR /app
COPY --from=build /src/bin/packs /usr/local/bin/packs
COPY --from=build /src/public/ ./public/
COPY --from=build /src/db/migrations/ ./db/migrations/
COPY --from=build --chown=10001:10001 /src/data/ ./data/
COPY --from=docs /docs/out/ ./docs/
ENV PACKS_DOCS_DIR=/app/docs
USER 10001
ENTRYPOINT ["/usr/local/bin/packs"]
