<img src="assets/icon.svg" width="64" height="64" alt="">

# clone-that-sdcard

A small service for a NAS. Insert an SD card, a CFexpress reader or a USB drive, and it copies the contents into a folder on the NAS, checks every file against the card, and tells you when the card can be removed. The card is only ever mounted read-only.

Requirements are in [docs/prd.md](docs/prd.md), the design decisions in [docs/design.md](docs/design.md).

## Quick start

You need Docker with Compose on the NAS host and a folder for the imports.

```sh
git clone <this repository> && cd clone-that-sdcard
cat > .env <<'ENV'
INGEST_TARGET=/mnt/pool/photos/incoming
INGEST_DATA_DIR=/mnt/pool/apps/ingest
TZ=Europe/Berlin
ENV
```

`TZ` sets the time zone for folder names and log times. Without it they are in UTC, and a card inserted at 00:30 local time is filed under the previous day.

**Decide which disks may be imported before the first start.** The default allow-list holds two rules: every USB disk and every card in a built-in slot (`/dev/mmcblk*`). Any such disk that is attached, including one that is already in when the service starts, is copied to the target, and that can happen before you have opened the page. If the host has USB or eMMC disks that must not be read, create `config.yaml` in the data folder first, with only the rules you want. For example, the serial number of your reader (`udevadm info --query=property --name=/dev/sdX | grep ID_SERIAL_SHORT`):

```sh
mkdir -p /mnt/pool/apps/ingest
cat > /mnt/pool/apps/ingest/config.yaml <<'YAML'
schema: 1
source:
  allow:
    - serial: 0123456789AB
YAML
```

Rules are ORed, so a serial number rule does not narrow a `bus: usb` rule that is also in the list. Start with only the rules you want. Disks that match no rule are never mounted.

```sh
docker compose up -d --build
```

Open `http://<nas>:8080` and set a password. In **Devices**, the button next to a reader adds a rule for it: its serial number, or its path for a built-in card slot, because the serial number there is the card's own.

Put `INGEST_BIND=192.168.1.10` in `.env` to make the port listen on one address only. `INGEST_PORT` changes the published port. If you change `ui.port` in the settings, change the container port in `compose.yaml` to match.

## What the container is allowed to do

`compose.yaml` explains every line. In short:

| Setting | Why |
| --- | --- |
| `cap_add: SYS_ADMIN` | mount and unmount the card, and set the device read-only |
| `cap_add: CHOWN` | set `target.owner` on the finished folder. Not needed if you leave it empty |
| `cap_add: DAC_OVERRIDE` | write into a target folder that belongs to another user |
| `apparmor=unconfined` | Docker's default profile blocks `mount` even with `SYS_ADMIN` |
| `device_cgroup_rules ... r` | the kernel refuses writes to the disks, whatever the code does. Majors 8 and 65 to 71 are SCSI, SATA and USB disks, 179 is MMC, 259 is NVMe and high partition numbers |
| `/dev` and `/run/udev` read-only | to see device nodes, labels and serial numbers |
| `read_only: true` with tmpfs for `/run` and `/tmp` | nothing outside `/data` and `/target` can be written. The tmpfs have a size and the container a memory limit, so that nothing can fill the memory of the NAS |
| not `privileged` | the container sees no other devices and gets no other capabilities |

No packages, udev rules or files are installed on the host.

An internal disk is protected three times: the allow-list, the read-only device rule for its major number, and a check that refuses any disk the host has open.

## Configuration

