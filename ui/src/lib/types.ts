import {
  type JsonObject,
  DecodeError,
  bool,
  isJsonObject,
  list,
  num,
  numOrNull,
  record,
  str,
  strOrNull,
  strings,
  isRecord,
} from "@/lib/json"

export const RESULTS = ["verified", "failed", "aborted", "already_imported", "interrupted"] as const
export type Result = (typeof RESULTS)[number]

// `result` stays a plain string: a value this page does not know is never treated as a good one.
export interface ImportRecord {
  id: string
  state: string
  started_at: string | null
  finished_at: string | null
  device: string
  label: string | null
  serial: string | null
  camera: string | null
  fs_type: string | null
  files: number
  bytes: number
  duration_s: number | null
  result: string | null
  target_path: string | null
  incomplete_path: string | null
  error: string | null
  warnings: string[]
  excluded: number
}

export interface FileError {
  path: string
  error: string
}

export interface ImportDetail extends ImportRecord {
  manifest_entries: number
  file_errors: FileError[]
}

export interface Job {
  id: string
  state: string
  device: string
  label: string | null
  serial: string | null
  files_total: number
  files_done: number
  bytes_total: number
  bytes_done: number
  bytes_verified: number
  eta_seconds: number | null
  started_at: string | null
}

export interface Medium {
  device: string
  label: string | null
  serial: string | null
  allowed: boolean
  in_use: boolean
  import: ImportRecord | null
  error: string | null
}

export interface Status {
  state: string
  jobs: Job[]
  last: ImportRecord | null
  media: Medium[]
  config_error: string | null
  // How old the service's list of devices is, in seconds. null: the service did not say, which counts as unknown.
  scan_age_s: number | null
  // The service's own clock when it answered. null: not given.
  now: string | null
}

export interface Partition {
  path: string
  size: number
  fs_type: string | null
  label: string | null
  supported: boolean
}

export interface Device {
  name: string
  path: string
  size: number
  bus: string
  removable: boolean
  serial: string | null
  allowed: boolean
  // The rule that "Add to allow-list" adds for this device, as the service will add it.
  rule: AllowedRule | null
  in_use_by_import: boolean
  partitions: Partition[]
}

export interface AllowedRule {
  path?: string
  bus?: string
  serial?: string
}

export interface Page<T> {
  items: T[]
  total: number
}

export interface SettingsPayload {
  config: JsonObject
  // Says which stored settings this page was shown. A save sends it back, and the service refuses a save
  // when the stored settings have changed since.
  revision: string
  restart_required: boolean
  restart_for: string[]
}

export function decodeImport(u: unknown): ImportRecord {
  const r = record(u, "import")
  return {
    id: str(r.id),
    state: str(r.state),
    started_at: strOrNull(r.started_at),
    finished_at: strOrNull(r.finished_at),
    device: str(r.device),
    label: strOrNull(r.label),
    serial: strOrNull(r.serial),
    camera: strOrNull(r.camera),
    fs_type: strOrNull(r.fs_type),
    files: num(r.files),
    bytes: num(r.bytes),
    duration_s: numOrNull(r.duration_s),
    result: strOrNull(r.result),
    target_path: strOrNull(r.target_path),
    incomplete_path: strOrNull(r.incomplete_path),
    error: strOrNull(r.error),
    warnings: strings(r.warnings),
    excluded: num(r.excluded),
  }
}

function decodeImportOrNull(u: unknown): ImportRecord | null {
  return u == null ? null : decodeImport(u)
}

export function decodeImportDetail(u: unknown): ImportDetail {
  const r = record(u, "import")
  const errors = Array.isArray(r.file_errors) ? r.file_errors : []
  return {
    ...decodeImport(u),
    manifest_entries: num(r.manifest_entries),
    file_errors: errors.filter(isRecord).map((e) => ({ path: str(e.path), error: str(e.error) })),
  }
}

function decodeJob(u: unknown): Job {
  const r = record(u, "job")
  return {
    id: str(r.id),
    state: str(r.state),
    device: str(r.device),
    label: strOrNull(r.label),
    serial: strOrNull(r.serial),
    files_total: num(r.files_total),
    files_done: num(r.files_done),
    bytes_total: num(r.bytes_total),
    bytes_done: num(r.bytes_done),
    bytes_verified: num(r.bytes_verified),
    eta_seconds: numOrNull(r.eta_seconds),
    started_at: strOrNull(r.started_at),
  }
}

