import { describe, expect, it } from "vitest"
import { detailHref, listHref, parseHash } from "@/lib/router"

describe("router", () => {
  it("defaults to status", () => {
    expect(parseHash("").name).toBe("status")
    expect(parseHash("#/nope").name).toBe("status")
  })
  it("reads a view, an id and a query", () => {
    const r = parseHash("#/history/a%2Fb?result=failed&page=2")
    expect(r.name).toBe("history")
    expect(r.id).toBe("a/b")
    expect(r.query.get("result")).toBe("failed")
    expect(r.query.get("page")).toBe("2")
  })
  it("survives a broken escape", () => {
    expect(parseHash("#/history/%E0%A4%A").id).toBe("%E0%A4%A")
  })
  it("builds links", () => {
    expect(listHref("history", { result: "failed", page: 1 })).toBe("#/history?result=failed&page=1")
    expect(listHref("history", { result: "", page: undefined })).toBe("#/history")
    expect(detailHref("history", "a/b")).toBe("#/history/a%2Fb")
  })
})
