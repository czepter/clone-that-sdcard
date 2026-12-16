// Shared by the tests: a fetch that the test controls, and records the interface accepts.
import { vi } from "vitest"
import type { ImportRecord, Medium, Status } from "@/lib/types"

export const record: ImportRecord = {
  id: "a",
  state: "done",
  started_at: null,
  finished_at: null,
  device: "/dev/sdb",
  label: "EOS_R5",
  serial: null,
  camera: null,
  fs_type: null,
  files: 3,
  bytes: 10,
  duration_s: 1,
  result: "verified",
  target_path: null,
  incomplete_path: null,
  error: null,
  warnings: [],
  excluded: 0,
}

export const medium: Medium = { device: "/dev/sdb", label: "EOS_R5", serial: null, allowed: true, in_use: false, import: record, error: null }

export const verifiedStatus: Status = {
  state: "idle",
  jobs: [],
  last: record,
  media: [medium],
  config_error: null,
  scan_age_s: 1,
  now: null,
}

export interface Call {
  method: string
  path: string
  body: unknown
  signal: AbortSignal | undefined
  answer: (status: number, body: unknown) => void
}

// Replaces fetch. Every call is recorded and waits until the test answers it with call.answer(). A call
// whose signal is aborted fails like a real fetch does.
export function controlledFetch(): { calls: Call[]; pending: () => Call[] } {
  const calls: Call[] = []
  const done = new Set<Call>()
  vi.stubGlobal(
    "fetch",
    (url: string, init?: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const call: Call = {
          method: init?.method ?? "GET",
          path: url.replace(/^\/api/, ""),
          body: typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined,
          signal: init?.signal ?? undefined,
          answer: (status, body) => {
            done.add(call)
            resolve({ ok: status >= 200 && status < 300, status, text: () => Promise.resolve(JSON.stringify(body)) } as Response)
          },
        }
        calls.push(call)
        init?.signal?.addEventListener("abort", () => {
          done.add(call)
          reject(new DOMException("aborted", "AbortError"))
        })
      }),
  )
  return { calls, pending: () => calls.filter((c) => !done.has(c)) }
}
