FROM ubuntu:24.04 AS build
RUN apt-get -o Acquire::Retries=5 update && apt-get install -y --no-install-recommends ca-certificates curl git build-essential && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://raw.githubusercontent.com/iyilang/iyi/v0.22.0/install.sh | IYI_VERSION=0.22.0 IYI_PREFIX=/opt/iyi sh
ENV PATH=/opt/iyi/bin:$PATH
ENV IYI_CACHE_DIR=/iyi-cache
WORKDIR /src
COPY . .
RUN make check && make test && make build

FROM ubuntu:24.04
RUN apt-get -o Acquire::Retries=5 update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /src/bin/update /usr/local/bin/update
COPY --from=build /src/bin/migrate /usr/local/bin/migrate
COPY --from=build /src/db/migrations/ /app/db/migrations/
USER 10001
ENTRYPOINT ["/usr/local/bin/update"]
