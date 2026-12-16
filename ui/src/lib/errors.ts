// Maps the dotted keys of a 422 answer onto the fields that exist on the page.
// A key with no field of its own goes to the nearest parent field, with the rest of the key as a prefix:
// "source.include.2" lands on "source.include" as "Line 3: text".

export interface ErrorItem {
  key: string
  text: string
  field: string
}

export interface MappedErrors {
  byField: Map<string, string>
  items: ErrorItem[]
  unmatched: Array<{ key: string; text: string }>
}

export function mapErrors(errors: Record<string, string>, fields: ReadonlySet<string>): MappedErrors {
  const byField = new Map<string, string>()
  const items: ErrorItem[] = []
  const unmatched: Array<{ key: string; text: string }> = []
  for (const [key, text] of Object.entries(errors)) {
    let field = key
    while (!fields.has(field) && field.includes(".")) field = field.slice(0, field.lastIndexOf("."))
    if (!fields.has(field)) {
      unmatched.push({ key, text })
      continue
    }
    const rest = key.slice(field.length + 1)
    const where = /^\d+$/.test(rest) ? `Line ${Number(rest) + 1}` : rest
    const prev = byField.get(field)
    byField.set(field, field === key ? text : `${prev ? prev + " " : ""}${where}: ${text}`)
    items.push({ key, text, field })
  }
  return { byField, items, unmatched }
}
