# syntax=docker/dockerfile:1

# The Python base is pinned by the digest of its multi-platform index, the same in every
# stage, so a release is built on the base it was tested with.

# Version of the Docker Compose plugin (stage `compose` builds it, the runtime checks it).
ARG COMPOSE_VERSION=5.8.1

# ---- builder: resolve and install dependencies into an isolated venv ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

# Pinned uv release so dependency resolution is reproducible across rebuilds.
COPY --from=ghcr.io/astral-sh/uv:0.9.24 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# Copy only the dependency manifests first so this layer stays cached when
# application code changes but dependencies do not.
COPY src/pyproject.toml src/uv.lock ./
# The platform kit has no package index yet: uv.lock binds the vendored wheel by path and
# SHA-256 (src/kit.lock).
COPY src/vendor ./vendor

RUN uv sync --frozen --no-dev

# ---- assets: download single-file frontend libraries ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS assets

# Versions are pinned; update deliberately (not via Dependabot, since these
# are vendored into the image rather than declared as package dependencies),
# together with scripts/design/package.json, so the browser checks see the same
# files. Each file is checked against its SHA-256 here: a file that changed under
# its version fails the build. Alpine is its CSP build only: it needs no `eval`, which
# the enforced content security policy refuses (T-UI-03).
ARG HTMX_VERSION=2.0.4
ARG HTMX_SHA256=e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447
ARG ALPINE_CSP_VERSION=3.17.5
ARG ALPINE_CSP_SHA256=48c170c92032e527cbae71b8ce75cf1f96ca06fa869a6120ef0fe438d8e92c36
ARG SORTABLE_VERSION=1.15.6
ARG SORTABLE_SHA256=6d0a831fc19b4bae851797ad3393157e861afb7862459c11226359b27e2c4337

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY docker/verify-sha256.sh /usr/local/bin/verify-sha256

RUN mkdir -p /static \
    && curl -fsSL \
        "https://unpkg.com/htmx.org@${HTMX_VERSION}/dist/htmx.min.js" \
        -o /static/htmx.min.js \
    && verify-sha256 /static/htmx.min.js "${HTMX_SHA256}" \
    && curl -fsSL \
        "https://unpkg.com/@alpinejs/csp@${ALPINE_CSP_VERSION}/dist/cdn.min.js" \
        -o /static/alpine-csp.min.js \
    && verify-sha256 /static/alpine-csp.min.js "${ALPINE_CSP_SHA256}" \
    && curl -fsSL \
        "https://unpkg.com/sortablejs@${SORTABLE_VERSION}/Sortable.min.js" \
        -o /static/sortable.min.js \
    && verify-sha256 /static/sortable.min.js "${SORTABLE_SHA256}"

# ---- css-builder: compile Tailwind + daisyUI (Node only in build, not runtime) ----
FROM node:20-slim AS css-builder

WORKDIR /build

# Pin versions so the CSS output is reproducible.
RUN npm install --save-dev tailwindcss@3.4.17 daisyui@4.12.23 2>/dev/null

# The design tokens: papaia-kit's Tailwind preset carries the daisyUI themes with the
# platform's values (docker/tailwind.config.js). Taken from the vendored kit wheel the
# builder installed, so the manager keeps no copy. The fonts are the kit's as well and are
# served from the wheel at run time (/_kit/<version>/fonts/).
COPY --from=builder /opt/venv/lib/python3.12/site-packages/papaia_kit/_data/dist/tailwind/preset.cjs ./papaia-kit/preset.cjs

# Tailwind config: scan all Jinja2 templates for class names.
COPY docker/tailwind.config.js ./tailwind.config.js
COPY docker/tailwind.brand.css ./tailwind.brand.css
COPY docker/tailwind.app.css ./tailwind.app.css
COPY src/app/templates/ ./templates/

# The brand layer and the application shell are separate files so the brand
# half can be diffed against qdrant-ingest's copy; Tailwind takes one input,
# so they are concatenated here. Order matters: the @tailwind directives lead.
RUN cat tailwind.brand.css tailwind.app.css > tailwind.input.css \
    && npx tailwindcss \
        -c tailwind.config.js \
        -i tailwind.input.css \
        -o /static/app.css \
        --minify

