import { useEffect, useId, useRef, useState, type FormEvent } from "react"
import { sendOnly, message } from "@/lib/api"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"
import { Field, FieldDescription, FieldGroup, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Spinner } from "@/components/ui/spinner"
import { Brand } from "@/components/brand"

interface AuthField {
  name: string
  label: string
  hint?: string
  autoComplete: "current-password" | "new-password"
  check: (value: string, all: string[]) => string | null
}

interface Props {
  title: string
  intro?: string
  fields: AuthField[]
  submitLabel: string
  run: (values: string[]) => Promise<void>
}

function AuthCard({ title, intro, fields, submitLabel, run }: Props) {
  const base = useId()
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const refs = useRef<Array<HTMLInputElement | null>>([])

  useEffect(() => {
    document.title = `${title} | Card ingest`
    refs.current[0]?.focus()
  }, [title])

  async function onSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    setError(null)
    const values = refs.current.map((i) => i?.value ?? "")
    const problem = fields.map((f) => f.check(values[fields.indexOf(f)] ?? "", values)).find(Boolean)
    if (problem) {
      setError(problem)
      refs.current[0]?.focus()
      return
    }
    setBusy(true)
    try {
      await run(values)
    } catch (ex) {
      setError(message(ex))
      setBusy(false)
      refs.current[0]?.select()
      refs.current[0]?.focus()
    }
  }

  return (
    <main id="main" className="grid min-h-svh place-items-center p-4">
      <Card className="w-full max-w-sm">
        <form onSubmit={(e) => void onSubmit(e)} noValidate className="flex flex-col gap-(--card-spacing)">
          <CardHeader>
            <Brand large />
            <CardTitle className="mt-2 text-xl">
              <h1>{title}</h1>
            </CardTitle>
            {intro ? <CardDescription>{intro}</CardDescription> : null}
          </CardHeader>
          <CardContent>
            <FieldGroup>
              {fields.map((f, i) => {
                const id = `${base}-${f.name}`
                return (
                  <Field key={f.name}>
                    <FieldLabel htmlFor={id}>{f.label}</FieldLabel>
                    <Input
                      id={id}
                      ref={(el) => {
                        refs.current[i] = el
                      }}
                      type="password"
                      autoComplete={f.autoComplete}
                      aria-describedby={f.hint ? `${id}-hint` : undefined}
                      required
                    />
                    {f.hint ? <FieldDescription id={`${id}-hint`}>{f.hint}</FieldDescription> : null}
                  </Field>
                )
              })}
              {error ? (
                <Alert variant="danger">
                  <AlertDescription>{error}</AlertDescription>
                </Alert>
              ) : null}
            </FieldGroup>
          </CardContent>
          <CardFooter className="border-t-0 bg-transparent pt-0">
            <Button type="submit" className="w-full" disabled={busy}>
              {busy ? <Spinner data-icon="inline-start" /> : null}
              {submitLabel}
            </Button>
          </CardFooter>
        </form>
      </Card>
    </main>
  )
}

export function LoginScreen({ onDone }: { onDone: () => void }) {
  return (
    <AuthCard
      title="Sign in"
      submitLabel="Sign in"
      fields={[
        {
          name: "pw",
          label: "Password",
          autoComplete: "current-password",
          check: (v) => (v ? null : "Enter the password."),
        },
      ]}
      run={async ([password]) => {
        await sendOnly("POST", "/login", { password })
        onDone()
      }}
    />
  )
}

export function SetupScreen({ onDone }: { onDone: () => void }) {
  return (
    <AuthCard
      title="Set a password"
      intro="No password is set yet. Choose one to protect this page."
      submitLabel="Set password and sign in"
      fields={[
        {
          name: "pw",
          label: "New password",
          hint: "At least 8 characters.",
          autoComplete: "new-password",
          check: (v) => (v.length >= 8 ? null : "The password needs at least 8 characters."),
        },
        {
          name: "pw2",
          label: "Repeat the password",
          autoComplete: "new-password",
          check: (v, all) => (v === all[0] ? null : "The two passwords differ."),
        },
      ]}
      run={async ([password]) => {
        await sendOnly("POST", "/setup", { password })
        onDone()
      }}
    />
  )
}
