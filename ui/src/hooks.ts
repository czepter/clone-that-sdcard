import { useCallback, useEffect, useRef, useState } from "react"
import { message } from "@/lib/api"

export type Loaded<T> = { kind: "loading" } | { kind: "error"; message: string; status: number } | { kind: "ready"; data: T }

interface Settled<T> {
  stamp: string
  result: Exclude<Loaded<T>, { kind: "loading" }>
}

// Loads once for a key and again on reload(). The answer for an old key is dropped and counts as loading.
export function useLoad<T>(load: () => Promise<T>, key: string): { state: Loaded<T>; reload: () => void } {
  const loadRef = useRef(load)
  useEffect(() => {
    loadRef.current = load
  })
  const [n, setN] = useState(0)
  const [settled, setSettled] = useState<Settled<T> | null>(null)
  const stamp = `${key}#${n}`
  useEffect(() => {
    let live = true
    loadRef.current().then(
      (data) => {
        if (live) setSettled({ stamp, result: { kind: "ready", data } })
      },
      (e: unknown) => {
        const status = typeof e === "object" && e !== null && "status" in e && typeof e.status === "number" ? e.status : 0
        if (live) setSettled({ stamp, result: { kind: "error", message: message(e), status } })
      },
    )
    return () => {
      live = false
    }
  }, [stamp])
  const reload = useCallback(() => setN((x) => x + 1), [])
  const state: Loaded<T> = settled && settled.stamp === stamp ? settled.result : { kind: "loading" }
  return { state, reload }
}
