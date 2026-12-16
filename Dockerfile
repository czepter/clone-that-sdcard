# Stages: ui-deps and ui (node: build the web interface from ui/), ui-check (type check, lint and
# tests of the interface), base (Python and the runtime dependencies), dev (adds the Python test
# tools), runtime (the default target, with the application). `docker build .` builds runtime.
#
# The Python wheels used here exist for musl on amd64 and arm64, so no compiler is needed. The
# interface is plain JavaScript once built, so the node stages always run on the build machine
# ($BUILDPLATFORM) and an arm64 image does not run node under emulation.

# The node major is pinned; the packages are pinned by ui/package-lock.json.
FROM --platform=$BUILDPLATFORM node:24-alpine AS ui-deps
WORKDIR /ui
COPY ui/package.json ui/package-lock.json ui/.npmrc ./
RUN npm ci

FROM ui-deps AS ui
COPY ui/ ./
RUN npm run build

# Checks of the interface. The build fails if one of them does.
#   docker build --target ui-check --no-cache-filter ui-check --progress=plain .
FROM ui AS ui-check
RUN npm run typecheck && npm run lint && npm test

FROM python:3.14-alpine AS base
# mount, umount and blkid: the busybox versions cannot do what the Mounter needs.
RUN apk add --no-cache mount umount blkid
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /app

# Test image: file system tools to build disk images and rsync for the throughput comparison. The
# unit tests serve a stand-in for the interface, so they need no build of ui/.
#   docker build --target dev -t ingest-dev .
#   docker run --rm -v "$PWD":/src ingest-dev python -m pytest -q -p no:cacheprovider tests
FROM base AS dev
RUN apk add --no-cache util-linux exfatprogs dosfstools e2fsprogs ntfs-3g-progs rsync \
    && pip install --no-cache-dir pytest
WORKDIR /src

FROM base AS runtime
ENV INGEST_DATA=/data \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY ingest /app/ingest
# Only the built files, where the service serves them (INGEST_STATIC, default /app/ingest/static).
COPY --from=ui /ui/dist /app/ingest/static
# The root file system is read-only at run time, so byte code is compiled here.
RUN python -m compileall -q /app/ingest && pip uninstall -y -q pip
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "ingest", "healthcheck"]
STOPSIGNAL SIGTERM
CMD ["python", "-m", "ingest"]
