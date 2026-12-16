export function bytes(n: number | null | undefined): string {
  if (n == null) return ""
  const units = ["B", "kB", "MB", "GB", "TB"]
  let v = n
  let i = 0
  while (v >= 1000 && i < units.length - 1) {
    v /= 1000
    i++
  }
  const digits = i === 0 || v >= 100 ? 0 : v >= 10 ? 1 : 2
  return `${v.toFixed(digits)} ${units[i]}`
}

export function duration(sec: number | null | undefined): string {
  if (sec == null) return ""
  const total = Math.round(sec)
  if (total < 60) return `${total} s`
  const m = Math.floor(total / 60)
  const s = total % 60
  if (m < 60) return s ? `${m} min ${s} s` : `${m} min`
  return `${Math.floor(m / 60)} h ${m % 60} min`
}

export function eta(sec: number | null | undefined): string {
  if (sec == null) return "Estimating time left"
  if (sec < 10) return "Less than 10 seconds left"
  if (sec < 90) return `About ${Math.round(sec / 5) * 5} seconds left`
  return `About ${Math.round(sec / 60)} min left`
}

export function when(iso: string | null | undefined): string {
  if (!iso) return ""
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })
}

// The time at the NAS right now, as far as this page can tell: the service's clock in its last answer plus the
// time that has passed here since. A phone and a NAS rarely agree on the time, and an age that mixes the two
// can be hours off. Without a usable answer it falls back to the clock of this device.
export function serviceNow(serviceTime: string | null | undefined, receivedAt: number | null, localNow: number): number {
  const t = serviceTime ? Date.parse(serviceTime) : NaN
  if (Number.isNaN(t) || receivedAt === null) return localNow
  return t + Math.max(0, localNow - receivedAt)
}

// How long ago `iso` was, measured on the clock the caller passes (use serviceNow for times from the service).
// A time in the future cannot be an age. It is shown as it is, never as "just now".
export function ago(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return ""
  const diff = (now - new Date(iso).getTime()) / 1000
  if (Number.isNaN(diff) || diff < -5) return when(iso)
  const s = Math.max(0, diff)
  if (s < 60) return "just now"
  if (s < 3600) return `${Math.round(s / 60)} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return when(iso)
}

export function percent(done: number, total: number): number {
  return total > 0 ? Math.min(100, Math.floor((done / total) * 100)) : 0
}

export const RESULT_LABEL: Record<string, string> = {
  verified: "Verified",
  failed: "Failed",
  aborted: "Aborted",
  already_imported: "Already imported",
  interrupted: "Interrupted",
}

export function resultLabel(result: string | null): string {
  return result ? (RESULT_LABEL[result] ?? result) : "Unknown"
}

export function cardName(rec: { label: string | null; device: string }): string {
  return rec.label || rec.device || "Unnamed card"
}
