# PRD – Removable Media Ingest Service

Dec 16, 2026 · @Christian

## Summary

A small self-hosted service that copies the contents of a removable medium (SD card, CFexpress reader, USB drive) into a configured folder on a NAS as soon as the medium is inserted, verifies every file against the source, and reports the result. A browser-based config UI lets an admin change paths, naming and notifications without editing files.

**Problem.** NAS operating systems built for ZFS or general server use usually offer no "insert card, import automatically" function. Importing therefore means a shell session: find the device, mount it, copy, compare, unmount. Each manual step is a chance to copy to the wrong place, skip verification or wipe a card too early. The service turns this into one physical action and a confirmed result.

**Outcome.** Insert the medium, wait for the "done and verified" signal, remove it. The medium is never written to.

## Goals and non-goals

**Goals**

1. Detect insertion of a removable medium and start an import without user interaction.
2. Never modify the source: mount read-only, no delete, no format.
3. Verify every copied file byte for byte (checksum) before reporting success.
4. Write into a configurable target folder with a configurable naming scheme.
5. Skip media or files that were already imported.
6. Report start, progress, success and failure through configurable channels.
7. Let an admin change all settings in a small web UI and see the import history.
8. Run as one container on a NAS host; survive reboots and updates of the host OS.

**Non-goals**

- Sorting, renaming or culling files after import. That stays with the photo or media management tool.
- Editing metadata or converting formats.
- Deleting or formatting media after import, even as an option in v1.
- Multi-host or cloud targets. The target is a local path; replication is handled elsewhere.
- User management beyond a single admin login.

## Core flow

One actor: the person who owns the NAS and inserts media. Their whole job is to insert a medium, wait for the "verified" message and remove it; everything in between runs unattended.

*Diagram: A medium is released only after every file is verified (import flow · 3 decisions, 4 outcomes)*

Every exit unmounts the medium and nothing is ever written to it; only the bottom path reports success. Media can be removed safely as soon as any outcome is reported.

## Functional requirements

| ID | Area | Requirement | Priority |
| --- | --- | --- | --- |
| F1 | Detection | Listen for block-device add/remove events (udev). Only devices matching a configured allow-list (device path pattern or bus type) trigger an import. | Must |
| F2 | Detection | On start-up, scan for media already inserted and treat them as new insertions. | Must |
| F3 | Mount | Mount the first data partition read-only with `noexec,nosuid,nodev`. Supported file systems: exFAT, FAT32, NTFS (read), ext4. Unknown file system → error, no import. | Must |
| F4 | Selection | Copy from configurable source subfolders (default: whole medium). Include/exclude glob patterns (default excludes: system folders, hidden files). | Must |
| F5 | Target | Resolve the target folder from a naming template with placeholders: `{date}`, `{time}`, `{label}` (volume label), `{serial}` (device serial), `{camera}` (from metadata, if present), `{seq}`. | Must |
| F6 | Copy | Copy files preserving relative paths and modification times, not ownership or permissions of the source, so files inherit the target's ACL. | Must |
| F7 | Copy | Write into a temporary `.incomplete` folder; rename to the final name only after verification succeeds. | Must |
| F8 | Verify | Compare every file by size and a checksum (xxHash64 or BLAKE3) between source and target. Any mismatch fails the import. | Must |
| F9 | Dedup | Keep a manifest per import (path, size, mtime, checksum). A medium whose file set matches a completed import is reported as "already imported" and skipped. Single files already present elsewhere under the target root (same checksum) can optionally be skipped. | Should |
| F10 | Free space | Check free space on the target before copying; abort with an error if the medium's data plus a configurable reserve does not fit. | Must |
| F11 | Unmount | Unmount after success or failure; the medium may then be removed. | Must |
| F12 | Removal | Detect removal during an import, mark it as aborted, clean up the `.incomplete` folder. | Must |
| F13 | Notify | Send events (started, progress at configurable steps, verified, failed, already imported) to one or more channels: generic webhook (JSON), ntfy, SMTP. Channels are plugins; none is required. | Should |
| F14 | Status light | Optional hook that runs a configurable command per state (copying, done, error), e.g. to drive a front-panel LED. | Could |
| F15 | History | Store every import with time, medium, file count, bytes, duration, result and target path. | Must |
| F16 | Ownership | Optionally set a configured owner/group on the final target folder after verification. | Should |
| F17 | Concurrency | Several media inserted at once are imported one after another (queue), or in parallel up to a configured limit. | Should |

## Config web UI

A single-page web app served by the same container on one port (default 8080), reachable only on the LAN. It has four views and needs no build step on the host.

| View | Shows | Can change |
| --- | --- | --- |
| Status | Current state (idle, copying, verifying, error), active medium, progress bar (files, bytes, ETA), last result | Cancel the running import |
| History | Table of past imports: time, medium label/serial, files, bytes, duration, result, target path; filter by result | Open details: per-file errors, manifest download |
| Settings | All fields of the config model (next section), grouped: Source, Target & naming, Verification, Notifications, Hooks | Edit, validate, save; "test" buttons for target path and each notification channel |
| Devices | Media currently seen by the host with path, size, file system, label, serial, allow-list match | Add a device to the allow-list with one click |

**Behaviour**

- Settings save atomically to the config file and apply without a container restart; an import that is running keeps the settings it started with.
- Validation before save: target path exists and is writable, naming template only uses known placeholders, reserve is a number, webhook URLs are well-formed.
- A live preview under the naming template shows the resulting folder name for the last seen medium.
- **Auth:** one admin user, password hash in the config file, session cookie. First start without a password shows a setup screen. Optional: disable the UI and edit the file only.
- No external assets at runtime (fonts, scripts bundled), so it works without internet access.

