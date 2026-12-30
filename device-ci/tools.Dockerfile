# Build with a manifest-only context. No project code, home, cache mounts or credentials.
FROM docker.io/library/node:22-bookworm@sha256:9e8b1147e80ab337b0f2f41bfac690fea276ca07260da6131096cee403152d63 AS node22
FROM docker.io/library/node:24.22.2-bookworm@sha256:8fa96264f302f58bbb13aa7339c541547b56975766ce956c875da149452a3e40 AS node24
FROM docker.io/library/node:26-bookworm@sha256:46b1474ea201f33d5e7e48161021d9951de265d886ec0e638ebfb430ac3e84be AS node26
FROM docker.io/oven/bun:1.3.9@sha256:856da45d07aeb62eb38ea3e7f9e1794c0143a4ff63efb00e6c4491b627e2a521 AS bun139
FROM docker.io/oven/bun:latest@sha256:01967713f1169462f5d7a800801b3371a1061262bb44b9425a9049cee5d8eed8 AS bun_current

FROM node24 AS bun
COPY --from=bun139 /usr/local/bin/bun /usr/local/bin/bun

FROM node24 AS bun_latest
COPY --from=bun_current /usr/local/bin/bun /usr/local/bin/bun

FROM node24 AS pnpm10
RUN npm install -g --ignore-scripts --no-audit --no-fund pnpm@10.26.0

FROM node24 AS astro
RUN set -eu; file=/tmp/actionlint.tar.gz; \
    curl -fsSL --retry 2 --max-time 60 -o "$file" https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_arm64.tar.gz; \
    echo "325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6  $file" | sha256sum -c -; \
    tar -xzf "$file" -C /usr/local/bin actionlint; rm "$file"
ENV ACTIONLINT_BIN=/usr/local/bin/actionlint

FROM node26 AS pnpm11
RUN npm install -g --ignore-scripts --no-audit --no-fund pnpm@11.21.0

FROM docker.io/library/postgres:18-bookworm@sha256:d010eedf02d9fddccef1645e12d6ea4154b2b412606e130bc2149740613fcbc0 AS pg18
COPY --from=node26 /usr/local/ /usr/local/
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    git python3 make g++ ca-certificates curl && rm -rf /var/lib/apt/lists/* && useradd --uid 1000 -m node
ENV PG_BIN=/usr/lib/postgresql/18/bin
# Prisma otherwise downloads its native migration engine on every offline install.
ENV PRISMA_SCHEMA_ENGINE_BINARY=/opt/prisma-schema-engine
RUN set -eu; file=/tmp/schema-engine.gz; \
    curl -fsSL --retry 3 -o "$file" "https://binaries.prisma.sh/all_commits/3c6e192761c0362d496ed980de936e2f3cebcd3a/linux-arm64-openssl-3.0.x/schema-engine.gz"; \
    echo "4ef4feee5128eddd106706f7ea286cc1098094c5bb0874235dae27087f71cc3a  $file" | sha256sum -c -; \
    gzip -dc "$file" > "$PRISMA_SCHEMA_ENGINE_BINARY"; chmod 755 "$PRISMA_SCHEMA_ENGINE_BINARY"; rm "$file"
RUN apt-get update -qq && apt-get install -y --no-install-recommends jq && rm -rf /var/lib/apt/lists/*

FROM docker.io/library/ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS blood
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates clang curl git build-essential && rm -rf /var/lib/apt/lists/*
RUN set -eu; cd /tmp; file="blood-0.0.24-linux-arm64.tar.gz"; \
    curl -fsSL --retry 3 -o "$file" "https://github.com/anomalyco/blood/releases/download/v0.0.24/$file"; \
    echo "668b100fa33ad18a6ecd06977bf758c0c24eccdcdf2ea8f813d37d83c7f483d9  $file" | sha256sum -c -; \
    mkdir /opt/blood; tar xzf "$file" -C /opt/blood; rm "$file"; \
    ln -s /opt/blood/blood /usr/local/bin/blood; blood --version
