#!/usr/bin/env bash
# Latency of /api/status while a large import runs. Needs only the dev image and no devices.
#
#   tests/bench/status.sh                     20000 small files and 3 x 100 MB
#   tests/bench/status.sh --files 50000 --hammer 8
#
# Pass the arguments of tests/bench/status_load.py. The numbers to read are p99_ms and over_200ms.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
TMP=$(mktemp -d)
trap 'docker run --rm -v "$TMP:/work" ingest-dev find /work -mindepth 1 -delete; rmdir "$TMP"' EXIT
docker build -q --target dev -t ingest-dev "$REPO" >/dev/null
docker run --rm -v "$TMP:/work" -v "$REPO:/src:ro" -e PYTHONPATH=/src -e PYTHONDONTWRITEBYTECODE=1 \
    ingest-dev python /src/tests/bench/status_load.py "$@"
