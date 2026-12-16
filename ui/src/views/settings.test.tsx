import { act, cleanup, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { sessionEnded } from "@/lib/draft-stash"
import { controlledFetch, type Call } from "@/test-helpers"
import { SettingsView } from "@/views/settings"

const config = () => ({
  schema: 1,
  source: { allow: [{ path: "/dev/mmcblk*" }], subfolders: [], include: [], exclude: [] },
  target: { root: "/target", template: "{date}_{label}_{seq}", date_format: "%Y-%m-%d", reserve_gb: 50, owner: null },
  verify: { algorithm: "xxh64", dedup_media: true, dedup_files: false },
  queue: { parallel: 1 },
  notify: { progress_step_pct: 25, channels: [] },
  hooks: { on_state: null },
  ui: { enabled: true, port: 8080 },
  log_level: "info",
})

const payload = (revision = "r1", extra: Record<string, unknown> = {}) => ({
  config: { ...config(), ...extra },
  revision,
  restart_required: false,
  restart_for: [],
})

let f: ReturnType<typeof controlledFetch>

async function open(revision = "r1", extra: Record<string, unknown> = {}) {
  const view = render(<SettingsView />)
  await waitFor(() => expect(f.pending().some((c) => c.path === "/settings")).toBe(true))
  await act(async () => {
    f.pending().find((c) => c.path === "/settings")?.answer(200, payload(revision, extra))
  })
  await screen.findByLabelText("Owner of the finished folder")
  return view
}

const call = (method: string, path: string): Call | undefined => f.pending().find((c) => c.method === method && c.path === path)

beforeEach(() => {
  f = controlledFetch()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("the password form", () => {
  it("is not inside the settings form", async () => {
    const { container } = await open()
    expect(container.querySelectorAll("form form")).toHaveLength(0)
    expect(container.querySelectorAll("form")).toHaveLength(2)
    // The password fields belong to their own form, and so does the button.
    const button = screen.getByRole("button", { name: "Change password" })
    expect(button.closest("form")?.id).not.toBe("settings-form")
    expect(screen.getByLabelText("Current password").closest("form")).toBe(button.closest("form"))
  })

  it("sends the new password and does not touch the settings", async () => {
    const user = userEvent.setup()
    await open()
    await user.type(screen.getByLabelText("Current password"), "old password")
    await user.type(screen.getByLabelText("New password"), "new password 1")
    await user.type(screen.getByLabelText("Repeat the new password"), "new password 1")
    await user.click(screen.getByRole("button", { name: "Change password" }))
    const post = call("POST", "/password")
    expect(post?.body).toEqual({ current: "old password", new: "new password 1" })
    expect(f.calls.some((c) => c.method === "PUT")).toBe(false)
    await act(async () => post?.answer(200, { ok: true }))
    expect(await screen.findByText(/Password changed/)).toBeTruthy()
  })

  it("saves the settings with the button of the bar, which is outside the settings form", async () => {
    const user = userEvent.setup()
    await open()
    await user.clear(screen.getByLabelText("Free space to keep (GB)"))
    await user.type(screen.getByLabelText("Free space to keep (GB)"), "7")
    await user.click(screen.getByRole("button", { name: "Save settings" }))
    const put = call("PUT", "/settings")
    expect(put?.body).toMatchObject({ revision: "r1" })
    expect((put?.body as { config: { target: { reserve_gb: number } } }).config.target.reserve_gb).toBe(7)
  })
})

describe("focus after a refused save", () => {
  it("goes to the first invalid field once, and typing in a field keeps focus there", async () => {
    const user = userEvent.setup()
    await open()
    await user.type(screen.getByLabelText("Owner of the finished folder"), "bob")
    await user.clear(screen.getByLabelText("Web interface port"))
    await user.type(screen.getByLabelText("Web interface port"), "99999")
    await user.click(screen.getByRole("button", { name: "Save settings" }))
    await act(async () => {
      call("PUT", "/settings")?.answer(422, { error: "The settings are not valid.", errors: { "target.owner": "Use numbers.", "ui.port": "Too big." } })
    })
    const owner = screen.getByLabelText("Owner of the finished folder")
    await waitFor(() => expect(document.activeElement).toBe(owner))
    // The person selects the field and types a new value. Every character must land in this field.
    await user.tripleClick(owner)
    await user.keyboard("1000:1000")
    expect((owner as HTMLInputElement).value).toBe("1000:1000")
    expect(document.activeElement).toBe(owner)
    expect((screen.getByLabelText("Web interface port") as HTMLInputElement).value).toBe("99999")
  })

  it("with one error, typing does not jump to the summary", async () => {
    const user = userEvent.setup()
    await open()
    await user.type(screen.getByLabelText("Command on state change"), "x")
    await user.click(screen.getByRole("button", { name: "Save settings" }))
    await act(async () => {
      call("PUT", "/settings")?.answer(422, { error: "The settings are not valid.", errors: { "hooks.on_state": "Nope." } })
    })
    const field = screen.getByLabelText("Command on state change")
    await waitFor(() => expect(document.activeElement).toBe(field))
    await user.keyboard("abc")
    expect((field as HTMLInputElement).value).toBe("xabc")
    expect(document.activeElement).toBe(field)
  })
})

describe("while a save runs", () => {
  it("the groups are inert, so nothing typed is lost when the answer comes", async () => {
    const user = userEvent.setup()
    await open()
    await user.type(screen.getByLabelText("Command on state change"), "a")
    await user.click(screen.getByRole("button", { name: "Save settings" }))
    // The groups are inert: the browser lets no focus, click or key reach a field, a checkbox or a button in them.
    expect(screen.getByLabelText("Command on state change").closest("[inert]")).not.toBeNull()
    expect(screen.getByRole("checkbox", { name: "Skip a card that was already imported" }).closest("[inert]")).not.toBeNull()
    expect(screen.getByRole("combobox", { name: "Checksum" }).closest("[inert]")).not.toBeNull()
    await act(async () => {
      call("PUT", "/settings")?.answer(200, payload("r2", { hooks: { on_state: "a" } }))
    })
    const field = screen.getByLabelText("Command on state change") as HTMLInputElement
    expect(field.closest("[inert]")).toBeNull()
    expect(field.value).toBe("a")
    expect(screen.getByText("All changes saved")).toBeTruthy()
  })
})

describe("settings changed elsewhere", () => {
  it("keeps the edits, says what happened, and loads the stored settings only when asked", async () => {
    const user = userEvent.setup()
    await open("r1")
    await user.type(screen.getByLabelText("Command on state change"), "mine")
    await user.click(screen.getByRole("button", { name: "Save settings" }))
    await act(async () => {
      call("PUT", "/settings")?.answer(409, { error: "The settings were changed since this page loaded them. Nothing was saved." })
    })
    expect(await screen.findByText(/were changed since this page loaded them/)).toBeTruthy()
    expect((screen.getByLabelText("Command on state change") as HTMLInputElement).value).toBe("mine")
    expect(screen.getByText("Unsaved changes")).toBeTruthy()

    await user.click(screen.getByRole("button", { name: "Load the current settings" }))
    await act(async () => {
      call("GET", "/settings")?.answer(200, payload("r2", { hooks: { on_state: "other" } }))
    })
    await waitFor(() => expect((screen.getByLabelText("Command on state change") as HTMLInputElement).value).toBe("other"))
    expect(screen.getByText("All changes saved")).toBeTruthy()
    // The next save carries the new revision.
    await user.type(screen.getByLabelText("Command on state change"), "!")
    await user.click(screen.getByRole("button", { name: "Save settings" }))
    expect(call("PUT", "/settings")?.body).toMatchObject({ revision: "r2" })
  })
})

describe("a session that ends under the form", () => {
  it("keeps the unsaved changes for the next sign in", async () => {
    const user = userEvent.setup()
    const first = await open("r1")
    await user.type(screen.getByLabelText("Command on state change"), "kept")
    // The service answers 401: the app marks the session as ended and shows the login, which unmounts the form.
    sessionEnded()
    first.unmount()

    await open("r1")
    expect((screen.getByLabelText("Command on state change") as HTMLInputElement).value).toBe("kept")
    expect(screen.getByText("Unsaved changes")).toBeTruthy()
    expect(screen.getByText(/kept while you signed in again/)).toBeTruthy()
  })

  it("forgets them when the person left the page on purpose", async () => {
    const user = userEvent.setup()
    const first = await open("r1")
    await user.type(screen.getByLabelText("Command on state change"), "dropped")
    first.unmount()

    await open("r1")
    expect((screen.getByLabelText("Command on state change") as HTMLInputElement).value).toBe("")
    expect(screen.getByText("All changes saved")).toBeTruthy()
  })
})
