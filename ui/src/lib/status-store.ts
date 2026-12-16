// Polls /api/status for every view. Any failed request counts as a lost connection at once; an answer
// older than STALE_MS counts as lost too (the verdict checks that from `receivedAt` and `now`).
//
// `receivedAt` is the time the request was sent, not the time the answer was read. A laptop that sleeps between
// the two would otherwise give an hour-old answer a fresh time. Such an answer is dropped, and the page asks again.
import { useSyncExternalStore } from "react"
import { ApiError, get } from "@/lib/api"
import { decodeStatus, type Status } from "@/lib/types"
import { STALE_MS, type Conn } from "@/lib/verdict"

export interface StatusSnapshot {
  conn: Conn
  status: Status | null
  receivedAt: number | null
  now: number
}

let snapshot: StatusSnapshot = { conn: "loading", status: null, receivedAt: null, now: Date.now() }
const listeners = new Set<() => void>()
let timer: ReturnType<typeof setTimeout> | undefined
let watchdog: ReturnType<typeof setInterval> | undefined
let running = false

interface Pending {
  ctl: AbortController
  sentAt: number
}
// The request that is on its way. Only its answer counts; one that was replaced is ignored.
let pending: Pending | null = null

function publish(patch: Partial<StatusSnapshot>): void {
  snapshot = { ...snapshot, ...patch, now: Date.now() }
  for (const fn of listeners) fn()
}

function nextDelay(): number {
  if (snapshot.conn !== "ok") return 2000
  return (snapshot.status?.jobs.length ?? 0) > 0 ? 1000 : 5000
}

function schedule(delay: number): void {
  clearTimeout(timer)
  if (running) timer = setTimeout(() => void poll(), delay)
}

async function poll(): Promise<void> {
  clearTimeout(timer)
  if (!running || pending) return
  const mine: Pending = { ctl: new AbortController(), sentAt: Date.now() }
  pending = mine
  try {
    const status = await get("/status", decodeStatus, { timeout: 4000, signal: mine.ctl.signal })
    if (pending !== mine) return // replaced while it was on its way
    pending = null
    if (Date.now() - mine.sentAt > STALE_MS) {
      // The page was frozen between the request and its answer (a sleeping laptop), so the answer says
      // nothing about now. Ask again at once.
      publish({ conn: "lost" })
      return void poll()
    }
    publish({ conn: "ok", status, receivedAt: mine.sentAt })
  } catch (e) {
    if (pending !== mine) return
    pending = null
    // A 401 sends the user to the login. That is not a lost connection.
    if (e instanceof ApiError && e.status === 401) return
    publish({ conn: "lost" })
  }
  schedule(nextDelay())
}

// Drops the request that is on its way and asks again, so that a request that went out before a pause cannot
// hold up the next one.
function restart(): void {
  pending?.ctl.abort()
  pending = null
  void poll()
}

function onVisible(): void {
  if (document.visibilityState === "visible" && running) restart()
}

export function startStatus(): void {
  if (running) return
  running = true
  snapshot = { conn: "loading", status: null, receivedAt: null, now: Date.now() }
  document.addEventListener("visibilitychange", onVisible)
  watchdog = setInterval(() => {
    const age = snapshot.receivedAt === null ? Infinity : Date.now() - snapshot.receivedAt
    if (pending && Date.now() - pending.sentAt > STALE_MS) {
      // The request has been out for longer than an answer may be old: the page was frozen or the network hangs.
      if (snapshot.conn === "ok") publish({ conn: "lost" })
      restart()
    } else if (snapshot.conn === "ok" && age > STALE_MS) {
      publish({ conn: "lost" })
      void poll()
    } else if (snapshot.conn === "ok") {
      publish({}) // lets "x min ago" and the freshness of a result age
    }
  }, 1000)
  void poll()
}

export function stopStatus(): void {
  running = false
  clearTimeout(timer)
  clearInterval(watchdog)
  pending?.ctl.abort()
  pending = null
  document.removeEventListener("visibilitychange", onVisible)
}

export function refreshStatus(): void {
  void poll()
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

export function useStatus(): StatusSnapshot {
  return useSyncExternalStore(subscribe, () => snapshot)
}
