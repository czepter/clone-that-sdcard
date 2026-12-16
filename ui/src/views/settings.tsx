import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react"
import { PlusIcon, Trash2Icon } from "lucide-react"
import { announce } from "@/lib/announce"
import { ApiError, get, message, send, sendOnly } from "@/lib/api"
import { confirm } from "@/lib/confirm"
import { mapErrors, type ErrorItem } from "@/lib/errors"
import { bytes } from "@/lib/format"
import { getIn, isJsonObject, setIn, type Json, type JsonObject } from "@/lib/json"
import { formClosed, formOpened, peekDraft, stashDraft } from "@/lib/draft-stash"
import { setNavigationGuard } from "@/lib/router"
import { decodePreview, decodeSettings, decodeTest, type SettingsPayload } from "@/lib/types"
import { useLoad } from "@/hooks"
import { LoadError, Notice } from "@/components/errors"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Field, FieldDescription, FieldGroup, FieldLabel, FieldLegend, FieldSet } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { cn } from "@/lib/utils"
import {
  CheckField,
  FormContext,
  GroupError,
  ListField,
  RegistryContext,
  SelectField,
  TextField,
  asText,
  useForm,
  type FormApi,
  type Registry,
} from "@/views/settings-fields"

const BUSES = ["usb", "mmc", "nvme", "ata", "scsi", "virtio", "loop", "other"] as const
const PLACEHOLDERS = ["date", "time", "label", "serial", "camera", "seq"] as const
const CHANNEL_NAME: Record<string, string> = { webhook: "Webhook", ntfy: "ntfy", smtp: "Email (SMTP)" }
const CHANNEL_TYPES = ["webhook", "ntfy", "smtp"] as const
type ChannelType = (typeof CHANNEL_TYPES)[number]

function newChannel(type: ChannelType): JsonObject {
  switch (type) {
    case "webhook":
      return { type, url: "", token: "" }
    case "ntfy":
      return { type, url: "", topic: "", token: "" }
    case "smtp":
      return { type, host: "", port: 587, security: "starttls", username: "", password: "", from: "", to: "" }
  }
}

function parseObject(text: string): JsonObject {
  const v: unknown = JSON.parse(text)
  return isJsonObject(v) ? v : {}
}

let keySeq = 0
const nextKey = () => ++keySeq

function items(draft: JsonObject, path: string): Json[] {
  const v = getIn(draft, path)
  return Array.isArray(v) ? v : []
}

function Group({ id, title, description, children }: { id: string; title: string; description?: string; children: ReactNode }) {
  return (
    <Card id={`group-${id}`} aria-labelledby={`gh-${id}`} className="scroll-mt-4">
      <CardHeader>
        <CardTitle>
          <h2 id={`gh-${id}`} tabIndex={-1} className="text-base font-semibold outline-none">
            {title}
          </h2>
        </CardTitle>
        {description ? <CardDescription>{description}</CardDescription> : null}
      </CardHeader>
      <CardContent>
        <FieldGroup>{children}</FieldGroup>
      </CardContent>
    </Card>
  )
}

function useTest<A extends unknown[]>(run: (...args: A) => Promise<{ ok: boolean; text: string }>) {
  const [state, setState] = useState<{ busy: boolean; ok: boolean | null; text: string }>({ busy: false, ok: null, text: "" })
  const start = async (...args: A) => {
    setState({ busy: true, ok: null, text: "Testing" })
    try {
      const r = await run(...args)
      setState({ busy: false, ok: r.ok, text: r.text })
    } catch (e) {
      setState({ busy: false, ok: false, text: `The test failed. ${message(e)}` })
    }
  }
  return { ...state, start }
}

// The live region has to be in the page before it has text, or a screen reader does not announce the first
// result. While it is empty it is taken out of the layout (sr-only is positioned absolutely), so it leaves
// no gap between the button above and the next field.
function TestResult({ ok, text }: { ok: boolean | null; text: string }) {
  return (
    <p role="status" className={cn("text-sm", !text && "sr-only", ok === true && "text-success-fg", ok === false && "text-danger-fg", ok === null && "text-muted-foreground")}>
      {text}
    </p>
  )
}

