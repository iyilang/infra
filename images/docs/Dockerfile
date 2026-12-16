# syntax=docker/dockerfile:1
# The upstream proof warms these pinned dependencies before the offline bake.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS build
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ca-certificates curl gcc git libc6-dev make python3 time tzdata \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /opt/iyi \
    && curl -fsSL -o /tmp/iyi.tar.gz https://github.com/iyilang/iyi/releases/download/v0.22.0/iyi-0.22.0-linux-x86_64.tar.gz \
    && echo 'a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038  /tmp/iyi.tar.gz' | sha256sum -c - \
    && tar xzf /tmp/iyi.tar.gz -C /opt/iyi \
    && rm /tmp/iyi.tar.gz
ENV IYI=/opt/iyi/bin/iyi IYI_CACHE_DIR=/opt/iyi/cache PATH=/opt/iyi/bin:/usr/bin:/bin
WORKDIR /app
COPY Makefile iyi.mod iyi.sum docs.iyi ./
COPY src ./src
COPY scripts ./scripts
COPY public/docs-assets ./public/docs-assets
COPY public/chrome ./public/chrome
RUN make build-docs IYI="$IYI"

# The publisher writes its store files as 0600. Make the resulting immutable
# store readable to the runtime user without making it writable by that user.
ENV DOCS_DIR=/app/docs-store DOCS_CATALOG_SOURCE=std-only SOURCE_DATE_EPOCH=0
RUN --network=none scripts/docs_std_store.sh \
    && chmod -R a=rX /app/docs-store

FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
WORKDIR /app
COPY --from=build /app/bin/docs /app/bin/docs
COPY --from=build /app/docs-store /app/docs-store
COPY --from=build /app/public/docs-assets /app/public/docs-assets
COPY --from=build /app/public/chrome /app/public/chrome
ENV DOCS_DIR=/app/docs-store IYI_WEB_ENV=production
USER 10001:10001

# Exercise the actual runtime image as its unprivileged user with only loopback.
RUN --network=none bash -euc '\
  test -x /app/bin/docs; \
  test -r /app/docs-store/current; \
  test -r /app/public/docs-assets/docs.css; \
  test -r /app/public/chrome/chrome.css; \
  unreadable=$(find /app/docs-store \( -type d ! -executable -o -type f ! -readable \) -print); \
  test -z "$unreadable"; \
  writable=$(find /app/docs-store -writable -print); \
  test -z "$writable"; \
  PORT=8080 /app/bin/docs >/tmp/docs.log 2>&1 & pid=$!; \
  trap "kill \$pid 2>/dev/null || true; wait \$pid 2>/dev/null || true; cat /tmp/docs.log; rm -f /tmp/docs.log" EXIT; \
  for attempt in {1..50}; do \
    if (echo >/dev/tcp/127.0.0.1/8080) 2>/dev/null; then break; fi; \
    kill -0 "$pid"; sleep 0.1; \
  done; \
  request() { \
    exec 3<>/dev/tcp/127.0.0.1/8080; \
    printf "GET %s HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n" "$1" >&3; \
    response=$(cat <&3); \
    exec 3<&- 3>&-; \
    [[ "$response" == HTTP/*" 200 "* && "$response" == *"$2"* ]]; \
  }; \
  request /health ok; \
  request /std std/json; \
  request /chrome/fonts.css font-face'
EXPOSE 8080
ENTRYPOINT ["/app/bin/docs"]
