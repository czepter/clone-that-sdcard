import { Badge } from "@/components/ui/badge"
import { resultLabel } from "@/lib/format"

// An import that has no result yet is waiting or running, which is not an error.
export function ResultBadge({ result, state }: { result: string | null; state: string }) {
  if (!result && state) return <Badge variant="warning">{state === "queued" ? "Waiting" : "Running"}</Badge>
  const good = result === "verified" || result === "already_imported"
  return <Badge variant={good ? "success" : "danger"}>{resultLabel(result)}</Badge>
}
