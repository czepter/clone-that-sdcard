import type { ReactNode } from "react"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"

export function LoadError({ title, message, onRetry }: { title?: string; message: string; onRetry?: () => void }) {
  return (
    <Alert variant="danger">
      {title ? <AlertTitle>{title}</AlertTitle> : null}
      <AlertDescription>{message}</AlertDescription>
      {onRetry ? (
        <div className="mt-2">
          <Button variant="outline" size="sm" onClick={onRetry}>
            Try again
          </Button>
        </div>
      ) : null}
    </Alert>
  )
}

// A non-urgent message. It is announced politely, not as an alert.
export function Notice({ children, variant = "default" }: { children: ReactNode; variant?: "default" | "warning" | "success" }) {
  return (
    <Alert variant={variant} role="status">
      <AlertDescription>{children}</AlertDescription>
    </Alert>
  )
}
