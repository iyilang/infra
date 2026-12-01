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
while [ "$attempt" -le 8 ]; do
  # Each attempt starts from the migrated schema: a half-run never leaves a partial catalog behind.
  rm -f data/packs.db data/packs.db-wal data/packs.db-shm
  ./bin/migrate up
  status=0
  ./bin/update > /tmp/update.log 2>&1 || status=$?
  echo "bin/update attempt $attempt of 8 exit $status"
  python3 -c 'import os,sys; data=open("/tmp/update.log", errors="replace").read(65536); print(data.replace(os.environ["GITHUB_TOKEN"], "[redacted]"))'
  if [ "$status" -eq 0 ]; then
    python3 /tmp/catalog_guard.py data/packs.db
    rm -f /tmp/update.log
    exit 0
  fi
  if [ "$attempt" -lt 8 ]; then
    echo "bin/update attempt $attempt failed; retrying in 20 seconds"
    sleep 20
  fi
  attempt=$((attempt + 1))
done
echo "bin/update failed on all 8 attempts" >&2
exit 1
UPDATE

FROM ubuntu:24.04
RUN for attempt in 1 2 3; do apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=30 update && apt-get install -y --no-install-recommends ca-certificates libsqlite3-0 && break; if [ "$attempt" -eq 3 ]; then echo "runtime apt failed on all 3 attempts" >&2; exit 1; fi; echo "runtime apt attempt $attempt failed; retrying in 10 seconds" >&2; sleep 10; done && rm -rf /var/lib/apt/lists/* && useradd --system --uid 10001 app
WORKDIR /app
COPY --from=build /src/bin/packs /usr/local/bin/packs
COPY --from=build /src/public/ ./public/
COPY --from=build /src/db/migrations/ ./db/migrations/
COPY --from=build --chown=10001:10001 /src/data/ ./data/
USER 10001
ENTRYPOINT ["/usr/local/bin/packs"]