function AllowRules() {
  const api = useForm()
  const rules = items(api.draft, "source.allow")
  const [keys, setKeys] = useState(() => rules.map(nextKey))
  const focusLast = useRef(false)
  const box = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!focusLast.current) return
    focusLast.current = false
    const inputs = box.current?.querySelectorAll<HTMLInputElement>("fieldset input")
    inputs?.[(rules.length - 1) * 2]?.focus()
  })

  return (
    <FieldSet>
      <FieldLegend variant="label">Allowed devices</FieldLegend>
      <FieldDescription>A card is imported when it matches any rule. Within one rule, every filled field must match.</FieldDescription>
      <div ref={box} className="flex flex-col gap-4">
        {rules.map((_, i) => (
          <fieldset key={keys[i]} className="flex flex-col gap-4 rounded-lg border p-3">
            <legend className="px-1 text-sm font-medium">Rule {i + 1}</legend>
            <GroupError path={`source.allow.${i}`} />
            <TextField
              path={`source.allow.${i}.path`}
              label="Device path pattern"
              omitEmpty
              hint={i === 0 ? "A glob such as /dev/mmcblk*. Leave empty to match any path." : undefined}
            />
            <SelectField path={`source.allow.${i}.bus`} label="Bus" options={BUSES} blank="Any bus" omitEmpty />
            <TextField path={`source.allow.${i}.serial`} label="Serial" omitEmpty />
            <div>
              <Button
                variant="ghost"
                onClick={() => {
                  api.update(setIn(api.draft, "source.allow", rules.filter((_r, j) => j !== i)), "source.allow")
                  setKeys(keys.filter((_k, j) => j !== i))
                  announce(`Rule ${i + 1} removed`)
                }}
              >
                <Trash2Icon data-icon="inline-start" />
                Remove rule {i + 1}
              </Button>
            </div>
          </fieldset>
        ))}
        {rules.length ? null : <p className="text-sm text-muted-foreground">No rules. No card is imported.</p>}
        <div>
          <Button
            variant="outline"
            onClick={() => {
              focusLast.current = true
              api.update(setIn(api.draft, "source.allow", [...rules, {}]), "source.allow")
              setKeys([...keys, nextKey()])
            }}
          >
            <PlusIcon data-icon="inline-start" />
            Add rule
          </Button>
        </div>
      </div>
    </FieldSet>
  )
}

function ChannelRow({ index, onRemove }: { index: number; onRemove: () => void }) {
  const api = useForm()
  const p = `notify.channels.${index}`
  const channel = getIn(api.draft, p)
  const ch: JsonObject = isJsonObject(channel) ? channel : {}
  const type = asText(ch.type)
  const test = useTest(async () => {
    const r = await send("POST", "/settings/test-channel", { channel: ch, index }, decodeTest, { timeout: 40000 })
    return { ok: r.ok, text: r.ok ? "The test message was sent." : `The test failed. ${r.error ?? ""}`.trim() }
  })
  const inactive = !ch.url && !ch.host
  return (
    <fieldset className="flex flex-col gap-4 rounded-lg border p-3">
      <legend className="px-1 text-sm font-medium">
        {CHANNEL_NAME[type] ?? type} channel {index + 1}
      </legend>
      <GroupError path={p} />
      {inactive ? <p className="text-sm text-muted-foreground">{type === "smtp" ? "Without a host this channel is inactive." : "Without a URL this channel is inactive."}</p> : null}
      {type === "webhook" ? (
        <>
          <TextField path={`${p}.url`} label="URL" hint="Receives a JSON message. A saved URL shows as masked." />
          <TextField path={`${p}.token`} label="Token" type="password" hint="Optional. Sent as a bearer token." />
        </>
      ) : null}
      {type === "ntfy" ? (
        <>
          <TextField path={`${p}.url`} label="Server URL" hint="For example https://ntfy.sh" />
          <TextField path={`${p}.topic`} label="Topic" />
          <TextField path={`${p}.token`} label="Token" type="password" hint="Optional." />
        </>
      ) : null}
      {type === "smtp" ? (
        <>
          <TextField path={`${p}.host`} label="Host" />
          <TextField path={`${p}.port`} label="Port" number inputMode="numeric" short />
          <SelectField path={`${p}.security`} label="Security" options={["starttls", "tls", "none"]} />
          <TextField path={`${p}.username`} label="User name" />
          <TextField path={`${p}.password`} label="Password" type="password" />
          <TextField path={`${p}.from`} label="From address" />
          <TextField path={`${p}.to`} label="To address" />
        </>
      ) : null}
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" disabled={test.busy} onClick={() => void test.start()}>
          {test.busy ? <Spinner data-icon="inline-start" /> : null}
          Send test message
        </Button>
        <Button variant="ghost" onClick={onRemove}>
          <Trash2Icon data-icon="inline-start" />
          Remove channel {index + 1}
        </Button>
      </div>
      <TestResult ok={test.ok} text={test.text} />
    </fieldset>
  )
}