function decodeMedium(u: unknown): Medium {
  const r = record(u, "medium")
  return {
    device: str(r.device),
    label: strOrNull(r.label),
    serial: strOrNull(r.serial),
    allowed: bool(r.allowed),
    in_use: bool(r.in_use),
    import: decodeImportOrNull(r.import),
    error: strOrNull(r.error),
  }
}

export function decodeStatus(u: unknown): Status {
  const r = record(u, "status")
  return {
    state: str(r.state),
    jobs: list(r.jobs, "jobs").map(decodeJob),
    last: decodeImportOrNull(r.last),
    // An older service has no media list. Without one the page is idle, never green.
    media: r.media === undefined ? [] : list(r.media, "media").map(decodeMedium),
    config_error: strOrNull(r.config_error),
    scan_age_s: numOrNull(r.scan_age_s),
    now: strOrNull(r.now),
  }
}

export function decodePage(u: unknown): Page<ImportRecord> {
  const r = record(u, "imports")
  const items = list(r.items, "items").map(decodeImport)
  return { items, total: num(r.total, items.length) }
}

function decodeDevice(u: unknown): Device {
  const r = record(u, "device")
  const parts = Array.isArray(r.partitions) ? r.partitions : []
  return {
    name: str(r.name),
    path: str(r.path),
    size: num(r.size),
    bus: str(r.bus, "other"),
    removable: bool(r.removable),
    serial: strOrNull(r.serial),
    allowed: bool(r.allowed),
    rule: isRecord(r.rule) ? decodeRule(r.rule) : null,
    in_use_by_import: bool(r.in_use_by_import),
    partitions: parts.filter(isRecord).map((p) => ({
      path: str(p.path),
      size: num(p.size),
      fs_type: strOrNull(p.fs_type),
      label: strOrNull(p.label),
      supported: bool(p.supported),
    })),
  }
}

export function decodeDevices(u: unknown): Device[] {
  return list(record(u, "devices").items, "items").map(decodeDevice)
}

export function decodeRule(u: unknown): AllowedRule {
  const r = record(u, "rule")
  const out: AllowedRule = {}
  if (typeof r.path === "string") out.path = r.path
  if (typeof r.bus === "string") out.bus = r.bus
  if (typeof r.serial === "string") out.serial = r.serial
  return out
}

export function decodeSettings(u: unknown): SettingsPayload {
  const r = record(u, "settings")
  const config = r.config
  if (!isJsonObject(config)) throw new DecodeError("config is not an object")
  for (const section of ["source", "target", "verify", "queue", "notify", "hooks", "ui"]) {
    if (!isJsonObject(config[section])) throw new DecodeError(`config.${section} is missing`)
  }
  const notify = config.notify
  if (!isJsonObject(notify) || !Array.isArray(notify.channels)) throw new DecodeError("notify.channels is missing")
  const source = config.source
  if (!isJsonObject(source) || !Array.isArray(source.allow)) throw new DecodeError("source.allow is missing")
  return { config, revision: str(r.revision), restart_required: bool(r.restart_required), restart_for: strings(r.restart_for) }
}

export interface PreviewResult {
  name: string | null
  based_on: string | null
  error: string | null
}

export function decodePreview(u: unknown): PreviewResult {
  const r = record(u, "preview")
  return { name: strOrNull(r.name), based_on: strOrNull(r.based_on), error: strOrNull(r.error) }
}

export interface TestResult {
  ok: boolean
  error: string | null
  free_bytes: number | null
}

export function decodeTest(u: unknown): TestResult {
  const r = record(u, "test")
  return { ok: bool(r.ok), error: strOrNull(r.error), free_bytes: numOrNull(r.free_bytes) }
}

export interface Session {
  setup_required: boolean
  authenticated: boolean
}

export function decodeSession(u: unknown): Session {
  const r = record(u, "session")
  return { setup_required: bool(r.setup_required), authenticated: bool(r.authenticated) }
}
