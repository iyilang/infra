# syntax=docker/dockerfile:1.10
FROM ubuntu:24.04 AS toolchain
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git build-essential libsqlite3-dev && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://raw.githubusercontent.com/iyilang/iyi/v0.22.0/install.sh | IYI_VERSION=0.22.0 IYI_PREFIX=/opt/iyi sh
ENV PATH=/opt/iyi/bin:$PATH
ENV IYI_CACHE_DIR=/iyi-cache

FROM toolchain AS build
WORKDIR /src
COPY . .
RUN make check && make test && make build && ./bin/migrate up
RUN --mount=type=secret,id=github_token,env=GITHUB_TOKEN,required=true ./bin/update

FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libsqlite3-0 && rm -rf /var/lib/apt/lists/* && useradd --system --uid 10001 app
WORKDIR /app
COPY --from=build /src/bin/packs /usr/local/bin/packs
COPY --from=build /src/public/ ./public/
COPY --from=build /src/db/migrations/ ./db/migrations/
COPY --from=build --chown=10001:10001 /src/data/ ./data/
USER 10001
ENTRYPOINT ["/usr/local/bin/packs"]
