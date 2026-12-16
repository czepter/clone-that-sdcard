import { render, screen } from "@testing-library/react"
import { beforeEach, describe, expect, it, vi } from "vitest"
import type { StatusSnapshot } from "@/lib/status-store"
import type { Status } from "@/lib/types"
import { STALE_MS } from "@/lib/verdict"
import { record, verifiedStatus } from "@/test-helpers"

let snapshot: StatusSnapshot
vi.mock("@/lib/status-store", () => ({
  useStatus: () => snapshot,
  refreshStatus: () => {},
}))

const { StatusView } = await import("@/views/status")

const NOW = 5_000_000

const status: Status = verifiedStatus

beforeEach(() => {
  snapshot = { conn: "ok", status, receivedAt: NOW, now: NOW }
})

describe("StatusView never shows the green state when it cannot know", () => {
  it("shows it for a fresh verified card", () => {
    render(<StatusView />)
    expect(screen.getByText(/Safe to remove EOS_R5/)).toBeTruthy()
  })

  it("not while loading", () => {
    snapshot = { conn: "loading", status: null, receivedAt: null, now: NOW }
    render(<StatusView />)
    expect(screen.queryByText(/Safe to remove/)).toBeNull()
    expect(screen.getByText("Connecting to the service")).toBeTruthy()
  })

  it("not while the connection is lost", () => {
    snapshot = { conn: "lost", status, receivedAt: NOW - 10_000, now: NOW }
    render(<StatusView />)
    expect(screen.queryByText(/Safe to remove/)).toBeNull()
    expect(screen.getByText("Connection lost. Do not remove the card.")).toBeTruthy()
  })

  it("not when the answer is stale", () => {
    snapshot = { conn: "ok", status, receivedAt: NOW - STALE_MS - 1, now: NOW }
    render(<StatusView />)
    expect(screen.queryByText(/Safe to remove/)).toBeNull()
  })

  it("not while a job runs", () => {
    const job = { id: "j", state: "copying", device: "/dev/sdb", label: null, serial: null, files_total: 1, files_done: 0, bytes_total: 1, bytes_done: 0, bytes_verified: 0, eta_seconds: null, started_at: null }
    snapshot = { conn: "ok", status: { ...status, jobs: [job] }, receivedAt: NOW, now: NOW }
    render(<StatusView />)
    expect(screen.queryByText(/Safe to remove/)).toBeNull()
    expect(screen.getByText("Do not remove the card")).toBeTruthy()
  })

  it("not when the service's device scan is stuck", () => {
    snapshot = { conn: "ok", status: { ...status, scan_age_s: 30 }, receivedAt: NOW, now: NOW }
    render(<StatusView />)
    expect(screen.queryByText(/Safe to remove/)).toBeNull()
    expect(screen.getByText("The service cannot check the readers. Do not remove the card.")).toBeTruthy()
  })

  it("keeps the safe verdict out of the tab title", () => {
    render(<StatusView />)
    expect(screen.getByText(/Safe to remove EOS_R5/)).toBeTruthy()
    expect(document.title).toBe("Status | Card ingest")
  })
})

describe("the age of an import is measured on the clock of the NAS", () => {
  const finished = "2026-12-16T07:00:00+00:00"
  const done = { ...record, finished_at: finished }
  const withClocks = (nasNow: string, phoneNow: number): StatusSnapshot => ({
    conn: "ok",
    status: { ...status, now: nasNow, media: [{ ...status.media[0]!, import: done }], last: done },
    receivedAt: phoneNow,
    now: phoneNow,
  })

  it("says just now when the import ended a moment before the answer, whatever the phone's clock says", () => {
    // The phone is 3 hours behind or ahead of the NAS.
    snapshot = withClocks("2026-12-16T07:00:20+00:00", Date.parse("2026-12-16T04:00:00Z"))
    render(<StatusView />)
    expect(screen.getByText(/Verified just now/)).toBeTruthy()
  })

  it("says how long ago it was, not just now, when the NAS clock is hours ahead of the phone", () => {
    // The NAS answers at 10:00 and the import ended at 07:00. A phone at 07:00 would call that "just now".
    snapshot = withClocks("2026-12-16T10:00:00+00:00", Date.parse("2026-12-16T07:00:00Z"))
    render(<StatusView />)
    expect(screen.getByText(/Verified 3 h ago/)).toBeTruthy()
  })
})
