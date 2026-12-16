#!/usr/bin/env bash
# Throughput of an import against rsync -a, with the card on /dev/loop42 and the target on this
# machine's disk.
#
#   tests/bench/run.sh              source as fast as the host allows
#   tests/bench/run.sh 100mb        source read at 100 MB/s, closer to a real card
#
# Needs the dev image (docker build --target dev -t ingest-dev .) and a free /dev/loop42.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
TMP=$(mktemp -d)
trap 'docker run --rm -v "$TMP:/work" ingest-dev find /work -mindepth 1 -delete; rmdir "$TMP"' EXIT
limit=()
[ -n "${1:-}" ] && limit=(--device-read-bps "/dev/loop42:$1")
docker run --rm --privileged "${limit[@]}" -v /dev:/dev -v "$TMP:/work" -v "$REPO:/src:ro" \
    -e PYTHONPATH=/src -e PYTHONDONTWRITEBYTECODE=1 ingest-dev python /src/tests/bench/bench.py
