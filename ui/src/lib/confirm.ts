import { useSyncExternalStore } from "react"

export interface ConfirmOptions {
  title: string
  body: string
  confirmLabel: string
  cancelLabel: string
  danger?: boolean
}

export interface ConfirmState {
  options: ConfirmOptions
  settle: (ok: boolean) => void
}

let state: ConfirmState | null = null
const listeners = new Set<() => void>()

function set(next: ConfirmState | null): void {
  state = next
  for (const fn of listeners) fn()
}

// Opens the dialog and resolves with the answer. Asking again while one is open refuses the new one.
export function confirm(options: ConfirmOptions): Promise<boolean> {
  if (state) return Promise.resolve(false)
  return new Promise((resolve) => {
    set({
      options,
      settle: (ok) => {
        set(null)
        resolve(ok)
      },
    })
  })
}

export function useConfirmState(): ConfirmState | null {
  return useSyncExternalStore(
    (fn) => {
      listeners.add(fn)
      return () => listeners.delete(fn)
    },
    () => state,
  )
}
