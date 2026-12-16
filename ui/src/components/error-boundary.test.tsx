import { render, screen } from "@testing-library/react"
import { describe, expect, it, vi } from "vitest"
import { ErrorBoundary } from "@/components/error-boundary"

function Boom(): never {
  throw new Error("render failed")
}

describe("ErrorBoundary", () => {
  it("shows the page that says not to remove the card, and nothing stale", () => {
    vi.spyOn(console, "error").mockImplementation(() => {})
    render(
      <ErrorBoundary>
        <p>Safe to remove EOS_R5 (/dev/sdb).</p>
        <Boom />
      </ErrorBoundary>,
    )
    expect(screen.getByRole("heading", { name: "Do not remove the card" })).toBeTruthy()
    expect(screen.queryByText(/Safe to remove/)).toBeNull()
  })

  it("renders its children when nothing fails", () => {
    render(
      <ErrorBoundary>
        <p>fine</p>
      </ErrorBoundary>,
    )
    expect(screen.getByText("fine")).toBeTruthy()
  })
})

describe("ErrorBoundary and the tab title", () => {
  it("replaces a title that still says Safe to remove", () => {
    vi.spyOn(console, "error").mockImplementation(() => {})
    document.title = "Verified. Safe to remove EOS_R5 (/dev/sdb). | Card ingest"
    render(
      <ErrorBoundary>
        <Boom />
      </ErrorBoundary>,
    )
    expect(document.title).toBe("Do not remove the card | Card ingest")
  })

  it("a failed view shows a message inside the page and leaves the title alone", () => {
    vi.spyOn(console, "error").mockImplementation(() => {})
    document.title = "Status | Card ingest"
    render(
      <main>
        <p>header stays</p>
        <ErrorBoundary scope="view">
          <Boom />
        </ErrorBoundary>
      </main>,
    )
    expect(screen.getByText("header stays")).toBeTruthy()
    expect(screen.getByText("This view could not be shown.")).toBeTruthy()
    expect(screen.queryByRole("heading", { name: "Do not remove the card" })).toBeNull()
    expect(document.title).toBe("Status | Card ingest")
  })
})
