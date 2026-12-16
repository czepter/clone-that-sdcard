// Helpers for data that crosses the network boundary. Nothing here trusts a shape: every reader
// narrows an unknown value and falls back to a stated default.

export type Json = null | boolean | number | string | Json[] | JsonObject
export interface JsonObject {
  [key: string]: Json
}

export class DecodeError extends Error {
  constructor(message: string) {
    super(message)
    this.name = "DecodeError"
  }
}

export function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v)
}

export function isJson(v: unknown): v is Json {
  if (v === null) return true
  switch (typeof v) {
    case "boolean":
    case "number":
    case "string":
      return true
    case "object":
      return Array.isArray(v) ? v.every(isJson) : Object.values(v).every(isJson)
    default:
      return false
  }
}

export function isJsonObject(v: unknown): v is JsonObject {
  return isRecord(v) && isJson(v)
}

export function str(v: unknown, fallback = ""): string {
  return typeof v === "string" ? v : fallback
}

export function strOrNull(v: unknown): string | null {
  return typeof v === "string" && v !== "" ? v : null
}

export function num(v: unknown, fallback = 0): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback
}

export function numOrNull(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null
}

export function bool(v: unknown): boolean {
  return v === true
}

export function strings(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []
}

export function list(v: unknown, what: string): unknown[] {
  if (!Array.isArray(v)) throw new DecodeError(`${what} is not a list`)
  return v
}

export function record(v: unknown, what: string): Record<string, unknown> {
  if (!isRecord(v)) throw new DecodeError(`${what} is not an object`)
  return v
}

// Dotted paths into a JSON object, as the service uses them in its error keys.

export function getIn(obj: Json, path: string): Json | undefined {
  let cur: Json | undefined = obj
  for (const key of path.split(".")) {
    if (Array.isArray(cur)) {
      const i = Number(key)
      cur = Number.isInteger(i) ? cur[i] : undefined
    } else if (cur !== null && typeof cur === "object") {
      cur = cur[key]
    } else {
      return undefined
    }
  }
  return cur
}

// Returns a copy with the value set. Objects and arrays along the path are copied, the rest is shared.
export function setIn(obj: JsonObject, path: string, value: Json): JsonObject {
  const keys = path.split(".")
  const walk = (node: Json | undefined, i: number): Json => {
    const key = keys[i]
    if (key === undefined) return value
    if (Array.isArray(node)) {
      const copy = [...node]
      copy[Number(key)] = walk(node[Number(key)], i + 1)
      return copy
    }
    const base: JsonObject = node !== null && typeof node === "object" ? node : {}
    return { ...base, [key]: walk(base[key], i + 1) }
  }
  const out = walk(obj, 0)
  return isJsonObject(out) ? out : obj
}

// Returns a copy without the last key of the path.
export function deleteIn(obj: JsonObject, path: string): JsonObject {
  const cut = path.lastIndexOf(".")
  if (cut < 0) {
    const { [path]: _gone, ...rest } = obj
    void _gone
    return rest
  }
  const parent = getIn(obj, path.slice(0, cut))
  if (parent === null || typeof parent !== "object" || Array.isArray(parent)) return obj
  const { [path.slice(cut + 1)]: _gone, ...rest } = parent
  void _gone
  return setIn(obj, path.slice(0, cut), rest)
}
