import { act, cleanup, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { stopStatus } from "@/lib/status-store"
import { controlledFetch, verifiedStatus } from "@/test-helpers"
import App from "@/App"

let f: ReturnType<typeof controlledFetch>

async function signedIn() {
  render(<App />)
  await act(async () => {
    f.pending().find((c) => c.path === "/session")?.answer(200, { setup_required: false, authenticated: true })
  })
  await act(async () => {
    f.pending().find((c) => c.path === "/status")?.answer(200, verifiedStatus)
  })
  await screen.findByRole("button", { name: "Sign out" })
}

beforeEach(() => {
  f = controlledFetch()
})

afterEach(() => {
  cleanup()
  stopStatus()
  vi.unstubAllGlobals()
})

describe("sign out", () => {
  it("stays signed in and says so when the service cannot be reached", async () => {
    const user = userEvent.setup()
    await signedIn()
    await user.click(screen.getByRole("button", { name: "Sign out" }))
    await act(async () => {
      f.pending().find((c) => c.path === "/logout")?.answer(500, { error: "Internal error." })
    })
    expect(await screen.findByText("Could not sign out. Try again.")).toBeTruthy()
    expect(screen.queryByLabelText("Password")).toBeNull()
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy()
  })

  it("takes the message away when the person goes to another page", async () => {
    const user = userEvent.setup()
    await signedIn()
    await user.click(screen.getByRole("button", { name: "Sign out" }))
    await act(async () => {
      f.pending().find((c) => c.path === "/logout")?.answer(500, { error: "Internal error." })
    })
    await screen.findByText("Could not sign out. Try again.")
    await act(async () => {
      location.hash = "#/devices"
      window.dispatchEvent(new HashChangeEvent("hashchange"))
    })
    await waitFor(() => expect(screen.queryByText("Could not sign out. Try again.")).toBeNull())
  })

  it("shows the login after a successful sign out", async () => {
    const user = userEvent.setup()
    await signedIn()
    await user.click(screen.getByRole("button", { name: "Sign out" }))
    await act(async () => {
      f.pending().find((c) => c.path === "/logout")?.answer(200, { ok: true })
    })
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull())
  })

  it("shows the login when the session is already gone (401)", async () => {
    const user = userEvent.setup()
    await signedIn()
    await user.click(screen.getByRole("button", { name: "Sign out" }))
    await act(async () => {
      f.pending().find((c) => c.path === "/logout")?.answer(401, { error: "Login required." })
    })
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull())
    expect(screen.queryByText("Could not sign out. Try again.")).toBeNull()
  })
})