function Channels() {
  const api = useForm()
  const list = items(api.draft, "notify.channels")
  const [keys, setKeys] = useState(() => list.map(nextKey))
  const focusLast = useRef(false)
  const box = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!focusLast.current) return
    focusLast.current = false
    const rows = box.current?.querySelectorAll("fieldset")
    rows?.[rows.length - 1]?.querySelector("input")?.focus()
  })

  return (
    <div ref={box} className="flex flex-col gap-4">
      {list.map((_, i) => (
        <ChannelRow
          key={keys[i]}
          index={i}
          onRemove={() => {
            api.update(setIn(api.draft, "notify.channels", list.filter((_c, j) => j !== i)), "notify.channels")
            setKeys(keys.filter((_k, j) => j !== i))
            announce(`Channel ${i + 1} removed`)
          }}
        />
      ))}
      {list.length ? null : <p className="text-sm text-muted-foreground">No channels. No messages are sent.</p>}
      <div className="flex flex-wrap gap-2">
        {CHANNEL_TYPES.map((t) => (
          <Button
            key={t}
            variant="outline"
            onClick={() => {
              focusLast.current = true
              api.update(setIn(api.draft, "notify.channels", [...list, newChannel(t)]), "notify.channels")
              setKeys([...keys, nextKey()])
            }}
          >
            <PlusIcon data-icon="inline-start" />
            Add {CHANNEL_NAME[t]}
          </Button>
        ))}
      </div>
    </div>
  )
}