# ---- compose: build the Docker Compose plugin from its source ----
# The package docker-compose-plugin 5.8.1 of the Docker APT repository is built with Go 1.27.4
# and golang.org/x/net 0.60.0, which carry CVE-2026-78661, CVE-2026-97044, CVE-2026-97047,
# CVE-2026-97048, CVE-2026-97049, CVE-2026-97050 and CVE-2026-97053. This stage builds the same
# release with the fixed Go 1.27.5 and golang.org/x/net 0.64.0, otherwise as upstream does
# (its Makefile, target `build`). Go back to the package once Docker publishes one that is
# built with these versions or later.
# It runs on the platform of the builder and cross-compiles, so no emulation is needed.
FROM --platform=$BUILDPLATFORM golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS compose

ARG COMPOSE_VERSION
# The commit of the tag v5.8.1: a tag that moved stops the build.
ARG COMPOSE_COMMIT=60046ef6022f64924562cb01806aaee0353ea5a1
ARG COMPOSE_X_NET_VERSION=0.64.0

# GOTOOLCHAIN=local: the Go of this image, never another one that a go.mod asks for.
ENV CGO_ENABLED=0 GOTOOLCHAIN=local

RUN git -c advice.detachedHead=false clone --quiet --depth 1 --branch "v${COMPOSE_VERSION}" \
        https://github.com/docker/compose.git /src \
    && test "$(git -C /src rev-parse HEAD)" = "${COMPOSE_COMMIT}"

WORKDIR /src

# The module proxy's content is checked against the public checksum database.
RUN go get "golang.org/x/net@v${COMPOSE_X_NET_VERSION}"

ARG TARGETARCH
RUN GOOS=linux GOARCH="${TARGETARCH}" go build -trimpath -tags e2e \
        -ldflags "-w -X github.com/docker/compose/v5/internal.Version=v${COMPOSE_VERSION}" \
        -o /out/docker-compose ./cmd \
    && go version -m /out/docker-compose > /tmp/build-info \
    && head -n 1 /tmp/build-info | grep -F ": $(go env GOVERSION)" \
    && awk -v want="v${COMPOSE_X_NET_VERSION}" \
        '$1 == "dep" && $2 == "golang.org/x/net" { print; found = ($3 == want) } \
        END { exit !found }' /tmp/build-info \
    && mkdir /out/doc \
    && cp LICENSE NOTICE /out/doc/ \
    && printf '%s\n' \
        "Built from https://github.com/docker/compose v${COMPOSE_VERSION} (${COMPOSE_COMMIT})." \
        "Changed: go.mod and go.sum require golang.org/x/net v${COMPOSE_X_NET_VERSION}." \
        > /out/doc/CHANGES

# ---- runtime: minimal image with Docker CLI, git, and the venv ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

# Version of the vendored platform kit in this image (src/kit.lock).
LABEL de.fidonis.platform-kit="0.6.0"

# Debian security fixes the base image does not carry yet: each package is upgraded from the
# Debian archive (signatures checked by apt), and nothing else is upgraded. The version is a
# minimum: a base image or an archive with a newer one builds as well, an older one stops the
# build. docker/check-fixed-packages.sh asserts the same in the built image.
# Drop a pin once the base image ships the fixed version.
# libzstd1: CVE-2026-124851 (fixed in Debian 13 security update 1.5.7+dfsg-1+deb13u1).
ARG FIXED_LIBZSTD1=1.5.7+dfsg-1+deb13u1
# zlib1g: CVE-2026-85091 (fixed in Debian 13 security update 1:1.3.dfsg+really1.3.1-1+deb13u1).
ARG FIXED_ZLIB1G=1:1.3.dfsg+really1.3.1-1+deb13u1
# OpenSSL: libssl3t64, openssl and openssl-provider-legacy are fixed in Debian 13 security
# update 3.5.10-1~deb13u1 (DSA-6682-1).
# libssl3t64: CVE-2026-107494 and CVE-2026-124709.
ARG FIXED_LIBSSL3T64=3.5.10-1~deb13u1
# openssl: CVE-2026-107494 and CVE-2026-124709.
ARG FIXED_OPENSSL=3.5.10-1~deb13u1
# openssl-provider-legacy: CVE-2026-107494 and CVE-2026-124709.
ARG FIXED_OPENSSL_PROVIDER_LEGACY=3.5.10-1~deb13u1
# glibc: libc6 and libc-bin are fixed in Debian 13 security update 2.41-12+deb13u6
# (DSA-6693-1).
# libc6: CVE-2026-136270 (fixed in Debian 13 security update 2.41-12+deb13u6).
ARG FIXED_LIBC6=2.41-12+deb13u6
# libc-bin: CVE-2026-136270 (fixed in Debian 13 security update 2.41-12+deb13u6).
ARG FIXED_LIBC_BIN=2.41-12+deb13u6
# shadow: passwd and login.defs are fixed in Debian 13 security update 1:4.17.5-0+deb13u1
# (DSA-6714-1).
# passwd: CVE-2026-150246 (fixed in Debian 13 security update 1:4.17.5-0+deb13u1).
ARG FIXED_PASSWD=1:4.17.5-0+deb13u1
# login.defs: CVE-2026-150246 (fixed in Debian 13 security update 1:4.17.5-0+deb13u1).
ARG FIXED_LOGIN_DEFS=1:4.17.5-0+deb13u1

