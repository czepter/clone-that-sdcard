import { Component, type ErrorInfo, type ReactNode } from "react"

interface Props {
  children: ReactNode
  // "page" (default): the whole page failed, so it can say nothing about any card. "view": one view failed, for
  // example a script that could not be loaded; the rest of the page still works and keeps telling the truth.
  scope?: "page" | "view"
}

interface State {
  failed: boolean
}

// Catches any error while rendering. The page never shows a stale state after one: it says that
// nothing can be told and that the card stays where it is. It needs no component of the app.
export class ErrorBoundary extends Component<Props, State> {
  state: State = { failed: false }

  static getDerivedStateFromError(): State {
    return { failed: true }
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("render failed", error, info.componentStack)
    // The title may still say "Safe to remove" from before. A failed page cannot tell, so it says the opposite.
    if (this.props.scope !== "view") document.title = "Do not remove the card | Card ingest"
  }

  render() {
    if (!this.state.failed) return this.props.children
    if (this.props.scope === "view") {
      return (
        <div role="alert" className="flex flex-col items-start gap-3 rounded-lg border border-danger-fg/25 bg-danger-bg p-4 text-danger-fg">
          <p className="font-medium">This view could not be shown.</p>
          <p>The script for it did not load, for example because the service was updated or restarted. Reload the page to try again. The other views are not affected.</p>
          <button
            type="button"
            className="inline-flex h-11 items-center rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground"
            onClick={() => location.reload()}
          >
            Reload the page
          </button>
        </div>
      )
    }
    return (
      <main className="mx-auto flex min-h-svh max-w-md flex-col justify-center gap-4 p-6" role="alert">
        <h1 className="text-2xl font-semibold">Do not remove the card</h1>
        <p>
          This page failed and cannot tell whether an import is running or finished. The card may still be needed.
        </p>
        <p>Reload the page. If this message comes back, check that the service is running.</p>
        <div>
          <button
            type="button"
            className="inline-flex h-11 items-center rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground"
            onClick={() => location.reload()}
          >
            Reload the page
          </button>
        </div>
      </main>
    )
  }
}
