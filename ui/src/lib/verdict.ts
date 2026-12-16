// Decides what the Status view tells the person at the NAS. This is the only place that can say
// "safe to remove", and it says so only when all of this holds:
//   - the connection is fine and the last answer is fresh,
//   - the service's list of devices is fresh too (its scan of the readers is not stuck),
//   - no job exists,
//   - every card that is in an allowed reader ended verified or already imported.
// The verdict always names the card. Keep this module free of React and of the DOM.
import type { ImportRecord, Job, Medium, Status } from "@/lib/types"

export type Conn = "loading" | "ok" | "lost"
export type Tone = "safe" | "wait" | "bad" | "idle"

// An answer older than this counts as a lost connection.
export const STALE_MS = 6000

// The service scans its readers every few seconds. If its list of devices is older than this, the scan is stuck,
// and the list may not show the card that is in the reader now.
export const SCAN_STALE_S = 10

export const STATE_TEXT: Record<string, string> = {
  queued: "Waiting for another import to finish.",
  preparing: "Reading the card and checking free space.",
  copying: "Copying files to the NAS.",
  verifying: "Checking every copied file against the card.",
  finalizing: "Moving the folder into place and unmounting the card.",
}

export const STATE_NAME: Record<string, string> = {
  queued: "Waiting",
  preparing: "Preparing",
  copying: "Copying",
  verifying: "Checking files",
  finalizing: "Finishing",
}

const GOOD = ["verified", "already_imported"]

export interface VerdictItem {
  name: string
  medium: Medium
  rec: ImportRecord | null
}

interface Common {
  key: string
  headline: string
  detail: string
  items: VerdictItem[]
  strangers: Medium[]
  inUse: Medium[]
}

export type Verdict =
  | (Common & { kind: "safe"; tone: "safe"; safe: true })
  | (Common & { kind: "loading" | "lost" | "stuck" | "busy" | "bad" | "waiting" | "idle"; tone: Exclude<Tone, "safe">; safe: false })

export interface VerdictInput {
  conn: Conn
  status: Status | null
  // When the last good answer arrived, or null if none did.
  receivedAt: number | null
  now: number
}

export function mediumName(m: Pick<Medium, "label" | "device"> & { import?: Pick<ImportRecord, "label"> | null }): string {
  const label = m.import?.label || m.label
  return label ? `${label} (${m.device})` : m.device
}

function names(list: Medium[]): string {
  return list.map(mediumName).join(", ")
}

function countStates(jobs: Job[]): string {
  const counts = new Map<string, number>()
  for (const j of jobs) counts.set(j.state, (counts.get(j.state) ?? 0) + 1)
  return [...counts].map(([s, n]) => `${n} ${(STATE_NAME[s] ?? s).toLowerCase()}`).join(", ")
}

const NONE = { items: [], strangers: [], inUse: [] } satisfies Pick<Common, "items" | "strangers" | "inUse">

export function isStale(input: Pick<VerdictInput, "conn" | "receivedAt" | "now">): boolean {
  if (input.conn === "lost") return true
  return input.conn === "ok" && (input.receivedAt === null || input.now - input.receivedAt > STALE_MS)
}

