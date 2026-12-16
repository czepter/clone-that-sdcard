import { useEffect, useRef } from "react"
import { announce, clearAnnouncement } from "@/lib/announce"
import { useStatus } from "@/lib/status-store"
import { verdict } from "@/lib/verdict"

// Says every change of the verdict, on every view, so that "Do not remove the card" and "Connection lost" are heard
// wherever the person is. The sentence goes away on its own (see announce), is replaced at once by the next verdict
// (which is how "Safe to remove" disappears when a new import starts), and goes when this component leaves (a sign
// out, the end of the session).
export function VerdictAnnouncer() {
  const v = verdict(useStatus())
  const last = useRef<string | null>(null)

  useEffect(() => {
    if (v.key === last.current) return
    const first = last.current === null
    last.current = v.key
    if (first) return // the first verdict is what the page opens with, not a change
    announce(`${v.headline} ${v.detail}`.trim())
  }, [v.key, v.headline, v.detail])

  useEffect(() => clearAnnouncement, [])
  return null
}
