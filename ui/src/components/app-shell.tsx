import { useEffect, useRef, type ReactNode } from "react"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Brand } from "@/components/brand"
import { cn } from "@/lib/utils"
import { useStatus } from "@/lib/status-store"
import { VIEWS, useRoute, type ViewName } from "@/lib/router"
import { verdict } from "@/lib/verdict"
import { VerdictAnnouncer } from "@/components/verdict-announcer"
import { LoadError } from "@/components/errors"

export const VIEW_LABEL: Record<ViewName, string> = {
  status: "Status",
  history: "History",
  settings: "Settings",
  devices: "Devices",
}

function StatusPill({ view }: { view: ViewName }) {
  const s = useStatus()
  const v = verdict(s)
  const show = (v.kind === "busy" || v.kind === "waiting" || v.kind === "lost" || v.kind === "stuck") && view !== "status"
  if (!show) return null
  return (
    <a href="#/status" className="rounded-4xl max-sm:order-last max-sm:basis-full">
      <Badge variant={v.tone === "bad" ? "danger" : "warning"} className="h-8 px-3 text-sm max-sm:h-11 max-sm:w-full max-sm:px-4">
        {v.kind === "lost" ? "Connection lost" : v.kind === "stuck" ? "Readers not checked. Do not remove the card" : "Importing. Do not remove the card"}
      </Badge>
    </a>
  )
}

export function AppShell({ onSignOut, signOutError, children }: { onSignOut: () => void; signOutError?: string | null; children: ReactNode }) {
  const route = useRoute()
  const first = useRef(true)
  useEffect(() => {
    // A route change moves focus to the content, like a page load would. The first render keeps focus where it is.
    if (first.current) {
      first.current = false
      return
    }
    document.getElementById("main")?.focus({ preventScroll: true })
    window.scrollTo(0, 0)
  }, [route.name, route.id])

  return (
    <div className="min-h-svh">
      <VerdictAnnouncer />
      <a
        href="#main"
        className="sr-only z-50 rounded-md bg-primary px-3 py-2 text-primary-foreground focus:not-sr-only focus:fixed focus:top-2 focus:left-2"
        onClick={(e) => {
          e.preventDefault()
          document.getElementById("main")?.focus()
        }}
      >
        Skip to content
      </a>
      <header className="border-b bg-background">
        <div className="mx-auto max-w-5xl px-4">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2">
            <a href="#/status" className="flex min-h-11 items-center rounded-md">
              <Brand />
            </a>
            <StatusPill view={route.name} />
            <Button variant="ghost" className="ml-auto" onClick={onSignOut}>
              Sign out
            </Button>
          </div>
          <nav aria-label="Main" className="-mx-2 flex gap-1 overflow-x-auto">
            {VIEWS.map((name) => (
              <a
                key={name}
                href={`#/${name}`}
                aria-current={route.name === name ? "page" : undefined}
                className={cn(
                  "flex min-h-11 items-center border-b-2 border-transparent px-3 text-sm font-medium text-muted-foreground hover:text-foreground aria-[current=page]:border-foreground aria-[current=page]:text-foreground",
                )}
              >
                {VIEW_LABEL[name]}
              </a>
            ))}
          </nav>
        </div>
      </header>
      <main id="main" tabIndex={-1} className="mx-auto max-w-5xl px-4 py-6 outline-none">
        {signOutError ? (
          <div className="mb-4">
            <LoadError message={signOutError} />
          </div>
        ) : null}
        {children}
      </main>
    </div>
  )
}
