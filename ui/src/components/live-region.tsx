import { useAnnouncement } from "@/lib/announce"

export function LiveRegion() {
  const text = useAnnouncement()
  return (
    <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
      {text}
    </div>
  )
}
