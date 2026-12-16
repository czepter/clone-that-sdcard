import { useSyncExternalStore } from "react"

// How long a sentence stays in the live region. A screen reader reads it when it is set; after that it would only
// be a stale statement, for example "Safe to remove" while the next card is being copied.
export const ANNOUNCE_MS = 8000

let text = ""
const listeners = new Set<() => void>()
let timer: ReturnType<typeof setTimeout> | undefined
let expiry: ReturnType<typeof setTimeout> | undefined

function emit(): void {
  for (const fn of listeners) fn()
}

// Clears first so that the same sentence said twice is read twice. The sentence is removed again after ANNOUNCE_MS.
export function announce(message: string): void {
  text = ""
  emit()
  clearTimeout(timer)
  clearTimeout(expiry)
  timer = setTimeout(() => {
    text = message
    emit()
    expiry = setTimeout(clearAnnouncement, ANNOUNCE_MS)
  }, 50)
}

// Removes the sentence at once and cancels one that is still waiting to be set.
export function clearAnnouncement(): void {
  clearTimeout(timer)
  clearTimeout(expiry)
  if (text === "") return
  text = ""
  emit()
}

export function useAnnouncement(): string {
  return useSyncExternalStore(
    (fn) => {
      listeners.add(fn)
      return () => listeners.delete(fn)
    },
    () => text,
  )
}
