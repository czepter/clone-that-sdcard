import { describe, expect, it } from "vitest"
import { mapErrors } from "@/lib/errors"

describe("mapErrors", () => {
  const fields = new Set(["target.template", "source.include", "source.allow.0", "source.allow.0.path", "notify.channels.1.url"])

  it("maps an exact key to its field", () => {
    const m = mapErrors({ "target.template": "Unknown placeholder {x}." }, fields)
    expect(m.byField.get("target.template")).toBe("Unknown placeholder {x}.")
    expect(m.items).toEqual([{ key: "target.template", text: "Unknown placeholder {x}.", field: "target.template" }])
  })

  it("maps a list index to a line of the list field", () => {
    const m = mapErrors({ "source.include.2": "Bad glob." }, fields)
    expect(m.byField.get("source.include")).toBe("Line 3: Bad glob.")
  })

  it("collects several errors of one field", () => {
    const m = mapErrors({ "source.include.0": "A.", "source.include.3": "B." }, fields)
    expect(m.byField.get("source.include")).toBe("Line 1: A. Line 4: B.")
  })

  it("falls back to the nearest parent", () => {
    const m = mapErrors({ "source.allow.0.bus": "Unknown bus." }, fields)
    expect(m.byField.get("source.allow.0")).toBe("bus: Unknown bus.")
  })

  it("keeps keys with no field apart", () => {
    const m = mapErrors({ "ui.port": "Out of range." }, fields)
    expect(m.unmatched).toEqual([{ key: "ui.port", text: "Out of range." }])
    expect(m.byField.size).toBe(0)
  })
})
