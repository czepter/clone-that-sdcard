import { describe, expect, it } from "vitest"
import { ago, bytes, duration, eta, percent, serviceNow, when } from "@/lib/format"

describe("format", () => {
  it("bytes use decimal units", () => {
    expect(bytes(0)).toBe("0 B")
    expect(bytes(1500)).toBe("1.50 kB")
    expect(bytes(64_000_000_000)).toBe("64.0 GB")
    expect(bytes(null)).toBe("")
  })
  it("duration", () => {
    expect(duration(42)).toBe("42 s")
    expect(duration(120)).toBe("2 min")
    expect(duration(3725)).toBe("1 h 2 min")
  })
  it("eta", () => {
    expect(eta(null)).toBe("Estimating time left")
    expect(eta(4)).toBe("Less than 10 seconds left")
    expect(eta(47)).toBe("About 45 seconds left")
    expect(eta(600)).toBe("About 10 min left")
  })
  it("ago", () => {
    const now = Date.parse("2026-01-01T12:00:00Z")
    expect(ago("2026-01-01T11:59:50Z", now)).toBe("just now")
    expect(ago("2026-01-01T11:30:00Z", now)).toBe("30 min ago")
    expect(ago("2026-01-01T09:00:00Z", now)).toBe("3 h ago")
    expect(ago(null, now)).toBe("")
  })
  it("ago does not call a time in the future just now", () => {
    const now = Date.parse("2026-01-01T12:00:00Z")
    const later = "2026-01-01T15:00:00Z"
    expect(ago(later, now)).toBe(when(later))
    expect(ago("2026-01-01T12:00:02Z", now)).toBe("just now") // a few seconds of difference is not a skew
  })
  it("serviceNow is the clock of the service plus the time since its answer", () => {
    const answered = Date.parse("2026-01-01T12:00:00Z")
    expect(serviceNow("2026-01-01T09:00:00+00:00", answered, answered + 4000)).toBe(Date.parse("2026-01-01T09:00:04Z"))
    expect(serviceNow(null, answered, answered + 4000)).toBe(answered + 4000)
    expect(serviceNow("junk", answered, answered + 4000)).toBe(answered + 4000)
    expect(serviceNow("2026-01-01T09:00:00+00:00", null, 99)).toBe(99)
  })
  it("percent never leaves 0 to 100", () => {
    expect(percent(5, 0)).toBe(0)
    expect(percent(150, 100)).toBe(100)
    expect(percent(1, 3)).toBe(33)
  })
})