## Configuration model

One YAML file in the persistent data volume (`/data/config.yaml`), versioned with a `schema` field. The UI reads and writes exactly this file; hand edits are picked up on change.

```yaml
schema: 1
source:
  allow:                      # which devices may trigger an import
    - path: /dev/mmcblk*      # glob on the device path
    - bus: usb
  subfolders: []              # empty = whole medium
  include: ["**/*"]
  exclude: ["**/.*", "System Volume Information/**", "$RECYCLE.BIN/**"]
target:
  root: /target               # container path, bind-mounted from the host
  template: "{date}_{label}_{seq}"
  date_format: "%Y-%m-%d"
  reserve_gb: 50              # free space that must remain after the copy
  owner: null                 # e.g. "1000:1000"
verify:
  algorithm: xxh64            # xxh64 | blake3
  dedup_media: true
  dedup_files: false
queue:
  parallel: 1
notify:
  progress_step_pct: 25
  channels:
    - type: webhook
      url: ""
    - type: ntfy
      url: ""
      topic: ""
    - type: smtp
      host: ""
      to: ""
hooks:
  on_state: null              # command with {state} placeholder
ui:
  enabled: true
  port: 8080
  password_hash: null
```

**Defaults** are chosen so that a fresh container with only `target.root` set imports safely: whole medium, read-only, verified, one at a time, no notifications.

## Architecture and deployment

One container holds the watcher, queue, worker, notifiers and web UI; the host provides the device nodes, the target folder and a small data volume.

*Diagram: One container sits between the card slot and the target folder (components · 1 container, 4 host connections)*

The worker reads the config at job start; the web UI writes the config and reads History.

| Item | Requirement |
| --- | --- |
| Runtime | Docker / Compose, deployable as a custom app on a NAS OS that supports Compose |
| Language | Python 3 (pyudev, rsync or native copy, xxhash/blake3) or Go; single process with worker threads |
| Detection | udev netlink events need the host network namespace; fallback without it: poll `/sys/class/block` every 2 s |
| Devices | Access to removable block devices only, via device cgroup rules for their major numbers (e.g. MMC and SCSI disks), plus `/dev` and `/run/udev` read-only |
| Capabilities | `SYS_ADMIN` for mount/unmount; no `privileged` flag |
| Volumes | `/target` (bind mount of the target folder, read-write), `/data` (config, History, manifests) |
| Ports | 8080 for the web UI, LAN only |
| Updates | Config and History survive image updates; schema migrations on start |
| Host OS | No packages, udev rules or files installed on the host; everything lives in the container and its volumes |

## Safety, failures and edge cases

The guiding rule: the medium is the only copy until the service says "verified", so the service must never touch it and never claim success early.

| Situation | Behaviour |
| --- | --- |
| Medium removed while copying or verifying | Import marked aborted, `.incomplete` folder deleted, notification "aborted". |
| Checksum mismatch on any file | Import failed; `.incomplete` folder kept for inspection; notification lists the files. |
| Read error on the medium | Retry the file 3 times, then fail the import; never skip silently. |
| Target full or not writable | Checked before copy (F10); during copy → fail, keep partial data, notify. |
| Unknown or corrupt file system | No mount, error state, device shown in the Devices view. |
| Medium already imported | No copy; notification "already imported" with the earlier target path. |
| Power loss or container restart mid-import | On start, leftover `.incomplete` folders are listed in History as "interrupted"; the medium is imported again on its next insertion. |
| Device not on the allow-list (e.g. an internal disk) | Ignored; never mounted. |
| Two media with the same label | Target names stay unique through `{serial}` or `{seq}`. |

**Security**

- The container gets only the device nodes and capabilities it needs (see Architecture), no host network beyond the UI port.
- The UI binds to the LAN; no exposure through a reverse proxy without auth.
- Secrets (SMTP password, webhook tokens) are stored in the config file with file mode 600 and never shown in full in the UI.

## Non-functional requirements, metrics and milestones

**Non-functional**

- Throughput limited by the medium or target, not the service: ≥ 90 % of a plain `rsync` copy on the same hardware, verification included.
- Import starts within 5 s of insertion.
- Image size ≤ 150 MB; idle memory ≤ 100 MB; idle CPU near 0.
- Logs to stdout (structured JSON) plus the History store; log level configurable.
- Works on x86-64 and arm64.

**Success metrics**

- 0 imports reported as verified that later show missing or corrupt files.
- Manual steps per import: insert and remove, nothing else.
- Time from insertion to "verified" message within 10 % of copy-plus-checksum time.

**Milestones**

1. **M1 – Core:** detection, read-only mount, copy into `.incomplete`, checksum verify, rename, unmount, History; config file only.
2. **M2 – Config UI:** Status, History, Settings with validation and live preview, admin login.
3. **M3 – Notifications and hooks:** webhook, ntfy, SMTP; state hook; Devices view.
4. **M4 – Dedup:** media and file dedup from manifests; parallel queue.

**Open questions**

- Which checksum is the default: xxHash64 (faster) or BLAKE3 (stronger, still fast)?
- Should a verified import optionally trigger a ZFS snapshot of the target dataset?
- Is a read-only "view as guest" mode for the Status page needed?
- Should the template support per-device target roots (e.g. different folders per camera)?
