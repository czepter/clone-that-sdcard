import { Suspense, lazy, useCallback, useEffect, useState } from "react"
import { ApiError, get, sendOnly, setUnauthorizedHandler } from "@/lib/api"
import { sessionEnded } from "@/lib/draft-stash"
import { mayLeave, useRoute } from "@/lib/router"
import { startStatus, stopStatus } from "@/lib/status-store"
import { decodeSession } from "@/lib/types"
import { AppShell } from "@/components/app-shell"
import { ErrorBoundary } from "@/components/error-boundary"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"
import { Spinner } from "@/components/ui/spinner"
import { LoginScreen, SetupScreen } from "@/views/auth"
import { DevicesView } from "@/views/devices"
import { HistoryView } from "@/views/history"
import { StatusView } from "@/views/status"
import { Skeleton } from "@/components/ui/skeleton"

// The settings form is the largest view and the one least used, and it is the only user of the select.
// It loads on first visit, so the status page, which the person at the NAS needs fast, carries less code.
// The file name has a hash, so the browser keeps it for good.
const SettingsView = lazy(() => import("@/views/settings").then((m) => ({ default: m.SettingsView })))

type Phase = "boot" | "unreachable" | "setup" | "login" | "app"

function Unreachable({ onRetry }: { onRetry: () => void }) {
  useEffect(() => {
    document.title = "Connection lost | Card ingest"
  }, [])
  return (
    <main id="main" className="grid min-h-svh place-items-center p-4">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <CardTitle>
            <h1 className="text-xl">Cannot reach the service</h1>
          </CardTitle>
          <CardDescription>Check that the container is running. Do not remove a card until you know its state.</CardDescription>
        </CardHeader>
        <CardContent />
        <CardFooter className="border-t-0 bg-transparent pt-0">
          <Button onClick={onRetry}>Try again</Button>
        </CardFooter>
      </Card>
    </main>
  )
}

function Views() {
  const route = useRoute()
  switch (route.name) {
    case "status":
      return <StatusView />
    case "history":
      return <HistoryView route={route} />
    case "settings":
      return (
        <ErrorBoundary scope="view">
        <Suspense
          fallback={
            <div className="flex flex-col gap-4" role="status" aria-label="Loading">
              <Skeleton className="h-8 w-40" />
              <Skeleton className="h-64 w-full" />
            </div>
          }
        >
          <SettingsView />
        </Suspense>
        </ErrorBoundary>
      )
    case "devices":
      return <DevicesView />
  }
}

export default function App() {
  const [phase, setPhase] = useState<Phase>("boot")

  const [attempt, setAttempt] = useState(0)
  const boot = useCallback(() => {
    setPhase("boot")
    setAttempt((n) => n + 1)
  }, [])

  useEffect(() => {
    let live = true
    get("/session", decodeSession).then(
      (session) => {
        if (live) setPhase(session.setup_required ? "setup" : session.authenticated ? "app" : "login")
      },
      () => {
        if (live) setPhase("unreachable")
      },
    )
    return () => {
      live = false
    }
  }, [attempt])

  useEffect(() => {
    setUnauthorizedHandler(() => {
      // Unsaved settings survive this: the form is about to go away without the person having left it.
      sessionEnded()
      setPhase((p) => (p === "app" ? "login" : p))
    })
  }, [])

  useEffect(() => {
    if (phase !== "app") return
    startStatus()
    return stopStatus
  }, [phase])

  // The message belongs to the page where the person pressed the button, and goes when they leave it.
  const route = useRoute()
  const routeKey = `${route.name}/${route.id ?? ""}`
  const [signOutError, setSignOutError] = useState<{ text: string; at: string } | null>(null)

  async function signOut() {
    if (!(await mayLeave())) return
    setSignOutError(null)
    try {
      await sendOnly("POST", "/logout")
    } catch (e) {
      // A 401 means there is no session left, which is what the person wanted. Anything else (the service is
      // restarting, the network is down) means the cookie may still be valid, so the page must not look signed out.
      if (!(e instanceof ApiError && e.status === 401)) {
        setSignOutError({ text: "Could not sign out. Try again.", at: routeKey })
        return
      }
    }
    setPhase("login")
  }

  switch (phase) {
    case "boot":
      return (
        <main id="main" className="grid min-h-svh place-items-center" aria-busy="true">
          <Spinner className="size-6 text-muted-foreground" aria-label="Loading" />
        </main>
      )
    case "unreachable":
      return <Unreachable onRetry={boot} />
    case "setup":
      return <SetupScreen onDone={boot} />
    case "login":
      return <LoginScreen onDone={boot} />
    case "app":
      return (
        <AppShell onSignOut={() => void signOut()} signOutError={signOutError?.at === routeKey ? signOutError.text : null}>
          <Views />
        </AppShell>
      )
  }
}