function TemplateBlock() {
  const api = useForm()
  const input = useRef<HTMLInputElement | null>(null)
  const template = asText(getIn(api.draft, "target.template"))
  const dateFormat = asText(getIn(api.draft, "target.date_format"))
  const [preview, setPreview] = useState<{ bad: boolean; node: ReactNode }>({ bad: false, node: "" })

  useEffect(() => {
    let live = true
    const timer = setTimeout(async () => {
      try {
        const r = await send("POST", "/settings/preview", { template, date_format: dateFormat }, decodePreview)
        if (!live) return
        setPreview(
          r.error
            ? { bad: true, node: `Problem: ${r.error}` }
            : {
                bad: false,
                node: (
                  <>
                    Folder name: <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-sm break-all">{r.name}</code>
                    {r.based_on ? ` (based on ${r.based_on})` : ""}
                  </>
                ),
              },
        )
      } catch (e) {
        if (live) setPreview({ bad: true, node: `No preview. ${message(e)}` })
      }
    }, 300)
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [template, dateFormat])

  function insert(name: string) {
    const el = input.current
    if (!el) return
    const a = el.selectionStart ?? el.value.length
    const b = el.selectionEnd ?? a
    el.setRangeText(`{${name}}`, a, b, "end")
    el.dispatchEvent(new Event("input", { bubbles: true }))
    el.focus()
  }

  return (
    <>
      <TextField path="target.template" label="Folder name template" hint="A / makes subfolders." inputRef={input}>
        <div role="group" aria-label="Insert a placeholder" className="flex flex-wrap gap-2">
          {PLACEHOLDERS.map((name) => (
            <Button key={name} variant="outline" size="sm" className="font-mono" onClick={() => insert(name)}>
              {`{${name}}`}
            </Button>
          ))}
        </div>
      </TextField>
      <p aria-live="polite" className={cn("min-h-5 text-sm", preview.bad ? "text-danger-fg" : "text-muted-foreground")}>
        {preview.node}
      </p>
      <TextField path="target.date_format" label="Date format" hint="strftime codes, for example %Y-%m-%d." short />
    </>
  )
}

function TargetField() {
  const api = useForm()
  const test = useTest(async () => {
    const r = await send("POST", "/settings/test-target", { root: getIn(api.draft, "target.root") ?? "" }, decodeTest)
    return { ok: r.ok, text: r.ok ? `The folder is writable. ${bytes(r.free_bytes)} free.` : `The folder is not usable. ${r.error ?? ""}`.trim() }
  })
  return (
    <div className="flex flex-col gap-2">
      <TextField path="target.root" label="Target folder" hint="The path inside the container." />
      <div>
        <Button variant="outline" disabled={test.busy} onClick={() => void test.start()}>
          {test.busy ? <Spinner data-icon="inline-start" /> : null}
          Test folder
        </Button>
      </div>
      <TestResult ok={test.ok} text={test.text} />
    </div>
  )
}

function PasswordCard() {
  const base = useId()
  const cur = useRef<HTMLInputElement>(null)
  const nw = useRef<HTMLInputElement>(null)
  const rep = useRef<HTMLInputElement>(null)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [busy, setBusy] = useState(false)

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    const current = cur.current?.value ?? ""
    const next = nw.current?.value ?? ""
    const again = rep.current?.value ?? ""
    if (next.length < 8) {
      setMsg({ ok: false, text: "The new password needs at least 8 characters." })
      return nw.current?.focus()
    }
    if (next !== again) {
      setMsg({ ok: false, text: "The two new passwords differ." })
      return rep.current?.focus()
    }
    setBusy(true)
    try {
      await sendOnly("POST", "/password", { current, new: next })
      for (const r of [cur, nw, rep]) if (r.current) r.current.value = ""
      setMsg({ ok: true, text: "Password changed. Other sessions were signed out." })
    } catch (ex) {
      setMsg({ ok: false, text: message(ex) })
      cur.current?.focus()
    }
    setBusy(false)
  }

  return (
    <Card id="group-password" aria-labelledby="gh-password" className="scroll-mt-4">
      <CardHeader>
        <CardTitle>
          <h2 id="gh-password" tabIndex={-1} className="text-base font-semibold outline-none">
            Password
          </h2>
        </CardTitle>
        <CardDescription>Changing it signs out other sessions.</CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={(e) => void onSubmit(e)} noValidate>
          <FieldGroup>
            <Field>
              <FieldLabel htmlFor={`${base}-cur`}>Current password</FieldLabel>
              <Input id={`${base}-cur`} ref={cur} type="password" autoComplete="current-password" required />
            </Field>
            <Field>
              <FieldLabel htmlFor={`${base}-new`}>New password</FieldLabel>
              <Input id={`${base}-new`} ref={nw} type="password" autoComplete="new-password" required minLength={8} aria-describedby={`${base}-new-hint`} />
              <FieldDescription id={`${base}-new-hint`}>At least 8 characters.</FieldDescription>
            </Field>
            <Field>
              <FieldLabel htmlFor={`${base}-rep`}>Repeat the new password</FieldLabel>
              <Input id={`${base}-rep`} ref={rep} type="password" autoComplete="new-password" required />
            </Field>
            <div>
              <Button type="submit" variant="outline" disabled={busy}>
                {busy ? <Spinner data-icon="inline-start" /> : null}
                Change password
              </Button>
            </div>
            <TestResult ok={msg ? msg.ok : null} text={msg?.text ?? ""} />
          </FieldGroup>
        </form>
      </CardContent>
    </Card>
  )
}

interface FormProps {
  payload: SettingsPayload
  onSaved: (p: SettingsPayload) => void
}

const FORM_ID = "settings-form"

const GROUPS = [
  ["source", "Source"],
  ["target", "Target and naming"],
  ["verify", "Verification"],
  ["notify", "Notifications"],
  ["hooks", "Hooks"],
  ["ui", "Interface and logs"],
  ["password", "Password"],
] as const

