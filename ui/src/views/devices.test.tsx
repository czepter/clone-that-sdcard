import { act, cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { controlledFetch } from "@/test-helpers"
import { DevicesView } from "@/views/devices"

const device = (name: string, bus: string, serial: string | null, rule: Record<string, string>) => ({
  name,
  path: `/dev/${name}`,
  size: 64_000_000_000,
  bus,
  removable: true,
  serial,
  allowed: false,
  rule,
  in_use_by_import: false,
  partitions: [],
})

let f: ReturnType<typeof controlledFetch>
beforeEach(() => {
  f = controlledFetch()
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

async function show(items: unknown[]) {
  render(<DevicesView />)
  await act(async () => {
    f.pending().find((c) => c.path === "/devices")?.answer(200, { items })
  })
}

describe("the rule that the button names", () => {
  it("names the path, not the card's serial, for a built-in card slot", async () => {
    await show([device("mmcblk0", "mmc", "0x4f2a91c3", { path: "/dev/mmcblk0" })])
    expect(screen.getByText(/Matches path \/dev\/mmcblk0, so every card put into this device is imported/)).toBeTruthy()
    expect(screen.queryByText(/Matches serial/)).toBeNull()
  })

  it("names the serial of a reader that has one", async () => {
    await show([device("sdb", "usb", "SN1", { serial: "SN1" })])
    expect(screen.getByText("Matches serial SN1")).toBeTruthy()
  })
})