export function verdict(input: VerdictInput): Verdict {
  const { status } = input
  if (isStale(input)) {
    if (!status) {
      return {
        kind: "lost",
        key: "lost",
        tone: "bad",
        safe: false,
        headline: "Connection lost. Do not remove the card.",
        detail: "This page cannot reach the service, so it cannot tell whether an import is running.",
        ...NONE,
      }
    }
    const known = status.jobs.length ? `Last known: ${countStates(status.jobs)}.` : "Last known: no import running."
    return {
      kind: "lost",
      key: "lost",
      tone: "bad",
      safe: false,
      headline: "Connection lost. Do not remove the card.",
      detail: `This page cannot reach the service, so it cannot tell whether an import is still running. ${known} The page keeps trying.`,
      ...NONE,
    }
  }
  if (!status || input.conn === "loading") {
    return { kind: "loading", key: "loading", tone: "idle", safe: false, headline: "Connecting to the service", detail: "", ...NONE }
  }

  const jobs = status.jobs
  if (jobs.length > 0) {
    const first = jobs[0]
    const states = jobs
      .map((j) => j.state)
      .sort()
      .join(",")
    return {
      kind: "busy",
      key: `busy:${states}`,
      tone: "wait",
      safe: false,
      headline: jobs.length === 1 ? "Do not remove the card" : "Do not remove any card",
      detail:
        jobs.length === 1 && first ? (STATE_TEXT[first.state] ?? "Import in progress.") : `${jobs.length} imports are running: ${countStates(jobs)}.`,
      ...NONE,
    }
  }

  // How old the device list was when it was read: its age in the answer plus the time since the answer came.
  const listAge = status.scan_age_s === null ? Infinity : status.scan_age_s + Math.max(0, input.now - (input.receivedAt ?? input.now)) / 1000
  if (listAge > SCAN_STALE_S) {
    return {
      kind: "stuck",
      key: "stuck",
      tone: "bad",
      safe: false,
      headline: "The service cannot check the readers. Do not remove the card.",
      detail: "Its list of devices is out of date, so this page cannot tell which card is in a reader now.",
      ...NONE,
    }
  }

  const media = status.media
  // A disk the host uses is never imported, so it can neither fail nor be waited for: it is only a note.
  const inUse = media.filter((m) => m.allowed && m.in_use)
  const cards = media.filter((m) => m.allowed && !m.in_use)
  const strangers = media.filter((m) => !m.allowed)
  const isGood = (m: Medium) => !m.error && m.import?.result != null && GOOD.includes(m.import.result)
  const bad = cards.filter((m) => m.error || (m.import?.result != null && !GOOD.includes(m.import.result)))
  const waiting = cards.filter((m) => !m.error && !m.import?.result)
  const good = cards.filter(isGood)
  const items = (list: Medium[]): VerdictItem[] => list.map((m) => ({ name: mediumName(m), medium: m, rec: m.import }))

  const [first] = bad
  if (first) {
    const result = first.import?.result
    const alone = bad.length === 1
    let headline = `Keep these cards: ${names(bad)}.`
    let detail = "Their imports did not finish. The cards still hold the only complete copy."
    if (alone && first.error) {
      headline = `${mediumName(first)} was not imported. Keep the card.`
      detail = first.error
    } else if (alone && result === "failed") {
      headline = `Import failed. Keep ${mediumName(first)}.`
      detail = first.import?.error || "The import did not finish. The card still holds the only complete copy."
    } else if (alone && result === "aborted") {
      headline = `Import aborted. Nothing was imported from ${mediumName(first)}.`
      detail = "The card was removed or the import was cancelled. Insert the card again to import it."
    } else if (alone && result === "interrupted") {
      headline = `Import interrupted. Keep ${mediumName(first)}.`
      detail = "The service stopped before the import finished. Insert the card again to import it."
    }
    return {
      kind: "bad",
      key: `bad:${bad.map((m) => m.import?.id || m.device).join(",")}`,
      tone: "bad",
      safe: false,
      headline,
      detail,
      items: items([...bad, ...waiting, ...good]),
      strangers,
      inUse,
    }
  }
  if (waiting.length > 0) {
    return {
      kind: "waiting",
      key: `waiting:${waiting.map((m) => m.device).join(",")}`,
      tone: "wait",
      safe: false,
      headline: `Do not remove ${names(waiting)} yet`,
      detail: "The card was detected, but its import has not started.",
      items: items([...waiting, ...good]),
      strangers,
      inUse,
    }
  }
  if (good.length > 0) {
    const results = good.map((m) => m.import?.result)
    const allDup = results.every((r) => r === "already_imported")
    const allNew = results.every((r) => r === "verified")
    const lead = allDup ? "Already imported. " : allNew ? "Verified. " : ""
    const parts: string[] = []
    if (!allDup) parts.push("Every selected file was copied and checked against the card.")
    if (results.includes("already_imported")) {
      parts.push("An imported card was recognised by its file names, sizes and times. Its content was not compared again.")
    }
    return {
      kind: "safe",
      key: `done:${good.map((m) => m.import?.id ?? m.device).join(",")}`,
      tone: "safe",
      safe: true,
      headline: `${lead}Safe to remove ${names(good)}.`,
      detail: parts.join(" "),
      items: items(good),
      strangers,
      inUse,
    }
  }
  return {
    kind: "idle",
    key: `idle:${strangers.map((m) => m.device).join(",")}:${inUse.map((m) => m.device).join(",")}`,
    tone: "idle",
    safe: false,
    headline: "Waiting for a card",
    detail: strangers.length ? `${names(strangers)} is not on the allow-list, so it is not imported.` : "No import is running.",
    items: [],
    strangers,
    inUse,
  }
}
