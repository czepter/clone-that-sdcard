import { act, cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { ANNOUNCE_MS, announce, clearAnnouncement } from "@/lib/announce"
import type { StatusSnapshot } from "@/lib/status-store"
import type { Status } from "@/lib/types"
import { medium, record, verifiedStatus } from "@/test-helpers"

let snapshot: StatusSnapshot
vi.mock("@/lib/status-store", () => ({
  useStatus: () => snapshot,
}))

const { LiveRegion } = await import("@/components/live-region")
const { VerdictAnnouncer } = await import("@/components/verdict-announcer")

const NOW = 1_000_000
const busy: Status = {
  ...verifiedStatus,
  jobs: [{ id: "j", state: "copying", device: "/dev/sdc", label: null, serial: null, files_total: 1, files_done: 0, bytes_total: 1, bytes_done: 0, bytes_verified: 0, eta_seconds: null, started_at: null }],
  media: [{ ...medium, device: "/dev/sdc", import: { ...record, id: "j", result: null } }],
}

function Page() {
  return (
    <>
      <LiveRegion />
      <VerdictAnnouncer />
    </>
  )
}

function show(status: Status | null, conn: StatusSnapshot["conn"] = "ok") {
  snapshot = { conn, status, receivedAt: NOW, now: NOW }
}

const live = () => screen.getByRole("status").textContent

beforeEach(() => {
  vi.useFakeTimers()
  show(busy)
})

afterEach(() => {
  clearAnnouncement()
  cleanup()
  vi.useRealTimers()
})

describe("announcements", () => {
  it("a sentence is removed again after a few seconds", async () => {
    render(<LiveRegion />)
    act(() => announce("Settings saved."))
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100)
    })
    expect(live()).toBe("Settings saved.")
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ANNOUNCE_MS + 100)
    })
    expect(live()).toBe("")
  })

  it("says Safe to remove, and no longer says it once the next card is being copied", async () => {
    const { rerender } = render(<Page />)
    show(verifiedStatus)
    rerender(<Page />)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100)
    })
    expect(live()).toMatch(/Safe to remove EOS_R5/)

    // A new import starts a second later: the old sentence must be gone, and the new one says to wait.
    show(busy)
    rerender(<Page />)
    expect(live()).toBe("")
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100)
    })
    expect(live()).toMatch(/Do not remove the card/)
    expect(live()).not.toMatch(/Safe to remove/)
  })

  it("does not keep Safe to remove after the session ends", async () => {
    const { rerender, unmount } = render(<Page />)
    show(verifiedStatus)
    rerender(<Page />)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100)
    })
    expect(live()).toMatch(/Safe to remove/)
    // The shell goes away at the end of the session; the region (in the page root) stays.
    rerender(<LiveRegion />)
    expect(live()).toBe("")
    unmount()
  })

  it("says Connection lost on any view", async () => {
    const { rerender } = render(<Page />)
    show(verifiedStatus, "lost")
    rerender(<Page />)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100)
    })
    expect(live()).toMatch(/Connection lost. Do not remove the card/)
  })
})