Everything is in `/data/config.yaml`, which the web interface reads and writes. Hand edits are picked up within a few seconds, and a broken file is reported in the Status view while the last good settings stay in use. The fields and defaults are listed in [docs/prd.md](docs/prd.md#configuration-model). The file has mode 600; secrets show only masked in the interface.

Environment variables: `INGEST_DATA` (default `/data`), `INGEST_STATIC` (the folder of the built web interface, default `/app/ingest/static`), `INGEST_UMASK` (default `002`, so new files get mode 664 and folders 775), `INGEST_RUN` (default `/run/ingest`, where the running service records its port for the health check) and `TZ`.

The log level applies at once. A new port or turning the web interface off applies after the container restarts; the Settings page says so.

## What results look like

| Result | Meaning | What you do |
| --- | --- | --- |
| verified | every selected file was copied and read back from the target with a matching checksum | remove the card |
| already_imported | file names, sizes and times match an earlier import, and all of that import's files are still in the target. Nothing was copied, and the content of the card was not compared | remove the card |
| failed | a file differs, a read failed, the target is full or nothing matched the filters. The partial copy stays in `.incomplete/<id>` | keep the card, read the error in History |
| aborted | the card was removed or the import was cancelled. The partial copy is deleted | insert the card again |
| interrupted | the service stopped during the import. The partial copy stays in `.incomplete/<id>` | insert the card again |

If the earlier import of the same card has lost files in the target, the card is imported again and the record carries a warning. Files that the source filters leave out are counted in the result and named in the messages, and a partition of the card that was not imported (only the first partition with a supported file system is, and any other partition with a file system, before or after it, is listed) is a warning. Check the warnings before you wipe a card.

The service refuses, with a message, a medium it cannot read completely: an ext4 card that was not unmounted cleanly (mount it once on a computer, then insert it again, because reading it without that would miss files that are only in the journal), and a FAT card with a folder that cannot be read.

The Status view shows "Safe to remove" only when every card that is in an allowed reader ended verified or already_imported, and it names the card. It says "Do not remove the card" whenever it cannot reach the service, and it lists a card in a reader that is not allowed as not imported. A disk that the host itself uses (mounted, or part of a pool) is listed as "in use by the host, not imported". It does not turn the page red, and it is imported once the host lets go of it. Notifications (webhook, ntfy, email) and the state hook use the same results. Logs are JSON lines on stdout.

## Development and tests

The host needs nothing but Docker. The Python tests run in the `dev` stage of the Dockerfile, the web interface is built and checked in node stages, and neither leaves anything installed on the host.

Run the test containers with `-e PYTHONDONTWRITEBYTECODE=1`, as below. The containers run as root and would otherwise leave root-owned files in the checkout.

### Python service

The code is in `ingest/`.

```sh
docker build --target dev -t ingest-dev .

# Unit tests. They need no build of the web interface: the web tests serve a stand-in folder.
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src ingest-dev python -m pytest -q -p no:cacheprovider tests

# Real mounts of exFAT, FAT, NTFS and ext4 on loop devices (/dev/loop40 and /dev/loop41)
docker run --rm --privileged -v /dev:/dev -e INGEST_LOOP_TESTS=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD":/src ingest-dev python -m pytest -q -p no:cacheprovider tests/test_devices_loop.py

# The built image with the restrictions of compose.yaml (loop42 and loop43), about eight minutes.
# It builds the web interface and drives it in Chromium (docker pull ghcr.io/browserless/chromium once).
tests/e2e/run.sh

# Import speed against rsync (loop42), optionally with the card read at a fixed speed
tests/bench/run.sh [100mb]

# Latency of /api/status while a large import runs (no devices needed). Read p99_ms and over_200ms.
tests/bench/status.sh [--files 20000] [--big 3] [--sync-storm] [--probe-locks]
```

### Web interface

The source is in `ui/`: Vite, React, TypeScript, Tailwind CSS v4 and shadcn/ui. `docker build .` and `docker compose up --build` build it in the Dockerfile's node stage (`node:24-alpine`, `npm ci`, `npm run build`) and copy only `dist/` into the image, so there is nothing to build by hand to run the service.

Type check, lint and tests, with Docker only. The build fails if one of them does:

```sh
docker build --target ui-check --no-cache-filter ui-check --progress=plain .
```

The mock service in `ui/mock/server.mjs` imitates the API, with states for a running import, a failed card, a lost connection and more, so the interface can be developed without a card or a NAS. The password of the mock is `password`. Through Docker, run it as your own user so that `ui/node_modules` and `ui/dist` do not belong to root:

```sh
# the built interface with the Content-Security-Policy of the real service, on http://localhost:8081
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -p 8081:8081 -v "$PWD/ui":/ui -w /ui node:24-alpine \
  sh -c 'npm ci && npm run build && node mock/server.mjs --dist --host 0.0.0.0'

# hot reload, on http://localhost:5173 (states at /__mock/)
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -p 5173:5173 -p 24678:24678 -v "$PWD/ui":/ui -w /ui node:24-alpine \
  sh -c 'npm ci && node mock/server.mjs --host 0.0.0.0'
```

With node 24 on the host instead, in `ui/`:

```sh
npm ci
npm run dev         # mock service and Vite on http://127.0.0.1:5173
npm run typecheck
npm run lint
npm test
npm run build       # writes ui/dist
npm run serve       # serves ui/dist with the Content-Security-Policy of the real service on :8081
```

To run the Python service against a build outside the image, set `INGEST_STATIC=ui/dist`. The service sends `default-src 'self'`: the build has no inline script or style, and the app tells Base UI not to add style elements.

Created in [T3 Code](https://t3.codes).
