# Design

How the service in [prd.md](prd.md) is built. The PRD says what; this file says how, and where the two differ.

Guiding rule: the medium is the only copy until the service says "verified". Never write to it, never claim success early. When in doubt, fail the import.

## Stack

Python 3.14 on Alpine, one process with threads. Runtime dependencies: Flask, waitress, PyYAML, xxhash, blake3, exifread. SQLite from the standard library. The UI is a React single-page app in `ui/` (Vite, TypeScript, Tailwind CSS v4, shadcn/ui on Base UI), built to static files in a node stage of the Dockerfile; see [Web interface](#web-interface). It has no external assets and nothing to install on the host but Docker. Tools in the image: `mount`, `umount` and `blkid` from util-linux.

## Decisions that refine the PRD

| Topic | Decision | Reason |
| --- | --- | --- |
| Detection | Kernel uevents on a raw netlink socket (protocol 15, group 1) wake the scanner. A 2 s poll of `/sys/class/block` always runs as well. No host network, no pyudev. | Kernel uevents reach bridge-network containers (tested); only udev's own re-broadcast needs the host namespace. |
| Card readers | A USB reader keeps its block device when the card is pulled; only `size` and `diskseq` change, and sysfs may not notice until the device is opened. For allow-listed disks with `removable=1`, the scanner opens the disk `O_RDONLY` each poll to make the kernel re-check the medium. | Without this, cards put into an already connected reader are never seen. |
| Medium identity | `(disk name, diskseq, size)`. A change of any of them is a new insertion. | Catches a fast card swap between two polls. |
| Write protection | Device cgroup rules grant `r` only, the partition is set read-only with `BLKROSET` (best effort, restored after unmount), and the mount is `ro,noexec,nosuid,nodev`. ext4 also gets `noload`. A partition whose flag this process set is recorded in `/data/read-only-flags.json` and cleared at start-up if the process was killed (same disk, same `diskseq`, not in use by the host). | A plain read-only ext4 mount still replays the journal, which writes to the medium. BLKROSET belongs to the host's device and outlives the container. |
| Unreplayed ext journal | Before mounting, the ext superblock is read. With `needs_recovery` set the medium is refused with the advice to mount it once on a computer. | With `noload` the files that exist only in the journal are missing or stale, and the import would still say "verified". |
| Unreadable FAT folders | Before mounting a FAT file system, every folder is read from the device (boot sector, FAT, folder clusters, up to each folder's end marker). A read error is a failure (`Cannot read the medium: ...`). FAT32 is taken from the boot sector as the kernel does, not from the cluster count, so small FAT32 cards are checked too. A read error gets the normal removal grace, so a pulled card ends `aborted`. | The kernel skips an unreadable folder block without an error, so files would silently be missing from the scan. |
| Other partitions | Only the first partition with a supported file system is imported. Every other partition that holds a file system, supported or not, and before or after the imported one, is a warning (`Partition 2 (exfat, 41.0 GB) was not imported.`). EFI and reserved partitions are not mentioned. | A message about the medium must not claim more than was read. |
| In-use disks | Before an import record is made, and again before mounting, open the whole disk `O_RDONLY\|O_EXCL`. `EBUSY` means the host uses it (mounted, pool or RAID member): never mount. Such a disk gets no import, no failure and no notification. It is logged once, shown as a note ("in use by the host, not imported"), and checked again on later scans, so it is imported once the host lets go of it. | A broad allow-list must not reach an internal disk. |
| AppArmor | Compose sets `apparmor=unconfined`. | Docker's default profile blocks mount even with `SYS_ADMIN` (tested). |
| Verification | Source bytes are hashed while being copied. The verifier calls `syncfs` once per batch. On ext2/3/4, xfs, btrfs and zfs (by `statfs` `f_type`) a successful `syncfs` is the flush. On any other file system, or when `syncfs` is not available, it also fsyncs each target file. It then drops each file from the page cache with `posix_fadvise(DONTNEED)`, re-reads it and compares size and hash. It runs in its own thread next to the copier. | Reading back from cache proves nothing. Running side by side keeps the throughput target reachable. `syncfs` can return 0 on FUSE and network file systems without reaching the data, so only the known file systems rely on it. A failing `syncfs` still fails the files of the batch. One flush per file made imports of thousands of small files several times slower. |
| `.incomplete` location | `<root>/.incomplete/<import id>/` | One place to scan after a crash; same file system as the target. |
| Allow-list | Entries may also hold `serial`. Keys within one entry are ANDed, entries are ORed. The one-click button adds the serial if there is one, else the path; for a built-in card slot (`mmc`) it always adds the path. | `/dev/sdb` may be another disk after a reboot. For a card slot udev's serial is the card's, so a serial rule would allow only that card. |
| Empty selection | No matching files is a failure, never "verified". | A wrong include pattern must not look like success. |
| Source symlinks, special files | Not copied, recorded as warnings. | A crafted medium must not make the service read container files. |
| Notification order | Unmount first, then report the outcome. | The user removes the medium on the message. |
| Messages of a success | A verified message carries the warnings (and says "with warnings" in the title) and the number of files the source filters left out. An already-imported message says the medium was recognised by names, sizes and times and that content was not compared. | The user decides to wipe the card on this text. |
| Already imported | `dedup_media` counts only if every file of the earlier import is still in the target with its recorded size (files in the earlier folder, `existing_path` for deduplicated ones). Otherwise the card is imported again, with a warning. | Metadata of a record is not the data. A deleted NAS folder must not turn into "safe to remove". |
| Status latency | `GET /api/status` takes no lock that is held across disk or network work. The history is read on separate connections; `JobManager.on_insert` writes the new record outside its lock; `ConfigStore.current` is read without the lock (a `Config` is immutable); the folder test of a settings save runs before the config lock is taken. There are 16 waitress threads, so the manifest download, a test message and the folder test cannot use them up. | A commit, a config fsync or a test on a slow NAS pool used to hold a lock that every status poll needed, and four threads waiting on it made waitress log `Task queue depth` while the page showed nothing. |
| Verdict of the Status page | `/api/status` lists the media that are in (`media`), each with its newest import or the reason none could be created. The page is green only if every importable card in an allowed reader ended well, and it names the cards. A disk the host uses is `in_use`, left out of that rule and listed as a neutral note. If the history cannot store the end of an import, the service keeps the finished record in memory, `/api/status` reports it, and the write is retried on later status calls. | Showing only the newest import let a verified card B hide a failed card A, and let a green verdict stand for the next card. |

## Web interface

Source in `ui/`: Vite, React 19, TypeScript, Tailwind CSS v4 and shadcn/ui (components in `ui/src/components/ui`, built on Base UI). Hash routes (`#/status`, `#/history`, `#/settings`, `#/devices`) mean the service needs no fallback route. Settings is loaded on first visit as its own file, so the Status page carries less code.

- **Build and image.** The Dockerfile has a node stage (`node:24-alpine`, `--platform=$BUILDPLATFORM`, so an arm64 image does not run node under emulation) that runs `npm ci` and `npm run build`. The runtime image gets only `dist/`, copied to `/app/ingest/static`. There is no node in the runtime image. The `ui-check` stage runs type check, lint and tests of the UI.
- **Content-Security-Policy.** The service sends `default-src 'self'`. The build has no inline script or style (`assetsInlineLimit: 0`), and the app wraps itself in Base UI's `CSPProvider disableStyleElements`, so dialogs and selects add no `<style>`. The end-to-end run fails on any `securitypolicyviolation`.
- **Verdict.** `ui/src/lib/verdict.ts` is the only place that can say "safe to remove", from the rules in the Status row above, and it does not import React. It adds two rules that the old page did not have: an answer older than six seconds counts as a lost connection, even if no request has failed yet; and a device list older than ten seconds (`scan_age_s` in `/api/status`, the age of the last finished scan of the readers) counts as "cannot check the readers", because a scan that hangs leaves the list as it was while the HTTP answer stays fresh. `status-store.ts` polls `/api/status` every 5 s, every second while a job runs, every 2 s after a failure, and at once when the tab becomes visible. The age of an answer starts when its request is sent, an answer that arrives more than six seconds after it was sent is dropped (the laptop slept in between), and a request that is still out when the tab becomes visible is aborted and sent again. Ages of imports ("3 h ago") are measured on the service's clock (`now` in `/api/status`), never on the phone's.
- **Live regions.** Results that appear after an action (the test buttons, the password change, "Settings saved", the headline when it changes) are announced through `role="status"` regions that are in the page before they have text. An empty one is `sr-only`, so it takes no room and leaves no gap in the layout. The hidden region of the page holds a sentence for eight seconds and is cleared when the next verdict replaces it and when the session ends. Verdict changes are announced by the app shell, so every view hears "Do not remove the card" and "Connection lost". The tab title never says "safe", and the page-level error boundary sets it to "Do not remove the card"; a settings chunk that fails to load is caught by its own boundary and leaves the rest of the page working.
- **Settings form.** The password form is a sibling of the settings form, never inside it (nested forms are not valid HTML, and Chromium delivers the inner submit to the outer form). The save button of the sticky bar belongs to the settings form through its `form` attribute. The groups are in a `fieldset` that is disabled while a save runs. Focus moves to the first invalid field once per refused save. A save carries the `revision` that GET returned; on 409 the form keeps the edits and offers to load the stored settings. If the session ends under an unsaved form, the draft is kept in memory and restored after the next sign in. A failed sign out keeps the page signed in.
- **Tests.** `npm test` in `ui/` (vitest, jsdom) covers the verdict, formatting, routing, the decoders and the Status view. `tests/e2e/ui.cjs` drives the built page in Chromium against the real container: the headline while an import runs, when it is verified and when the connection is cut, settings saved with masked secrets, no CSP violation. `tests/e2e/audit.py` checks the API responses against the interfaces in `ui/src/lib/types.ts`, so a field that the UI starts to read is checked without a second list.
- **Mock.** `ui/mock/server.mjs` imitates the API with switchable states for developing the UI without a card.

## Result values

`verified`, `failed`, `aborted`, `already_imported`, `interrupted`. While running: `queued`, `preparing`, `copying`, `verifying`, `finalizing`.

## Modules

All in package `ingest/`. Keep to these names and signatures; modules are written in parallel. Shared types live in `ingest/models.py`.

### config.py

Frozen dataclasses mirroring the YAML: `Config(schema, source, target, verify, queue, notify, hooks, ui, log_level)`, with `SourceConfig(allow, subfolders, include, exclude)`, `AllowRule(path, bus, serial)`, `TargetConfig(root, template, date_format, reserve_gb, owner)`, `VerifyConfig(algorithm, dedup_media, dedup_files)`, `QueueConfig(parallel)`, `NotifyConfig(progress_step_pct, channels: tuple[dict, ...])`, `HooksConfig(on_state)`, `UiConfig(enabled, port, password_hash)`. Sequences are tuples.

Channel dicts: webhook `{type,url,token}`, ntfy `{type,url,topic,token}`, smtp `{type,host,port,security,username,password,from,to}` with security `starttls|tls|none`. A channel whose `url`/`host` is empty is inactive, not an error.

- `DEFAULTS: dict`; the PRD defaults plus `log_level: info`.
- `parse(raw: dict) -> Config` raises `ConfigError(errors: dict[str, str])`, keys being dotted paths such as `target.template` or `notify.channels.0.url`. Fills missing keys with defaults; unknown keys are errors. No file system access.
- `check_target(cfg) -> dict[str, str]`: root exists, is a directory and is writable (create and remove a temp file).
- `to_dict(cfg) -> dict`, `mask(raw: dict) -> dict`, `unmask(new: dict, old: dict) -> dict`. Masked values: smtp password, tokens, the webhook URL beyond its host (`https://host/********`). `password_hash` is omitted from `mask` output and always carried over by `unmask`. Each masked channel carries `ref`, its position in the stored list plus a keyed tag of that channel's content; `unmask` removes it and takes the secret from that old channel when the tag still matches, the type and host are the same and its mask equals the submitted value. Without `ref`, or when the stored list changed since the page read it, all old channels are searched, and if they would give different secrets `unmask` raises `ConfigError` ("enter the value again"). A secret is never restored into a channel whose type or host differs from the one it came from. A channel with an empty `url`/`host` is inactive and sends nothing, so a masked secret of a channel with a matching `ref` is restored there; clearing the URL turns a channel off without losing its token. `target.owner` ids may not exceed 4294967294.
- `class ConfigStore(path)`: `.load() -> Config` (creates the file with defaults if missing, mode 600, runs schema migrations), `.current: Config` property, `.raw() -> dict`, `.save(raw: dict) -> Config` (validate, then temp file + fsync + rename, mode 600), `.update(fn)` (read-modify-write under the lock, for password and allow-list changes), `.poll() -> bool` (reload if the file changed on disk; on invalid content keep the last good config and set `.error: str | None`). Thread-safe.

### naming.py

- `PLACEHOLDERS = {"date","time","label","serial","camera","seq"}`
- `validate_template(t) -> str | None`: error text for unknown placeholders, unbalanced braces, absolute paths, `..`, an empty result, or a first component beginning with a dot. `/` is allowed and makes subfolders.
- `sanitize(value) -> str`: safe as a single path component: no `/`, NUL or control characters, no leading dot, trimmed, at most 80 characters, empty becomes `unknown`.
- `render(template, date_format, *, when, label, serial, camera, seq) -> str`. `{time}` is `%H%M%S`, `{seq}` is at least 3 digits. Each component is at most 255 bytes.
- `pick_name(template, date_format, *, exists: Callable[[str], bool], **values) -> str`: lowest free seq from 1; without `{seq}` in the template, append `_2`, `_3` and so on when taken.

### selection.py

- `scan(mount: Path, subfolders, include, exclude) -> ScanResult(files: list[SourceFile], total_bytes, excluded: int, warnings: list[str])`. Globs are relative to the medium root, case-insensitive, with `**` support; an excluded directory is pruned. Subfolders may not leave the mount. A missing subfolder is a warning. A directory that cannot be read raises `OSError`; never skip it silently. Order is deterministic.
- `fingerprint(files) -> str`: SHA-256 over sorted (path, size, mtime_ns).
- `detect_camera(mount, files) -> str | None`: EXIF model from the first few image files, never raises, reads little.

### store.py

SQLite at `/data/history.db`, WAL, safe from several threads. `PRAGMA user_version` drives migrations. Writes share one connection under a lock. Reads use their own connections (a small pool, `query_only`), so a read never waits for a commit: a commit waits for the disk, and during a heavy copy that takes seconds.

- `create(record: ImportRecord) -> None`, `update(id, **fields)`, `get(id) -> ImportRecord | None`, `list(result=None, limit=50, offset=0) -> tuple[list[ImportRecord], int]`, `running() -> list[ImportRecord]`.
- `add_files(import_id, list[ManifestEntry])`, `files(import_id) -> Iterator[ManifestEntry]`, `file_errors(import_id)`.
- `find_verified_by_fingerprint(fp) -> ImportRecord | None` (newest verified).
- `find_file(algorithm, checksum, size) -> list[str]`: target-relative paths in verified imports.
- `target_name_used(rel: str) -> bool`.
- `last_medium() -> ImportRecord | None`.

Names that are not valid UTF-8 are stored so that they round-trip (`os.fsencode` blob or equivalent) and are shown with replacement characters. The same applies to JSON output.

### devices.py

Paths come from a `HostPaths(sys_block="/sys/class/block", dev="/dev", udev="/run/udev/data")` dataclass so tests can use fake trees.

- `scan_disks(paths) -> list[Disk]`: whole disks with size, bus (`usb|mmc|nvme|ata|scsi|virtio|loop|other`, USB wins over SCSI), removable, diskseq, serial, label and file system per partition from the udev database. Skips zero-size, ram, zram, dm, md, sr, zd and mmc boot/rpmb devices. Loop devices are listed only if they have a size.
- `matches(disk, rules) -> bool`. Path globs match the disk path. A glob that matches only a partition also selects its disk.
- `present(paths, disk) -> bool`: same name, diskseq and size still there.
- `probe_medium(paths, name)`: the reader re-check from the table above.
- `class Mounter(paths, base="/run/ingest/mnt", state_file=None)`: context manager `mounted(disk) -> Mounted(path, partition, fs_type, label, uuid, skipped)`. Picks the first partition with a supported file system (exfat, vfat, ntfs, ext4; also ext2/3 via the ext4 driver), skipping EFI system and Microsoft reserved partitions, and supports media without a partition table. `skipped` holds one sentence for each other partition that has a file system. `blkid -p` decides the type, not udev. Before the mount, ext media with an unreplayed journal and FAT media with an unreadable folder are refused (see the table). NTFS uses `ntfs3`, then `ntfs`. A mount that outlives its 60 s timeout is unmounted before the next driver is tried and before the error is raised, and the read-only flag is reset only after a confirmed unmount. Raises `MountError` with a message a person understands. Unmount on exit, falling back to a lazy unmount. Subprocesses take argument lists, have timeouts and never use a shell. `restore_read_only()` runs once at start-up (see Write protection).
- `class Watcher(paths, get_config, on_insert, on_remove, interval=2.0)`: thread. Each tick: config poll callback, probe readers, scan, diff by medium identity. A new allow-listed medium must be present for about 1 s before `on_insert(disk)` fires once. It fires again only after the identity changed or the device left the allow-list and came back. On start, media already present count as new. A tick that raises is logged and never ends the thread. An `on_insert` that raises is called again on a later tick (after the settle time); the failure is logged once. `.snapshot() -> list[Disk]` for the Devices view.

### importer.py

`class Importer(store, mounter, paths, emit)`, with `run(record, disk, cfg, cancel: CancelToken) -> ImportRecord`. `emit(Event)` never blocks and never raises into the importer.

Steps:

1. Mount, scan, detect the camera, compute the fingerprint. No files: failed.
2. With `dedup_media`, look up the fingerprint. If the earlier import's files are all still in the target with the recorded size, the result is `already_imported` with the earlier target path (no error text). Otherwise a warning says what is missing and the import goes on.
3. Free space: `available - reservations of other running jobs >= total + reserve`, otherwise failed before writing anything.
4. Copy into `.incomplete/<id>/`. Per file: open with `O_NOFOLLOW`, read in 1 MiB or larger chunks, hash, write, check the byte count against the scanned size, set mtime (ns). New files use mode 0666 and directories 0777 under the process umask; never chmod and never copy owner or mode. Read errors: drop the source cache and retry the file, 3 retries, then fail. Write errors fail at once.
5. The verifier thread takes copied files from a bounded queue. Mismatches are collected per file and the rest is still checked.
6. With `dedup_files`: if a file of the same size exists in history, hash the source first; on a match, re-hash the existing target file. Only a fresh match may be skipped, recorded as `deduplicated` with the existing path. All files deduplicated still counts as verified; no folder is created and the target path says so.
7. Finalise: compare the number of manifest entries with the scan, persist the manifest, optionally chown without following symlinks (a failure is a warning), fsync directories, pick the final name under a process-wide lock, persist `state=finalizing` with `target_path`, rename without overwriting, fsync the parent, unmount, then set `verified`.

Any exception ends in a recorded result; a job never vanishes. Removal or cancel: aborted, `.incomplete/<id>` deleted. A read error while the device is gone is `aborted`, not `failed`; wait briefly for the removal to show. A failure keeps `.incomplete/<id>` and records its path. A `target.owner` outside 0 to 4294967294 is a validation error, and a failed chown is a warning. Cancel is checked per chunk and in the verifier. A removal that comes after the rename does not turn a verified import into an aborted one.

`recover(store, root)` at start-up: unfinished records whose state was `finalizing`, whose own work folder (`incomplete_path`, else `<root>/.incomplete/<id>`) is gone and whose target folder holds every copied file of the stored manifest with its size become `verified`; other unfinished ones become `interrupted`. Incomplete folders without a record get an `interrupted` record. Nothing is deleted.

### jobs.py

`class JobManager(config_store, store, importer, emit)`: queue with `queue.parallel` workers, where a changed limit applies to the next job. `on_insert(disk)` (raises `HostInUse` if the host uses the disk, with one log line; raises if no record can be created, after sending one `failed` event for that medium; the watcher retries in both cases), `host_use(disk)`, `unsaved_record(disk)`, `medium_info(disk) -> (import id | None, start error | None)`, `on_remove(disk)` (cancels a running job or drops a queued one, both recorded as aborted), `cancel(import_id) -> bool`, `status() -> dict`, `shutdown()` (stops jobs so that they are recorded as interrupted). The job snapshots the config when it starts.

### notify.py

`class Notifier(get_config)`: `emit(event)` queues without blocking. A worker thread sends to each active channel with a 10 s timeout and 3 attempts with backoff; one broken channel does not delay the others much or affect imports. Channel plugins register in `CHANNELS: dict[str, type[Channel]]`, where `Channel(config).send(event)` raises on failure. `test_channel(channel_dict) -> None` sends a test message or raises. The state hook runs `shlex.split(on_state)` with `{state}` replaced (`idle|copying|done|error`), no shell, 10 s timeout. With parallel jobs the hook state is aggregated: error beats copying beats done. Progress events follow `progress_step_pct`; 0 switches them off. Error texts never contain secrets.

### web.py

`create_app(config_store, store, jobs, watcher, notifier, data_dir) -> Flask`. JSON API under `/api`, and the built UI from `ingest/static/` (or the folder in `INGEST_STATIC`). `index.html` and the other files outside `assets/` are sent with `Cache-Control: no-cache`; files in `assets/` carry a content hash in their name and are sent `public, max-age=31536000, immutable`. Without a build the page says so with a 404 text; the API still works.

| Route | Purpose |
| --- | --- |
| `GET /healthz` | 200 without login; 503 when the device scan has not finished for 60 s |
| `GET /api/session` | `{setup_required, authenticated, version}` |
| `POST /api/setup {password}` | only while no password is set (checked under the config lock); at least 8 characters; logs in |
| `POST /api/login {password}`, `POST /api/logout` | login is rate limited |
| `POST /api/password {current, new}` | change password; ends other sessions |
| `GET /api/status` | `{state, jobs: [Job], last: Import\|null, media: [Medium], config_error, scan_age_s, now}`. `scan_age_s` is the age in seconds of the last finished device scan, `now` the service's time (ISO 8601 with offset). `state` is `error` while a card that is in has a failed, aborted or interrupted import or none could be created. |
| `POST /api/imports/<id>/cancel` | 202, or 409 if not running |
| `GET /api/imports?result=&limit=&offset=` | `{items: [Import], total}` |
| `GET /api/imports/<id>` | Import plus `manifest_entries: int` and `file_errors: [{path, error}]` |
| `GET /api/imports/<id>/manifest` | JSON download, streamed |
| `GET /api/settings` | `{config: masked dict, revision, restart_required: bool, restart_for: ["ui.port", "ui.enabled"]}`. Only those two wait for a restart; `log_level` applies at once. |
| `PUT /api/settings {config, revision}` | 200 with the same shape, 400 without a revision, 409 if the stored settings changed since `revision` was returned (a keyed hash of the stored config without the password hash), or 422 `{errors: {dotted.path: text}}`; includes the target check |
| `POST /api/settings/preview {template, date_format}` | `{name, based_on}` or `{error}`; based on the last seen medium, or sample values |
| `POST /api/settings/test-target {root}` | `{ok, free_bytes, error}` |
| `POST /api/settings/test-channel {channel, index}` | `{ok, error}`; `channel` may contain masked values |
| `GET /api/devices` | `{items: [Device]}`; each device has `rule`, the allow rule that `POST /api/devices/allow` adds for it (its serial, or its path for a built-in card slot), which the page shows under the button |
| `POST /api/devices/allow {name}` | adds a rule and returns it |

- Job: `{id, state, device, label, serial, files_total, files_done, bytes_total, bytes_done, bytes_verified, eta_seconds, started_at}`
- Medium: `{device, label, serial, allowed, in_use: bool, import: Import|null, error: str|null}`, for each disk that is allowed, removable or on USB or MMC. `import` is the newest import of this very medium (same name, `diskseq` and size).
- Import: `{id, state, started_at, finished_at, device, label, serial, camera, fs_type, files, bytes, duration_s, result, target_path, incomplete_path, error, warnings: [str], excluded}`
- Device: `{name, path, size, bus, removable, serial, allowed, in_use_by_import: bool, partitions: [{path, size, fs_type, label, supported}]}`

Times are ISO 8601 with offset. Errors are `{error: text}` with a fitting status. Every `/api` route except session, setup and login needs a session. Session cookie: HttpOnly, SameSite=Strict, signed with a secret in `/data/session.key` (mode 600) and bound to the password hash. Every non-GET request needs `Content-Type: application/json`, and an `Origin`, if sent, that matches the host. Responses carry a strict CSP (`default-src 'self'`), nosniff and frame denial.

### __main__.py

Wires everything: JSON logging to stdout, umask from `INGEST_UMASK` (default 002), `/data` from `INGEST_DATA`, recovery, the read-only flag clean-up, then notifier, jobs, watcher and waitress. Waitress runs 16 threads (`WEB_THREADS`) and accepts request bodies up to 1 MiB. The port it listens on is written to `$INGEST_RUN/port` (default `/run/ingest/port`) and removed on stop; the health check reads it and falls back to the configured port. The log level follows the config at once; a broken config file is logged once, not on every scan. SIGTERM stops cleanly within 10 s. With `ui.enabled: false` only `/healthz` is served. If the target root is missing at start, the service still runs so that it can be configured.
