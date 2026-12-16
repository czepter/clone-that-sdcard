// Keeps unsaved settings in memory when the session ends under the form (the password was changed on another
// device, or the service restarted), so that the person who signs in again does not start from scratch.
// Nothing is written to disk or to the browser's storage: a draft can hold a password that was just typed.
import type { JsonObject } from "@/lib/json"

let stashed: JsonObject | null = null
let ended = false

// The settings form calls this with its draft whenever it holds unsaved changes, and with null when it holds none.
export function stashDraft(draft: JsonObject | null): void {
  stashed = draft
}

export function peekDraft(): JsonObject | null {
  return stashed
}

// Called when the service answers 401: the form that is open will be unmounted, and its draft is to be kept.
export function sessionEnded(): void {
  ended = true
}

// Called when the form is mounted: whatever happened before is over.
export function formOpened(): void {
  ended = false
}

// Called when the form is unmounted. A person who left on purpose (after the question "Leave without saving?")
// has decided to drop the draft; a session that ended has not.
export function formClosed(): void {
  if (!ended) stashed = null
}
