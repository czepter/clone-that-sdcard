// Mock of the ingest service for developing and checking the UI without a card or a NAS.
//
//   node mock/server.mjs              Vite dev server (hot reload) and the mock API on one port
//   node mock/server.mjs --dist       serves ui/dist with the CSP header of the real service
//   node mock/server.mjs --port 8080  other port (default 5173, dist 8081)
//   node mock/server.mjs --host 0.0.0.0  listen on all addresses (needed inside a container; default 127.0.0.1)
//
// States are switched at runtime, from a browser or a script:
//   http://localhost:5173/__mock/                      page with one link per state
//   GET /__mock/scenario?name=busy                     status scenario (see SCENARIOS)
//   GET /__mock/session?mode=login|setup|ok|expired    what /api/session says, or drop the login
//   GET /__mock/history?mode=full|empty|error          history list
//   GET /__mock/settings?mode=ok|error                 settings answer
//   GET /__mock/reset                                  back to the defaults
// The password is "password".
import { createServer } from "node:http"
import { readFile, stat } from "node:fs/promises"
import { dirname, extname, join, normalize, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const args = process.argv.slice(2)
const DIST = args.includes("--dist")
const portArg = args.indexOf("--port")
const PORT = portArg >= 0 ? Number(args[portArg + 1]) : DIST ? 8081 : 5173
const hostArg = args.indexOf("--host")
const HOST = hostArg >= 0 ? String(args[hostArg + 1]) : "127.0.0.1"

// The header of ingest/web.py, character for character.
const CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"

const T0 = Date.now()
const iso = (msAgo) => new Date(Date.now() - msAgo).toISOString()
const MIN = 60_000

// ---------------------------------------------------------------- data

const rec = (id, result, extra = {}) => ({
  id,
  state: result ?? "copying",
  started_at: iso(20 * MIN),
  finished_at: result ? iso(2 * MIN) : null,
  device: "/dev/mmcblk0",
  label: "EOS_R5",
  serial: "0x4f2a91c3",
  camera: "Canon EOS R5",
  fs_type: "exfat",
  files: 412,
  bytes: 38_400_000_000,
  duration_s: 1080,
  result,
  target_path: "/target/2026-12-16_EOS_R5_001",
  incomplete_path: null,
  error: null,
  warnings: [],
  excluded: 0,
  ...extra,
})

const medium = (extra = {}) => ({
  device: "/dev/mmcblk0",
  label: "EOS_R5",
  serial: "0x4f2a91c3",
  allowed: true,
  in_use: false,
  import: null,
  error: null,
  ...extra,
})

function job(id, state, extra = {}) {
  const total = 38_400_000_000
  const elapsed = (Date.now() - T0) / 1000
  const copied = Math.min(total, Math.floor(((elapsed * 60_000_000) % (total * 0.7)) + 9_000_000_000))
  const done = Math.min(total, copied)
  return {
    id,
    state,
    device: "/dev/mmcblk0",
    label: "EOS_R5",
    serial: "0x4f2a91c3",
    files_total: 412,
    files_done: Math.floor((done / total) * 412),
    bytes_total: total,
    bytes_done: done,
    bytes_verified: Math.floor(done * 0.62),
    eta_seconds: state === "verifying" ? 140 : 380,
    started_at: iso(4 * MIN),
    ...extra,
  }
}

const SCENARIOS = {
  idle: () => ({ state: "idle", jobs: [], last: rec("h1", "verified", { finished_at: iso(2 * 3600_000) }), media: [] }),
  "idle-first-run": () => ({ state: "idle", jobs: [], last: null, media: [] }),
  safe: () => {
    const r = rec("h1", "verified")
    return { state: "idle", jobs: [], last: r, media: [medium({ import: r })] }
  },
  "safe-warnings": () => {
    const r = rec("h1", "verified", {
      excluded: 12,
      warnings: ["Partition 2 (exfat, 41.0 GB) was not imported.", "3 symlinks were not copied."],
    })
    return { state: "idle", jobs: [], last: r, media: [medium({ import: r })] }
  },
  "safe-two": () => {
    const a = rec("h1", "verified")
    const b = rec("h2", "already_imported", { device: "/dev/sdb", label: "LUMIX_S5", target_path: "/target/2026-12-15_LUMIX_S5_001" })
    return {
      state: "idle",
      jobs: [],
      last: a,
      media: [medium({ import: a }), medium({ device: "/dev/sdb", label: "LUMIX_S5", import: b })],
    }
  },
  duplicate: () => {
    const r = rec("h1", "already_imported", { error: null })
    return { state: "idle", jobs: [], last: r, media: [medium({ import: r })] }
  },
  busy: () => ({ state: "copying", jobs: [job("j1", "copying")], last: rec("h0", "verified", { finished_at: iso(3 * 3600_000) }), media: [medium({ import: rec("j1", null) })] }),
  verifying: () => ({ state: "verifying", jobs: [job("j1", "verifying")], last: null, media: [medium({ import: rec("j1", null) })] }),
  finalizing: () => ({ state: "finalizing", jobs: [job("j1", "finalizing")], last: null, media: [medium({ import: rec("j1", null) })] }),
  "busy-two": () => ({
    state: "copying",
    jobs: [job("j1", "copying"), job("j2", "queued", { device: "/dev/sdb", label: "LUMIX_S5", serial: null })],
    last: null,
    media: [],
  }),
  preparing: () => ({ state: "preparing", jobs: [job("j1", "preparing", { bytes_total: 0 })], last: null, media: [] }),
  waiting: () => ({ state: "idle", jobs: [], last: null, media: [medium()] }),
  failed: () => {
    const r = rec("h1", "failed", {
      error: "Checksum mismatch on 2 files. Keep the card.",
      target_path: null,
      incomplete_path: "/target/.incomplete/h1",
    })
    return { state: "error", jobs: [], last: r, media: [medium({ import: r })] }
  },
  aborted: () => {
    const r = rec("h1", "aborted", { target_path: null, files: 130, bytes: 9_000_000_000 })
    return { state: "error", jobs: [], last: r, media: [medium({ import: r })] }
  },
  interrupted: () => {
    const r = rec("h1", "interrupted", { target_path: null })
    return { state: "error", jobs: [], last: r, media: [medium({ import: r })] }
  },
  "bad-and-good": () => {
    const a = rec("h1", "failed", { label: "EOS_A", device: "/dev/sdb", error: "No files on the medium match the source settings.", target_path: null })
    const b = rec("h2", "verified", { label: "EOS_B", device: "/dev/sdc" })
    return {
      state: "error",
      jobs: [],
      last: b,
      media: [medium({ device: "/dev/sdb", label: "EOS_A", import: a }), medium({ device: "/dev/sdc", label: "EOS_B", import: b })],
    }
  },
  "start-error": () => ({
    state: "error",
    jobs: [],
    last: null,
    media: [medium({ error: "The import could not be started because the history cannot be written (OperationalError: disk is full)." })],
  }),
  stranger: () => ({ state: "idle", jobs: [], last: null, media: [medium({ device: "/dev/sdd", label: "NEW_CARD", allowed: false })] }),
  "in-use": () => {
    const r = rec("h1", "verified")
    return {
      state: "idle",
      jobs: [],
      last: r,
      media: [medium({ import: r }), medium({ device: "/dev/sda", label: "BOOT", in_use: true })],
    }
  },
  "config-error": () => {
    const r = rec("h1", "verified")
    return { state: "idle", jobs: [], last: r, media: [medium({ import: r })], config_error: "config.yaml line 14: target.template is not valid YAML." }
  },
  // Failure modes of the connection itself.
  lost: () => ({ __fail: "drop" }),
  "http-500": () => ({ __fail: 500 }),
  slow: () => ({ __fail: "hang" }),
  garbage: () => ({ __raw: { state: "idle", jobs: "none", media: 7 } }),
}

const DEFAULT_CONFIG = () => ({
  schema: 1,
  source: {
    allow: [{ path: "/dev/mmcblk*" }, { bus: "usb" }],
    subfolders: [],
    include: ["**/*"],
    exclude: ["**/.*", "System Volume Information/**", "$RECYCLE.BIN/**"],
  },
  target: { root: "/target", template: "{date}_{label}_{seq}", date_format: "%Y-%m-%d", reserve_gb: 50, owner: null },
  verify: { algorithm: "xxh64", dedup_media: true, dedup_files: false },
  queue: { parallel: 1 },
  notify: {
    progress_step_pct: 25,
    channels: [
      { type: "webhook", url: "https://hooks.example.com/********", token: "********", ref: "0:7c1e" },
      { type: "ntfy", url: "https://ntfy.sh", topic: "card-ingest", token: "", ref: "1:b20d" },
    ],
  },
  hooks: { on_state: null },
  ui: { enabled: true, port: 8080 },
  log_level: "info",
})

const DEVICES = () => [
  {
    name: "mmcblk0",
    path: "/dev/mmcblk0",
    size: 64_000_000_000,
    bus: "mmc",
    removable: true,
    serial: "0x4f2a91c3",
    allowed: true,
    rule: { path: "/dev/mmcblk0" },
    in_use_by_import: state.scenario === "busy",
    partitions: [{ path: "/dev/mmcblk0p1", size: 63_900_000_000, fs_type: "exfat", label: "EOS_R5", supported: true }],
  },
  {
    name: "sdb",
    path: "/dev/sdb",
    size: 128_000_000_000,
    bus: "usb",
    removable: true,
    serial: "000000000820",
    allowed: state.allowedSdb,
    rule: { serial: "000000000820" },
    in_use_by_import: false,
    partitions: [
      { path: "/dev/sdb1", size: 100_000_000_000, fs_type: "ntfs", label: "LUMIX_S5", supported: true },
      { path: "/dev/sdb2", size: 28_000_000_000, fs_type: "btrfs", label: null, supported: false },
    ],
  },
  { name: "sdc", path: "/dev/sdc", size: 16_000_000_000, bus: "usb", removable: true, serial: null, allowed: false, rule: { path: "/dev/sdc" }, in_use_by_import: false, partitions: [] },
]

// ---------------------------------------------------------------- state

const freshState = () => ({
  revision: 1,
  scenario: "idle",
  session: "login", // login | setup | ok
  loggedIn: false,
  history: "full", // full | empty | error
  settingsMode: "ok", // ok | error
  config: DEFAULT_CONFIG(),
  initialPort: 8080,
  allowedSdb: false,
  cancelled: false,
})
let state = freshState()

const HISTORY = (() => {
  const results = ["verified", "verified", "already_imported", "failed", "verified", "aborted", "interrupted", "verified"]
  return Array.from({ length: 58 }, (_, i) => {
    const result = results[i % results.length]
    return rec(`imp-${String(58 - i).padStart(3, "0")}`, result, {
      started_at: iso((i + 1) * 5 * 3600_000),
      finished_at: iso((i + 1) * 5 * 3600_000 - 18 * MIN),
      label: i % 5 === 3 ? null : ["EOS_R5", "LUMIX_S5", "GOPRO_12", "DJI_AIR"][i % 4],
      serial: i % 3 === 0 ? "0x4f2a91c3" : null,
      files: 80 + ((i * 37) % 600),
      bytes: 4_000_000_000 + i * 713_000_000,
      duration_s: 120 + ((i * 53) % 1900),
      target_path: result === "verified" || result === "already_imported" ? `/target/2026-12-${String(16 - (i % 15)).padStart(2, "0")}_card_${String(i).padStart(3, "0")}` : null,
      error: result === "failed" ? "Checksum mismatch on 2 files." : null,
      incomplete_path: result === "failed" ? `/target/.incomplete/imp-${i}` : null,
      warnings: i % 7 === 0 ? ["3 symlinks were not copied."] : [],
    })
  })
})()

// ---------------------------------------------------------------- API

const json = (res, code, body, headers = {}) => {
  const text = JSON.stringify(body)
  res.writeHead(code, { "Content-Type": "application/json", "Cache-Control": "no-store", ...headers })
  res.end(text)
}

async function readBody(req) {
  const chunks = []
  for await (const c of req) chunks.push(c)
  const text = Buffer.concat(chunks).toString("utf8")
  try {
    return text ? JSON.parse(text) : {}
  } catch {
    return {}
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

const KNOWN = new Set(["date", "time", "label", "serial", "camera", "seq"])

function validate(cfg) {
  const errors = {}
  const t = cfg?.target ?? {}
  const bad = String(t.template ?? "").match(/\{([^}]*)\}/g)?.filter((p) => !KNOWN.has(p.slice(1, -1)))
  if (bad?.length) errors["target.template"] = `Unknown placeholder ${bad[0]}.`
  if (!String(t.root ?? "").startsWith("/target")) errors["target.root"] = "The folder does not exist or is not writable."
  if (typeof t.reserve_gb !== "number") errors["target.reserve_gb"] = "Enter a number."
  if (t.owner != null && !/^\d+:\d+$/.test(String(t.owner))) errors["target.owner"] = "Use numeric user:group, for example 1000:1000."
  const port = cfg?.ui?.port
  if (!Number.isInteger(port) || port < 1 || port > 65535) errors["ui.port"] = "The port must be a number from 1 to 65535."
  if (typeof cfg?.queue?.parallel !== "number" || cfg.queue.parallel < 1) errors["queue.parallel"] = "Enter a whole number of 1 or more."
  ;(cfg?.source?.include ?? []).forEach((g, i) => {
    if (String(g).includes("!!")) errors[`source.include.${i}`] = `The pattern "${g}" is not valid.`
  })
  ;(cfg?.source?.allow ?? []).forEach((r, i) => {
    if (r.bus === "firewire") errors[`source.allow.${i}.bus`] = "Unknown bus."
    if (!r.path && !r.bus && !r.serial) errors[`source.allow.${i}`] = "A rule needs at least one field."
  })
  ;(cfg?.notify?.channels ?? []).forEach((c, i) => {
    if (c.type === "webhook" && c.url && !/^https?:\/\//.test(c.url)) errors[`notify.channels.${i}.url`] = "The URL must start with http:// or https://."
    if (c.type === "smtp" && c.host && !(Number.isInteger(c.port) && c.port > 0)) errors[`notify.channels.${i}.port`] = "The port must be a number."
  })
  if (cfg?.hooks?.on_state && String(cfg.hooks.on_state).includes("|")) errors["hooks.on_state"] = "Pipes are not supported because the command runs without a shell."
  return errors
}

function restartFor(cfg) {
  const out = []
  if (cfg.ui.port !== state.initialPort) out.push("ui.port")
  if (cfg.ui.enabled === false) out.push("ui.enabled")
  return out
}

async function api(req, res, path, url) {
  const m = req.method ?? "GET"
  if (path === "/session" && m === "GET") {
    return json(res, 200, { setup_required: state.session === "setup", authenticated: state.loggedIn, version: "mock" })
  }
  if (path === "/setup" && m === "POST") {
    const b = await readBody(req)
    if (state.session !== "setup") return json(res, 409, { error: "A password is already set." })
    if (String(b.password ?? "").length < 8) return json(res, 400, { error: "The password needs at least 8 characters." })
    state.session = "ok"
    state.loggedIn = true
    return json(res, 200, { ok: true })
  }
  if (path === "/login" && m === "POST") {
    const b = await readBody(req)
    await sleep(250)
    if (b.password !== "password") return json(res, 401, { error: "Wrong password." })
    state.loggedIn = true
    return json(res, 200, { ok: true })
  }
  if (path === "/logout" && m === "POST") {
    state.loggedIn = false
    return json(res, 200, { ok: true })
  }
  if (!state.loggedIn) return json(res, 401, { error: "Sign in first." })

  if (path === "/password" && m === "POST") {
    const b = await readBody(req)
    if (b.current !== "password") return json(res, 401, { error: "The current password is wrong." })
    return json(res, 200, { ok: true })
  }

  if (path === "/status" && m === "GET") {
    const make = SCENARIOS[state.scenario] ?? SCENARIOS.idle
    const s = make()
    if (s.__fail === "drop") return req.socket.destroy()
    if (s.__fail === 500) return json(res, 500, { error: "Internal error." })
    if (s.__fail === "hang") return void setTimeout(() => json(res, 200, SCENARIOS.idle()), 30_000)
    if (s.__raw) return json(res, 200, s.__raw)
    return json(res, 200, { config_error: null, scan_age_s: 1.2, now: new Date().toISOString(), ...s })
  }

  const cancel = path.match(/^\/imports\/([^/]+)\/cancel$/)
  if (cancel && m === "POST") {
    if (!(SCENARIOS[state.scenario]?.().jobs ?? []).length) return json(res, 409, { error: "This import is not running." })
    setTimeout(() => (state.scenario = "aborted"), 1500)
    return json(res, 202, { ok: true })
  }

  if (path === "/imports" && m === "GET") {
    if (state.history === "error") return json(res, 500, { error: "The history database is locked." })
    if (state.history === "empty") return json(res, 200, { items: [], total: 0 })
    const result = url.searchParams.get("result")
    const limit = Number(url.searchParams.get("limit") ?? 50)
    const offset = Number(url.searchParams.get("offset") ?? 0)
    const all = result ? HISTORY.filter((r) => r.result === result) : HISTORY
    await sleep(120)
    return json(res, 200, { items: all.slice(offset, offset + limit), total: all.length })
  }
  const one = path.match(/^\/imports\/([^/]+)$/)
  if (one && m === "GET") {
    const r = HISTORY.find((x) => x.id === decodeURIComponent(one[1]))
    if (!r) return json(res, 404, { error: "No such import." })
    const failed = r.result === "failed"
    return json(res, 200, {
      ...r,
      manifest_entries: failed ? 0 : r.files,
      file_errors: failed
        ? [
            { path: "DCIM/100EOSR5/IMG_0412.CR3", error: "Checksum mismatch: the copy differs from the card." },
            { path: "DCIM/100EOSR5/IMG_0413.CR3", error: "Checksum mismatch: the copy differs from the card." },
          ]
        : [],
    })
  }
  const manifest = path.match(/^\/imports\/([^/]+)\/manifest$/)
  if (manifest && m === "GET") {
    res.writeHead(200, { "Content-Type": "application/json", "Content-Disposition": "attachment" })
    return res.end(JSON.stringify([{ path: "DCIM/IMG_0001.CR3", size: 1, mtime: 0, checksum: "00" }]))
  }

  if (path === "/settings" && m === "GET") {
    if (state.settingsMode === "error") return json(res, 500, { error: "The config file cannot be read." })
    await sleep(100)
    return json(res, 200, { config: state.config, revision: `r${state.revision}`, restart_required: false, restart_for: restartFor(state.config) })
  }
  if (path === "/settings" && m === "PUT") {
    const b = await readBody(req)
    await sleep(350)
    if (b.revision !== `r${state.revision}`) {
      return json(res, 409, { error: "The settings were changed since this page loaded them. Nothing was saved." })
    }
    const errors = validate(b.config)
    if (Object.keys(errors).length) return json(res, 422, { errors })
    state.config = b.config
    state.revision += 1
    return json(res, 200, { config: state.config, revision: `r${state.revision}`, restart_required: restartFor(state.config).length > 0, restart_for: restartFor(state.config) })
  }
  if (path === "/settings/preview" && m === "POST") {
    const b = await readBody(req)
    const bad = String(b.template ?? "").match(/\{([^}]*)\}/g)?.filter((p) => !KNOWN.has(p.slice(1, -1)))
    if (bad?.length) return json(res, 200, { error: `Unknown placeholder ${bad[0]}.` })
    if (!String(b.template ?? "").trim()) return json(res, 200, { error: "The template is empty." })
    const name = String(b.template)
      .replaceAll("{date}", "2026-12-16")
      .replaceAll("{time}", "143005")
      .replaceAll("{label}", "EOS_R5")
      .replaceAll("{serial}", "0x4f2a91c3")
      .replaceAll("{camera}", "Canon EOS R5")
      .replaceAll("{seq}", "001")
    return json(res, 200, { name, based_on: "EOS_R5 (/dev/mmcblk0)" })
  }
  if (path === "/settings/test-target" && m === "POST") {
    const b = await readBody(req)
    await sleep(300)
    return String(b.root ?? "").startsWith("/target")
      ? json(res, 200, { ok: true, free_bytes: 812_000_000_000, error: null })
      : json(res, 200, { ok: false, free_bytes: null, error: `${b.root} does not exist.` })
  }
  if (path === "/settings/test-channel" && m === "POST") {
    const b = await readBody(req)
    await sleep(700)
    const bad = String(b.channel?.url ?? b.channel?.host ?? "").includes("fail")
    return json(res, 200, bad ? { ok: false, error: "Connection refused." } : { ok: true, error: null })
  }
  if (path === "/devices" && m === "GET") return json(res, 200, { items: DEVICES() })
  if (path === "/devices/allow" && m === "POST") {
    const b = await readBody(req)
    await sleep(300)
    if (b.name === "sdb") state.allowedSdb = true
    state.revision += 1
    return json(res, 200, b.name === "sdb" ? { serial: "000000000820" } : { path: `/dev/${b.name}` })
  }
  return json(res, 404, { error: "No such route." })
}

// ---------------------------------------------------------------- control page

function control(req, res, url) {
  const p = url.pathname.replace(/^\/__mock\/?/, "")
  const q = url.searchParams
  if (p === "reset") state = freshState()
  else if (p === "scenario") state.scenario = q.get("name") ?? "idle"
  else if (p === "session") {
    const mode = q.get("mode") ?? "ok"
    if (mode === "expired") state.loggedIn = false
    else if (mode === "ok") (state.session = "ok"), (state.loggedIn = true)
    else (state.session = mode), (state.loggedIn = false)
  } else if (p === "history") state.history = q.get("mode") ?? "full"
  else if (p === "settings") state.settingsMode = q.get("mode") ?? "ok"
  if (p) return json(res, 200, { scenario: state.scenario, session: state.session, loggedIn: state.loggedIn, history: state.history, settings: state.settingsMode })
  const links = Object.keys(SCENARIOS).map((n) => `<li><a href="/__mock/scenario?name=${n}">${n}</a>${n === state.scenario ? " (current)" : ""}</li>`).join("")
  res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" })
  res.end(`<!doctype html><meta charset=utf-8><title>Mock</title><body style="font-family:system-ui;margin:2rem"><h1>Mock service</h1>
<p>Password: <code>password</code>. <a href="/">Open the UI</a>. <a href="/__mock/reset">Reset</a></p>
<h2>Status scenario</h2><ul>${links}</ul>
<h2>Other</h2><ul>
<li><a href="/__mock/session?mode=setup">session: setup</a>, <a href="/__mock/session?mode=login">login</a>, <a href="/__mock/session?mode=ok">signed in</a>, <a href="/__mock/session?mode=expired">expire the login</a></li>
<li><a href="/__mock/history?mode=empty">history: empty</a>, <a href="/__mock/history?mode=error">error</a>, <a href="/__mock/history?mode=full">full</a></li>
<li><a href="/__mock/settings?mode=error">settings: error</a>, <a href="/__mock/settings?mode=ok">ok</a></li></ul>`)
}

// ---------------------------------------------------------------- static files (dist)

const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".json": "application/json",
  ".woff2": "font/woff2",
  ".png": "image/png",
}

async function serveDist(req, res, url) {
  const dist = join(root, "dist")
  let file = normalize(join(dist, decodeURIComponent(url.pathname)))
  if (!file.startsWith(dist)) return json(res, 403, { error: "No." })
  try {
    if ((await stat(file)).isDirectory()) file = join(file, "index.html")
  } catch {
    file = join(dist, "index.html")
  }
  try {
    const body = await readFile(file)
    res.writeHead(200, {
      "Content-Type": TYPES[extname(file)] ?? "application/octet-stream",
      "Content-Security-Policy": CSP,
      "X-Content-Type-Options": "nosniff",
      "Cache-Control": "no-store",
    })
    res.end(body)
  } catch {
    json(res, 404, { error: "Run npm run build first." })
  }
}

// ---------------------------------------------------------------- server

let vite = null
if (!DIST) {
  const { createServer: createVite } = await import("vite")
  vite = await createVite({ root, server: { middlewareMode: true, allowedHosts: HOST === "127.0.0.1" ? undefined : true }, appType: "spa" })
}

const server = createServer(async (req, res) => {
  const url = new URL(req.url ?? "/", `http://${req.headers.host}`)
  try {
    if (url.pathname.startsWith("/__mock")) return control(req, res, url)
    if (url.pathname === "/healthz") return json(res, 200, { ok: true })
    if (url.pathname.startsWith("/api/")) return await api(req, res, url.pathname.slice(4), url)
    if (DIST) return await serveDist(req, res, url)
    vite.middlewares(req, res)
  } catch (e) {
    console.error(e)
    if (!res.headersSent) json(res, 500, { error: "Mock failed." })
  }
})

server.listen(PORT, HOST, () => {
  console.log(`Mock service on http://${HOST}:${PORT}/ (${DIST ? "dist with CSP" : "vite dev"}), controls at /__mock/`)
})
