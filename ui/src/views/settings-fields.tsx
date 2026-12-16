import {
  createContext,
  useContext,
  useEffect,
  useId,
  useRef,
  type ChangeEvent,
  type ReactNode,
  type RefObject,
} from "react"
import { deleteIn, getIn, setIn, type Json, type JsonObject } from "@/lib/json"
import { Checkbox } from "@/components/ui/checkbox"
import { Field, FieldDescription, FieldError, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { cn } from "@/lib/utils"

export interface FormApi {
  draft: JsonObject
  errors: ReadonlyMap<string, string>
  // Replaces the draft. A change also clears the errors of the keys it touches.
  update: (next: JsonObject, touched: string) => void
}

export const FormContext = createContext<FormApi | null>(null)

type FieldElement = HTMLElement
export type Registry = {
  register: (path: string, ref: RefObject<FieldElement | null>) => () => void
}
export const RegistryContext = createContext<Registry | null>(null)

export function useForm(): FormApi {
  const api = useContext(FormContext)
  if (!api) throw new Error("No settings form around this field")
  return api
}

function useBinding(path: string, hasHint: boolean) {
  const api = useForm()
  const registry = useContext(RegistryContext)
  const id = useId()
  const ref = useRef<FieldElement | null>(null)
  useEffect(() => registry?.register(path, ref), [registry, path])
  const error = api.errors.get(path)
  const describedBy = [hasHint ? `${id}-hint` : null, error ? `${id}-err` : null].filter(Boolean).join(" ") || undefined
  return { api, id, ref, error, describedBy }
}

export function asText(v: Json | undefined): string {
  return v == null ? "" : String(v)
}

function parseNumber(text: string): Json {
  if (text.trim() === "") return ""
  const n = Number(text)
  return Number.isNaN(n) ? text : n
}

interface TextProps {
  path: string
  label: string
  hint?: string
  type?: "text" | "password"
  // Empty input becomes null.
  nullable?: boolean
  // Empty input removes the key.
  omitEmpty?: boolean
  number?: boolean
  inputMode?: "numeric" | "decimal"
  short?: boolean
  inputRef?: RefObject<HTMLInputElement | null>
  children?: ReactNode
}

export function TextField({ path, label, hint, type = "text", nullable, omitEmpty, number, inputMode, short, inputRef, children }: TextProps) {
  const { api, id, ref, error, describedBy } = useBinding(path, !!hint)
  // The input keeps its own text; the draft gets the parsed value.
  const initial = asText(getIn(api.draft, path))

  function onChange(e: ChangeEvent<HTMLInputElement>) {
    const text = e.target.value
    if (omitEmpty && text === "") return api.update(deleteIn(api.draft, path), path)
    const value: Json = number ? parseNumber(text) : nullable && text === "" ? null : text
    api.update(setIn(api.draft, path, value), path)
  }

  return (
    <Field data-invalid={error ? true : undefined}>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <Input
        id={id}
        ref={(el) => {
          ref.current = el
          if (inputRef) inputRef.current = el
        }}
        type={type}
        className={cn(short && "max-w-48")}
        defaultValue={initial}
        onChange={onChange}
        autoComplete="off"
        spellCheck={false}
        inputMode={inputMode}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
      />
      {children}
      {hint ? <FieldDescription id={`${id}-hint`}>{hint}</FieldDescription> : null}
      {error ? <FieldError id={`${id}-err`}>{error}</FieldError> : null}
    </Field>
  )
}

export function ListField({ path, label, hint }: { path: string; label: string; hint?: string }) {
  const { api, id, ref, error, describedBy } = useBinding(path, !!hint)
  const value = getIn(api.draft, path)
  const initial = Array.isArray(value) ? value.map(String).join("\n") : ""
  return (
    <Field data-invalid={error ? true : undefined}>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <Textarea
        id={id}
        ref={(el) => {
          ref.current = el
        }}
        rows={3}
        wrap="off"
        spellCheck={false}
        autoComplete="off"
        defaultValue={initial}
        className="font-mono text-sm"
        onChange={(e) => {
          const lines: Json = e.target.value
            .split("\n")
            .map((l) => l.trim())
            .filter(Boolean)
          api.update(setIn(api.draft, path, lines), path)
        }}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
      />
      {hint ? <FieldDescription id={`${id}-hint`}>{hint}</FieldDescription> : null}
      {error ? <FieldError id={`${id}-err`}>{error}</FieldError> : null}
    </Field>
  )
}

export function CheckField({ path, label, hint }: { path: string; label: string; hint?: string }) {
  const { api, id, ref, error, describedBy } = useBinding(path, !!hint)
  return (
    <Field orientation="horizontal" data-invalid={error ? true : undefined} className="items-start">
      <Checkbox
        id={id}
        ref={(el) => {
          ref.current = el
        }}
        checked={getIn(api.draft, path) === true}
        onCheckedChange={(checked) => api.update(setIn(api.draft, path, checked), path)}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
        className="mt-0.5 max-sm:mt-3"
      />
      <div className="flex flex-1 flex-col gap-1">
        <FieldLabel htmlFor={id} className="min-h-6 max-sm:min-h-11 max-sm:items-center">
          {label}
        </FieldLabel>
        {hint ? <FieldDescription id={`${id}-hint`}>{hint}</FieldDescription> : null}
        {error ? <FieldError id={`${id}-err`}>{error}</FieldError> : null}
      </div>
    </Field>
  )
}

interface SelectProps {
  path: string
  label: string
  options: readonly string[]
  hint?: string
  // Label for the empty choice. Without it, there is none.
  blank?: string
  omitEmpty?: boolean
}

const BLANK = "__blank__"

export function SelectField({ path, label, options, hint, blank, omitEmpty }: SelectProps) {
  const { api, id, ref, error, describedBy } = useBinding(path, !!hint)
  const raw = getIn(api.draft, path)
  const value = typeof raw === "string" && raw !== "" ? raw : blank ? BLANK : ""
  const items = [...(blank ? [{ value: BLANK, label: blank }] : []), ...options.map((o) => ({ value: o, label: o }))]
  return (
    <Field data-invalid={error ? true : undefined}>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <Select
        items={items}
        value={value}
        onValueChange={(v) => {
          const next = String(v)
          if (next === BLANK) api.update(omitEmpty ? deleteIn(api.draft, path) : setIn(api.draft, path, null), path)
          else api.update(setIn(api.draft, path, next), path)
        }}
      >
        <SelectTrigger
          id={id}
          ref={(el) => {
            ref.current = el
          }}
          className="w-full max-w-64"
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy}
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent alignItemWithTrigger={false}>
          <SelectGroup>
            {items.map((o) => (
              <SelectItem key={o.value} value={o.value}>
                {o.label}
              </SelectItem>
            ))}
          </SelectGroup>
        </SelectContent>
      </Select>
      {hint ? <FieldDescription id={`${id}-hint`}>{hint}</FieldDescription> : null}
      {error ? <FieldError id={`${id}-err`}>{error}</FieldError> : null}
    </Field>
  )
}

// An error that belongs to a whole group of fields (a rule, a channel) and not to one input.
export function GroupError({ path }: { path: string }) {
  const api = useForm()
  const registry = useContext(RegistryContext)
  const ref = useRef<HTMLDivElement | null>(null)
  useEffect(() => registry?.register(path, ref), [registry, path])
  const error = api.errors.get(path)
  return (
    <div ref={ref} tabIndex={-1} className="outline-none">
      {error ? <FieldError>{error}</FieldError> : null}
    </div>
  )
}
