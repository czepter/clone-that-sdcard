import { act, renderHook } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { controlledFetch, verifiedStatus } from "@/test-helpers"
import { startStatus, stopStatus, useStatus } from "@/lib/status-store"
import { STALE_MS, verdict } from "@/lib/verdict"

const HOUR = 3_600_000

beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-16T10:00:00Z") })
})

afterEach(() => {
  stopStatus()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function view() {
  return renderHook(() => verdict(useStatus()))
}

describe("the status poll", () => {
  it("an answer that was in flight when the laptop slept does not count as fresh", async () => {
    const f = controlledFetch()
    const { result } = view()
    act(() => startStatus())
    expect(f.pending()).toHaveLength(1)

    // The request goes out, the laptop sleeps for an hour, and the old answer is handled after the wake-up.
    vi.setSystemTime(Date.now() + HOUR)
    await act(async () => {
      f.calls[0]?.answer(200, verifiedStatus)
    })
    expect(result.current.safe).toBe(false)
    // The page asked again at once, and while that one is unanswered it never shows the old answer as safe.
    expect(f.calls).toHaveLength(2)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(STALE_MS + 1000)
    })
    expect(result.current.safe).toBe(false)
    expect(result.current.kind).toBe("lost")
  })

  it("an answer that arrives in time is fresh, and its age is that of the request", async () => {
    const f = controlledFetch()
    const { result } = view()
    act(() => startStatus())
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000)
      f.calls[0]?.answer(200, verifiedStatus)
    })
    expect(result.current.safe).toBe(true)
    // The answer took 3 s, so it is 3 s old already: it is stale 3 s sooner than if it had been stamped on arrival.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(STALE_MS - 3000 + 1500)
    })
    expect(result.current.safe).toBe(false)
  })

  it("a request that went out before the tab was hidden is replaced when it becomes visible again", async () => {
    const f = controlledFetch()
    view()
    act(() => startStatus())
    const first = f.calls[0]
    expect(first).toBeDefined()
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"))
    })
    expect(first?.signal?.aborted).toBe(true)
    expect(f.calls).toHaveLength(2)
    expect(f.pending()).toHaveLength(1)
  })
})
