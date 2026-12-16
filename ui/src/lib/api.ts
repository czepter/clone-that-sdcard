import { isRecord } from "@/lib/json"

export class ApiError extends Error {
  readonly status: number
  readonly errors: Record<string, string> | null
  constructor(status: number, message: string, errors: Record<string, string> | null = null) {
    super(message)
    this.name = "ApiError"
    this.status = status
    this.errors = errors
  }
}

type UnauthorizedHandler = () => void
let onUnauthorized: UnauthorizedHandler = () => {}

export function setUnauthorizedHandler(fn: UnauthorizedHandler): void {
  onUnauthorized = fn
}

// Paths where a 401 is an answer, not a lost session.
const OWN_401 = new Set(["/login", "/setup", "/password", "/session"])

interface Options {
  timeout?: number
  // Aborts the request from outside, for example when a newer one replaces it.
  signal?: AbortSignal
}

function errorMap(v: unknown): Record<string, string> | null {
  if (!isRecord(v)) return null
  const out: Record<string, string> = {}
  for (const [k, t] of Object.entries(v)) if (typeof t === "string") out[k] = t
  return out
}

async function request(method: string, path: string, body: unknown, { timeout = 15000, signal }: Options): Promise<unknown> {
  const ctl = new AbortController()
  const timer = setTimeout(() => ctl.abort(), timeout)
  if (signal?.aborted) ctl.abort()
  else signal?.addEventListener("abort", () => ctl.abort(), { once: true })
  const init: RequestInit = { method, credentials: "same-origin", cache: "no-store", signal: ctl.signal }
  if (method !== "GET") {
    init.headers = { "Content-Type": "application/json" }
    init.body = JSON.stringify(body ?? {})
  }
  let res: Response
  let data: unknown
  try {
    res = await fetch("/api" + path, init)
    const text = await res.text()
    try {
      data = text ? JSON.parse(text) : null
    } catch {
      data = null
    }
  } catch {
    throw new ApiError(0, "Cannot reach the service.")
  } finally {
    clearTimeout(timer)
  }
  if (res.ok) return data
  if (res.status === 401 && !OWN_401.has(path)) onUnauthorized()
  const msg = isRecord(data) && typeof data.error === "string" ? data.error : `The service answered with status ${res.status}.`
  throw new ApiError(res.status, msg, isRecord(data) ? errorMap(data.errors) : null)
}

export async function get<T>(path: string, decode: (u: unknown) => T, opts: Options = {}): Promise<T> {
  return decode(await request("GET", path, undefined, opts))
}

export async function send<T>(
  method: "POST" | "PUT",
  path: string,
  body: unknown,
  decode: (u: unknown) => T,
  opts: Options = {},
): Promise<T> {
  return decode(await request(method, path, body, opts))
}

export async function sendOnly(method: "POST" | "PUT", path: string, body?: unknown, opts: Options = {}): Promise<void> {
  await request(method, path, body, opts)
}

export function message(e: unknown): string {
  return e instanceof Error ? e.message : "Something went wrong."
}