function SettingsForm({ payload, onSaved }: FormProps) {
  // After a session that ended with unsaved changes, the form opens with those changes.
  const [restored] = useState(() => peekDraft())
  const [initial, setInitial] = useState(() => JSON.stringify(payload.config))
  const [draft, setDraft] = useState<JsonObject>(() => restored ?? payload.config)
  const [showRestored, setShowRestored] = useState(() => restored !== null && JSON.stringify(restored) !== JSON.stringify(payload.config))
  // Which stored settings the page was shown. A save is refused when they have changed since.
  const [revision, setRevision] = useState(payload.revision)
  const [reloading, setReloading] = useState(false)
  const [version, setVersion] = useState(0)
  const [errors, setErrors] = useState<ReadonlyMap<string, string>>(new Map())
  const [summary, setSummary] = useState<{
    items: ErrorItem[]
    unmatched: Array<{ key: string; text: string }>
    general: string | null
    conflict?: boolean
  } | null>(null)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [focusRequest, setFocusRequest] = useState(0)
  const handledFocus = useRef(0)
  const fields = useRef(new Map<string, { current: HTMLElement | null }>())
  const summaryRef = useRef<HTMLDivElement>(null)

  const dirty = JSON.stringify(draft) !== initial

  useEffect(() => {
    formOpened()
    return formClosed
  }, [])
  useEffect(() => {
    stashDraft(dirty ? draft : null)
  }, [dirty, draft])

  const registry = useMemo<Registry>(
    () => ({
      register(path, ref) {
        fields.current.set(path, ref)
        return () => {
          if (fields.current.get(path) === ref) fields.current.delete(path)
        }
      },
    }),
    [],
  )

  const update = useCallback((next: JsonObject, touched: string) => {
    setDraft(next)
    setSaved(false)
    setErrors((prev) => {
      if (prev.size === 0) return prev
      const out = new Map(prev)
      for (const k of prev.keys()) if (k === touched || k.startsWith(touched + ".")) out.delete(k)
      return out
    })
  }, [])

  const api = useMemo<FormApi>(() => ({ draft, errors, update }), [draft, errors, update])

  // Unsaved changes: ask before a route change, and before the tab closes.
  useEffect(() => {
    if (!dirty) {
      setNavigationGuard(null)
      return
    }
    setNavigationGuard(() =>
      confirm({
        title: "Leave without saving?",
        body: "Your changes to the settings are lost if you leave this page.",
        confirmLabel: "Leave and discard",
        cancelLabel: "Stay and keep editing",
        danger: true,
      }),
    )
    const onUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ""
    }
    window.addEventListener("beforeunload", onUnload)
    return () => {
      window.removeEventListener("beforeunload", onUnload)
      setNavigationGuard(null)
    }
  }, [dirty])

  // After an error answer, focus goes to the first invalid field in page order. It moves once per answer: the
  // errors change again when the person edits a field, and focus must stay where they are typing.
  useEffect(() => {
    if (focusRequest === 0 || focusRequest === handledFocus.current) return
    handledFocus.current = focusRequest
    const invalid = [...errors.keys()]
      .map((k) => fields.current.get(k)?.current)
      .filter((el): el is HTMLElement => !!el)
      .sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1))
    const first = invalid[0]
    if (first) first.focus()
    else summaryRef.current?.focus()
  }, [focusRequest, errors])

  async function save(e: FormEvent) {
    e.preventDefault()
    if (!dirty || saving) return
    const wasOn = getIn(parseObject(initial), "ui.enabled") === true
    if (wasOn && getIn(draft, "ui.enabled") === false) {
      const ok = await confirm({
        title: "Turn off the web interface?",
        body: "This page keeps working until the container is restarted. After that only /healthz is served and this page is gone. You can turn it on again only by editing the config file.",
        confirmLabel: "Save and turn it off",
        cancelLabel: "Keep it on",
        danger: true,
      })
      if (!ok) return
    }
    setSaving(true)
    setErrors(new Map())
    setSummary(null)
    setSaved(false)
    try {
      const res = await send("PUT", "/settings", { config: draft, revision }, decodeSettings)
      setSaving(false)
      onSaved(res)
      setInitial(JSON.stringify(res.config))
      setDraft(res.config)
      setRevision(res.revision)
      setShowRestored(false)
      setVersion((v) => v + 1)
      setSaved(true)
      announce("Settings saved. A running import keeps the settings it started with.")
    } catch (ex) {
      setSaving(false)
      if (ex instanceof ApiError && ex.status === 422 && ex.errors) {
        const mapped = mapErrors(ex.errors, new Set(fields.current.keys()))
        setErrors(mapped.byField)
        setSummary({ items: mapped.items, unmatched: mapped.unmatched, general: null })
        setFocusRequest((n) => n + 1)
      } else {
        const conflict = ex instanceof ApiError && ex.status === 409
        setSummary({ items: [], unmatched: [], general: message(ex), conflict })
        setFocusRequest((n) => n + 1)
      }
    }
  }

  // After a refused save: take what is stored now. This replaces the edits, so the person asks for it.
  async function reload() {
    setReloading(true)
    try {
      const fresh = await get("/settings", decodeSettings)
      onSaved(fresh)
      setInitial(JSON.stringify(fresh.config))
      setDraft(fresh.config)
      setRevision(fresh.revision)
      setErrors(new Map())
      setSummary(null)
      setShowRestored(false)
      setVersion((v) => v + 1)
      announce("The current settings were loaded")
    } catch (ex) {
      setSummary({ items: [], unmatched: [], general: `Could not load the current settings. ${message(ex)}`, conflict: true })
      setFocusRequest((n) => n + 1)
    }
    setReloading(false)
  }

  function discard() {
    setDraft(parseObject(initial))
    setErrors(new Map())
    setSummary(null)
    setShowRestored(false)
    setVersion((v) => v + 1)
    announce("Changes discarded")
  }

  const waiting = payload.restart_for
  const total = summary ? summary.items.length + summary.unmatched.length : 0

  return (
    <RegistryContext.Provider value={registry}>
      <FormContext.Provider value={api}>
        <div className="flex flex-col gap-4">
          {/* The password form is a sibling of this one, never inside it: a form in a form is not valid HTML, and the
              browser delivers the submit of the inner one to the outer one. */}
          <form id={FORM_ID} onSubmit={(e) => void save(e)} noValidate className="flex flex-col gap-4">
            <nav aria-label="Settings sections" className="-mx-4 flex gap-2 overflow-x-auto px-4 pb-1 sm:mx-0 sm:flex-wrap sm:px-0 sm:pb-0">
              {GROUPS.map(([id, label]) => (
                <Button key={id} type="button" variant="outline" size="sm" className="shrink-0" onClick={() => document.getElementById(`gh-${id}`)?.focus()}>
                  {label}
                </Button>
              ))}
            </nav>

            {summary ? (
              <div ref={summaryRef} tabIndex={-1} className="outline-none">
                <Alert variant="danger">
                  <AlertTitle>{summary.general ? "Settings were not saved" : total === 1 ? "1 setting needs a fix" : `${total} settings need a fix`}</AlertTitle>
                  <AlertDescription>
                    {summary.general ? <p>{summary.general}</p> : null}
                    {summary.conflict ? (
                      <div className="mt-2">
                        <Button type="button" variant="outline" size="sm" disabled={reloading} onClick={() => void reload()}>
                          {reloading ? <Spinner data-icon="inline-start" /> : null}
                          Load the current settings
                        </Button>
                        <p className="mt-2 text-sm">Your edits stay in the form until you do. Loading replaces them.</p>
                      </div>
                    ) : null}
                    {summary.items.length || summary.unmatched.length ? (
                      <ul className="flex flex-col gap-1">
                        {summary.items.map(({ key, text, field }) => (
                          <li key={key}>
                            <button type="button" className="min-h-6 font-medium underline underline-offset-4 max-sm:min-h-11" onClick={() => fields.current.get(field)?.current?.focus()}>
                              {key}
                            </button>
                            : {text}
                          </li>
                        ))}
                        {summary.unmatched.map(({ key, text }) => (
                          <li key={key}>
                            {key}: {text}
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </AlertDescription>
                </Alert>
              </div>
            ) : null}

            {showRestored && dirty ? (
              <Notice variant="warning">Your unsaved changes were kept while you signed in again. They are not saved yet.</Notice>
            ) : null}

            {saved ? <Notice variant="success">Settings saved. A running import keeps the settings it started with.</Notice> : null}

            {waiting.length ? (
              <Alert variant="warning" role="status">
                <AlertDescription>
                  {waiting.includes("ui.port") ? (
                    <p>
                      The web interface port was changed. The service keeps listening on the old port until the container is restarted. If the port is published in compose.yaml,
                      change the container port there too.
                    </p>
                  ) : null}
                  {waiting.includes("ui.enabled") ? (
                    <p>
                      The setting for the web interface was changed. It takes effect after the container is restarted; until then the interface stays as it is.
                    </p>
                  ) : null}
                </AlertDescription>
              </Alert>
            ) : null}

            {/* Inert while a save runs: what is typed then would be wiped when the answer resets the form. */}
            <div key={version} inert={saving} className="flex flex-col gap-4">
              <Group id="source" title="Source">
                <AllowRules />
                <ListField path="source.subfolders" label="Subfolders" hint="One per line. Empty means the whole card." />
                <ListField path="source.include" label="Include patterns" hint="One glob per line, relative to the card." />
                <ListField path="source.exclude" label="Exclude patterns" hint="One glob per line." />
                <TextField
                  path="queue.parallel"
                  label="Imports at the same time"
                  number
                  inputMode="numeric"
                  short
                  hint="More than one card is copied in parallel up to this number. A change applies to the next import."
                />
              </Group>

              <Group id="target" title="Target and naming">
                <TargetField />
                <TemplateBlock />
                <TextField
                  path="target.reserve_gb"
                  label="Free space to keep (GB)"
                  number
                  inputMode="decimal"
                  short
                  hint="An import fails if less than this remains after copying."
                />
                <TextField
                  path="target.owner"
                  label="Owner of the finished folder"
                  nullable
                  short
                  hint="user:group as numbers, for example 1000:1000. Empty leaves the default."
                />
              </Group>

              <Group id="verify" title="Verification">
                <SelectField path="verify.algorithm" label="Checksum" options={["xxh64", "blake3"]} hint="xxh64 is faster. blake3 is stronger." />
                <CheckField path="verify.dedup_media" label="Skip a card that was already imported" />
                <CheckField path="verify.dedup_files" label="Skip single files that are already on the NAS" hint="A file is skipped only when its checksum matches again." />
              </Group>

              <Group id="notify" title="Notifications" description="Saved secrets show as asterisks. Leave them unchanged to keep them.">
                <TextField
                  path="notify.progress_step_pct"
                  label="Progress message every (%)"
                  number
                  inputMode="numeric"
                  short
                  hint="0 turns progress messages off."
                />
                <Channels />
              </Group>

              <Group id="hooks" title="Hooks">
                <TextField
                  path="hooks.on_state"
                  label="Command on state change"
                  nullable
                  hint="Runs without a shell. {state} becomes idle, copying, done or error. Empty turns it off."
                />
              </Group>

              <Group id="ui" title="Interface and logs">
                <CheckField
                  path="ui.enabled"
                  label="Web interface on"
                  hint="Changes after the container restarts. If you turn it off, only /healthz is served then. Turn it on again by editing the config file."
                />
                <TextField
                  path="ui.port"
                  label="Web interface port"
                  number
                  inputMode="numeric"
                  short
                  hint="A new port applies after the container restarts. Change the container port in compose.yaml to match."
                />
                <SelectField path="log_level" label="Log level" options={["debug", "info", "warning", "error"]} hint="Applies at once." />
              </Group>
            </div>
          </form>

          <PasswordCard />

          <div data-settings-bar className="sticky bottom-0 z-10 -mx-4 grid grid-cols-2 gap-3 border-t bg-background px-4 py-3 sm:flex sm:flex-wrap sm:items-center" data-dirty={dirty ? "yes" : "no"}>
            <p className="col-span-2 text-sm sm:mr-auto" role="status">
              {dirty ? "Unsaved changes" : "All changes saved"}
            </p>
            <Button type="button" variant="outline" disabled={!dirty || saving} onClick={discard}>
              Discard changes
            </Button>
            <Button type="submit" form={FORM_ID} disabled={!dirty || saving}>
              {saving ? <Spinner data-icon="inline-start" /> : null}
              {saving ? "Saving" : "Save settings"}
            </Button>
          </div>
        </div>
      </FormContext.Provider>
    </RegistryContext.Provider>
  )
}

export function SettingsView() {
  const { state, reload } = useLoad(() => get("/settings", decodeSettings), "settings")
  const [latest, setLatest] = useState<SettingsPayload | null>(null)

  useEffect(() => {
    document.title = "Settings | Card ingest"
  }, [])

  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-2xl font-semibold">Settings</h1>
      {state.kind === "loading" ? (
        <div className="flex flex-col gap-3" role="status" aria-label="Loading">
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-64 w-full" />
        </div>
      ) : state.kind === "error" ? (
        <LoadError message={`Could not load the settings. ${state.message}`} onRetry={reload} />
      ) : (
        <SettingsForm payload={latest ?? state.data} onSaved={setLatest} />
      )}
    </div>
  )
}