# The Docker CLI, in exactly this version of the Docker APT repository: another one does not get
# into a release unnoticed. It is built with Go 1.27.5 and golang.org/x/net 0.64.0.
ARG DOCKER_CE_CLI_VERSION=5:29.10.2-1~debian.13~trixie

# Install Docker CE CLI and runtime system deps. `openssl` is
# for the core's `doctor`, which reads certificate expiry with the CLI; it is
# listed rather than left to arrive with ca-certificates.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade \
        libzstd1 \
        zlib1g \
        libssl3t64 \
        openssl \
        openssl-provider-legacy \
        libc6 \
        libc-bin \
        passwd \
        login.defs \
    && for pin in \
        "libzstd1=${FIXED_LIBZSTD1}" \
        "zlib1g=${FIXED_ZLIB1G}" \
        "libssl3t64=${FIXED_LIBSSL3T64}" \
        "openssl=${FIXED_OPENSSL}" \
        "openssl-provider-legacy=${FIXED_OPENSSL_PROVIDER_LEGACY}" \
        "libc6=${FIXED_LIBC6}" \
        "libc-bin=${FIXED_LIBC_BIN}" \
        "passwd=${FIXED_PASSWD}" \
        "login.defs=${FIXED_LOGIN_DEFS}" \
    ; do \
        installed="$(dpkg-query -W -f='${Version}' "${pin%%=*}")" \
        && dpkg --compare-versions "${installed}" ge "${pin#*=}" \
        || { echo "${pin%%=*} ${installed} is older than the fixed ${pin#*=}" >&2; exit 1; }; \
    done \
    && apt-get install -y --no-install-recommends \
        bash \
        git \
        ca-certificates \
        curl \
        gnupg \
        libnss-wrapper \
        openssh-client \
        openssl \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg \
        -o /etc/apt/keyrings/docker.asc \
    && chmod a+r /etc/apt/keyrings/docker.asc \
    && echo \
        "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
        https://download.docker.com/linux/debian \
        $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
        | tee /etc/apt/sources.list.d/docker.list > /dev/null \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        "docker-ce-cli=${DOCKER_CE_CLI_VERSION}" \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# The Compose plugin at the path of the Docker package. The CLI has to find it there and it has
# to report the pinned version.
ARG COMPOSE_VERSION
COPY --from=compose /out/docker-compose /usr/libexec/docker/cli-plugins/docker-compose
COPY --from=compose /out/doc/ /usr/share/doc/docker-compose/
RUN test "$(docker compose version --short)" = "${COMPOSE_VERSION}"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

RUN groupadd --system app \
    && useradd --system --gid app --home-dir /app --shell /bin/bash app

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
# The manager's own version for the version line of the frame (app/version.py).
COPY src/pyproject.toml /app/pyproject.toml
COPY src/app/ /app/app/
COPY --from=assets /static/ /app/app/static/
COPY --from=css-builder /static/app.css /app/app/static/app.css

# GIT_ASKPASS helper: echoes $GIT_TOKEN; used for private catalog authentication.
# The token appears in no argv and no log — only in the subprocess environment.
COPY docker/git-askpass.sh /app/bin/git-askpass
RUN chmod 755 /app/bin/git-askpass

# The core runs this image as the host's user, an id `/etc/passwd` here does not know, and
# ssh and ssh-keygen stop without a name for it. Runners clone the image and the user.
COPY docker/entrypoint.sh /app/bin/entrypoint
RUN chmod 755 /app/bin/entrypoint
ENTRYPOINT ["/app/bin/entrypoint"]

USER app

EXPOSE 8000

# /health is auth-exempt; used by Docker Compose and load-balancers.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-c", \
         "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=3)"]

CMD ["uvicorn", "app.main:create_app", \
     "--factory", "--host", "0.0.0.0", "--port", "8000"]
