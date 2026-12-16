// A small hash router. Routes look like #/history/<id>?result=failed. A view that has unsaved work
// registers a guard; a navigation the guard refuses is undone.
import { useSyncExternalStore } from "react"

export const VIEWS = ["status", "history", "settings", "devices"] as const
export type ViewName = (typeof VIEWS)[number]

export interface Route {
  name: ViewName
  id: string | null
  query: URLSearchParams
  hash: string
}

function isView(v: string | undefined): v is ViewName {
  return VIEWS.some((n) => n === v)
}

export function parseHash(hash: string): Route {
  const raw = hash.startsWith("#") ? hash.slice(1) : hash
  const [path = "", q = ""] = (raw || "/status").split("?")
  const parts = path.split("/").filter(Boolean)
  const first = parts[0]
  const name: ViewName = isView(first) ? first : "status"
  let id: string | null = null
  const second = parts[1]
  if (second) {
    try {
      id = decodeURIComponent(second)
    } catch {
      id = second
    }
  }
  return { name, id, query: new URLSearchParams(q), hash }
}

type Guard = () => Promise<boolean>

let guard: Guard | null = null
let route: Route = parseHash(location.hash)
let checking = false
const listeners = new Set<() => void>()

export function setNavigationGuard(fn: Guard | null): void {
  guard = fn
}

export function hasNavigationGuard(): boolean {
  return guard !== null
}

// Runs the guard of the current view. True means the caller may leave.
export async function mayLeave(): Promise<boolean> {
  return guard ? guard() : true
}

async function onHashChange(): Promise<void> {
  if (checking || location.hash === route.hash) return
  checking = true
  try {
    const target = location.hash
    if (guard && !(await guard())) {
      history.replaceState(null, "", route.hash || "#/status")
      return
    }
    route = parseHash(target)
    for (const fn of listeners) fn()
  } finally {
    checking = false
  }
}

if (typeof window !== "undefined") window.addEventListener("hashchange", () => void onHashChange())

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

export function useRoute(): Route {
  return useSyncExternalStore(subscribe, () => route)
}

export function listHref(view: ViewName, params: Record<string, string | number | undefined> = {}): string {
  const q = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== "") q.set(k, String(v))
  const s = q.toString()
  return `#/${view}${s ? "?" + s : ""}`
}

export function detailHref(view: ViewName, id: string): string {
  return `#/${view}/${encodeURIComponent(id)}`
}
