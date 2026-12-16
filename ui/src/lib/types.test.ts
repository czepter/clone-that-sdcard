import { describe, expect, it } from "vitest"
import { deleteIn, getIn, setIn } from "@/lib/json"
import { decodeSettings, decodeStatus } from "@/lib/types"

describe("decodeStatus", () => {
  it("accepts a minimal status and treats a missing media list as empty", () => {
    const s = decodeStatus({ state: "idle", jobs: [], last: null })
    expect(s.media).toEqual([])
  })
  it("refuses shapes it cannot trust", () => {
    expect(() => decodeStatus({ jobs: "none" })).toThrow()
    expect(() => decodeStatus({ jobs: [], media: 7 })).toThrow()
    expect(() => decodeStatus(null)).toThrow()
    expect(() => decodeStatus({ jobs: [7] })).toThrow()
  })
  it("keeps an unknown result as a string", () => {
    const s = decodeStatus({ jobs: [], media: [{ device: "/dev/sdb", allowed: true, import: { id: "1", result: "teleported" } }] })
    expect(s.media[0]?.import?.result).toBe("teleported")
  })
})

describe("decodeSettings", () => {
  it("requires the sections the form uses", () => {
    expect(() => decodeSettings({ config: {} })).toThrow()
  })
})

describe("json paths", () => {
  const base = { a: { b: [{ c: 1 }, { c: 2 }] }, k: "v" }
  it("reads and sets without touching the original", () => {
    expect(getIn(base, "a.b.1.c")).toBe(2)
    const next = setIn(base, "a.b.1.c", 5)
    expect(getIn(next, "a.b.1.c")).toBe(5)
    expect(getIn(base, "a.b.1.c")).toBe(2)
  })
  it("deletes a key", () => {
    const next = deleteIn({ r: [{ path: "x", bus: "usb" }] }, "r.0.path")
    expect(next).toEqual({ r: [{ bus: "usb" }] })
  })
})
