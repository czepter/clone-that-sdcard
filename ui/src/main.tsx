import { StrictMode } from "react"
import { createRoot } from "react-dom/client"
import { CSPProvider } from "@base-ui/react/csp-provider"

import "./index.css"
import App from "./App.tsx"
import { ConfirmHost } from "@/components/confirm-host"
import { ErrorBoundary } from "@/components/error-boundary"
import { LiveRegion } from "@/components/live-region"

const root = document.getElementById("root")
if (!root) throw new Error("No #root element")

// The server allows no inline style element, so the library must not add one.
createRoot(root).render(
  <StrictMode>
    <ErrorBoundary>
      <CSPProvider disableStyleElements>
        <LiveRegion />
        <App />
        <ConfirmHost />
      </CSPProvider>
    </ErrorBoundary>
  </StrictMode>,
)
