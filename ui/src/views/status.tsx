import { useEffect, useState, type ComponentType } from "react"
import { CircleCheckIcon, ClockIcon, HardDriveIcon, TriangleAlertIcon, type LucideProps } from "lucide-react"
import { confirm } from "@/lib/confirm"
import { ago, bytes, cardName, eta, percent, resultLabel, serviceNow } from "@/lib/format"
import { message, sendOnly, ApiError } from "@/lib/api"
import { detailHref } from "@/lib/router"
import { refreshStatus, useStatus } from "@/lib/status-store"
import type { ImportRecord, Job } from "@/lib/types"
import { STATE_NAME, mediumName, verdict, type Tone, type Verdict } from "@/lib/verdict"
import { cn } from "@/lib/utils"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Card, CardAction, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"
import { Progress, ProgressLabel, ProgressValue } from "@/components/ui/progress"
import { ResultBadge } from "@/components/result-badge"
import { Notice } from "@/components/errors"

const TONE_ICON: Record<Tone, ComponentType<LucideProps>> = {
  safe: CircleCheckIcon,
  wait: ClockIcon,
  bad: TriangleAlertIcon,
  idle: HardDriveIcon,
}

const TONE_CARD: Record<Tone, string> = {
  safe: "bg-success-bg text-success-fg ring-success-fg/25",
  wait: "bg-warning-bg text-warning-fg ring-warning-fg/25",
  bad: "bg-danger-bg text-danger-fg ring-danger-fg/25",
  idle: "bg-muted text-foreground ring-foreground/10",
}

const TONE_SQUARE: Record<Tone, string> = {
  safe: "bg-success-fg/15",
  wait: "bg-warning-fg/15",
  bad: "bg-danger-fg/15",
  idle: "bg-foreground/10",
}

function verdictNotes(v: Verdict, now: number): string[] {
  const notes: string[] = []
  const many = v.items.length > 1
  for (const { name, medium, rec } of v.items) {
    const prefix = many ? `${name}: ` : ""
    if (medium.error) notes.push(`${prefix}${medium.error}`)
    if (!rec) continue
    if (rec.result === "verified" || rec.result === "already_imported") {
      notes.push(`${prefix}${rec.files} files, ${bytes(rec.bytes)}`)
      if (rec.target_path) notes.push(`${prefix}Folder on the NAS: ${rec.target_path}`)
    } else if (rec.incomplete_path) {
      notes.push(`${prefix}Partial copy kept at ${rec.incomplete_path}`)
    }
    if (rec.excluded) notes.push(`${prefix}${rec.excluded} files were left out by the filters and not copied`)
    for (const w of rec.warnings) notes.push(`${prefix}Warning: ${w}`)
    if (rec.result) notes.push(`${prefix}${resultLabel(rec.result)} ${ago(rec.finished_at || rec.started_at, now)}`)
  }
  // With no card of ours in, the headline already says it.
  if (v.items.length) for (const m of v.strangers) notes.push(`${mediumName(m)} is not on the allow-list and is not imported`)
  for (const m of v.inUse) notes.push(`${mediumName(m)} is in use by the host, not imported`)
  return notes
}

function VerdictCard({ v, now }: { v: Verdict; now: number }) {
  const Icon = TONE_ICON[v.tone]
  const notes = verdictNotes(v, now)
  const only = v.items.length === 1 ? v.items[0]?.rec : null
  return (
    <section aria-labelledby="verdict-h">
      <Card className={cn("py-6 [--card-spacing:--spacing(5)] sm:[--card-spacing:--spacing(6)]", TONE_CARD[v.tone])} data-tone={v.tone} data-safe={v.safe}>
        <CardContent className="flex items-start gap-4 sm:gap-5">
          <div className={cn("grid size-12 shrink-0 place-items-center rounded-xl sm:size-16", TONE_SQUARE[v.tone])}>
            <Icon className="size-7 sm:size-9" aria-hidden="true" />
          </div>
          <div className="flex min-w-0 flex-col gap-3">
            <h2 id="verdict-h" className="text-2xl leading-tight font-semibold sm:text-[2rem]">
              {v.headline}
            </h2>
            {v.detail ? <p className="text-base">{v.detail}</p> : null}
            {notes.length ? (
              <ul className="flex flex-col gap-1 text-sm break-words">
                {notes.map((n, i) => (
                  <li key={`${i}-${n}`}>{n}</li>
                ))}
              </ul>
            ) : null}
            {only ? (
              <p>
                <a href={detailHref("history", only.id)} className="inline-flex min-h-6 items-center text-sm font-medium underline underline-offset-4 max-sm:min-h-11">
                  Import details
                </a>
              </p>
            ) : null}
          </div>
        </CardContent>
      </Card>
    </section>
  )
}

function ProgressRow({ label, value, detail }: { label: string; value: number; detail: string }) {
  return (
    <div className="flex flex-col gap-1.5">
      <Progress value={value} aria-valuetext={`${value} percent`}>
        <ProgressLabel>{label}</ProgressLabel>
        <ProgressValue>{() => `${value}%`}</ProgressValue>
      </Progress>
      <p className="text-sm text-muted-foreground tabular-nums">{detail}</p>
    </div>
  )
}

function JobCard({ job, stale, onCancel }: { job: Job; stale: boolean; onCancel: (job: Job) => void }) {
  const waiting = job.state === "queued" || job.state === "preparing"
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h3 className="text-base font-medium">{job.label || job.device}</h3>
        </CardTitle>
        {job.label || job.serial ? (
          <CardDescription>{[job.label ? job.device : null, job.serial ? `serial ${job.serial}` : null].filter(Boolean).join(", ")}</CardDescription>
        ) : null}
        <CardAction>
          <Badge variant="warning">{STATE_NAME[job.state] ?? job.state}</Badge>
        </CardAction>
      </CardHeader>
      {waiting ? null : (
        <CardContent className="flex flex-col gap-4">
          <ProgressRow
            label="Copied"
            value={percent(job.bytes_done, job.bytes_total)}
            detail={`${job.files_done} of ${job.files_total} files, ${bytes(job.bytes_done)} of ${bytes(job.bytes_total)}`}
          />
          <ProgressRow label="Checked" value={percent(job.bytes_verified, job.bytes_total)} detail={`${bytes(job.bytes_verified)} of ${bytes(job.bytes_total)}`} />
        </CardContent>
      )}
      <CardFooter className="justify-between gap-3 max-sm:flex-col max-sm:items-stretch">
        <p className="text-sm text-muted-foreground">{waiting ? "" : stale ? "Not updating" : job.state === "finalizing" ? "" : eta(job.eta_seconds)}</p>
        {job.state === "finalizing" ? null : (
          <Button variant="outline" disabled={stale} onClick={() => onCancel(job)}>
            Cancel import
          </Button>
        )}
      </CardFooter>
    </Card>
  )
}

function PreviousImport({ rec, now }: { rec: ImportRecord; now: number }) {
  return (
    <section aria-labelledby="last-h">
      <Card>
        <CardHeader>
          <CardTitle>
            <h2 id="last-h">Previous import</h2>
          </CardTitle>
        </CardHeader>
        <CardContent className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <ResultBadge result={rec.result} state={rec.state} />
          <span>
            {cardName(rec)}, {rec.files} files, {bytes(rec.bytes)}, {ago(rec.finished_at || rec.started_at, now)}
          </span>
          <a href={detailHref("history", rec.id)} className="inline-flex min-h-6 items-center text-sm font-medium underline underline-offset-4 max-sm:min-h-11">
            Details
          </a>
        </CardContent>
      </Card>
    </section>
  )
}

export function StatusView() {
  const s = useStatus()
  const v = verdict(s)
  const [notice, setNotice] = useState<{ text: string; at: string } | null>(null)

  // The tab title never says "safe": a hidden tab may not update it for a long time, and a page that failed
  // cannot update it at all. Only what to wait for or to keep is in the title.
  useEffect(() => {
    document.title = `${v.safe ? "Status" : v.headline} | Card ingest`
  }, [v.safe, v.headline])

  async function cancel(job: Job) {
    const ok = await confirm({
      title: "Cancel this import?",
      body: `The copy of ${job.label || job.device} is deleted and the card is not imported. The card itself is not changed. You can insert it again later.`,
      confirmLabel: "Yes, stop the import",
      cancelLabel: "Keep importing",
      danger: true,
    })
    if (!ok) return
    try {
      await sendOnly("POST", `/imports/${encodeURIComponent(job.id)}/cancel`)
      setNotice({ text: "Cancelling. Keep the card in until this page says the import was aborted.", at: v.key })
    } catch (e) {
      setNotice({ text: e instanceof ApiError && e.status === 409 ? "This import has already finished." : `Could not cancel: ${message(e)}`, at: v.key })
    }
    refreshStatus()
  }

  const status = s.status
  const stale = v.kind === "lost" || s.conn !== "ok"
  // Ages of imports are measured on the clock of the NAS, which is the one that wrote the times.
  const nas = serviceNow(status?.now, s.receivedAt, s.now)
  const jobs = status?.jobs ?? []
  const last = status?.last ?? null

  return (
    <div className="flex flex-col gap-6">
      <h1 className="sr-only">Status</h1>
      {status?.config_error ? (
        <Alert variant="danger">
          <AlertTitle>The config file has an error</AlertTitle>
          <AlertDescription>
            <p>{status.config_error}</p>
            <p>
              The service keeps using the last valid settings. <a href="#/settings">Open settings</a>
            </p>
          </AlertDescription>
        </Alert>
      ) : null}
      <VerdictCard v={v} now={nas} />
      {notice && (notice.at === v.key || v.tone === "wait") ? <Notice variant="warning">{notice.text}</Notice> : null}
      {jobs.length ? (
        <section className="flex flex-col gap-3" aria-labelledby="jobs-h">
          <h2 id="jobs-h" className="text-lg font-semibold">
            {stale ? "Last known state of the imports" : jobs.length === 1 ? "Running import" : "Running imports"}
          </h2>
          <div className={cn("flex flex-col gap-4", stale && "opacity-60")}>
            {jobs.map((j) => (
              <JobCard key={j.id} job={j} stale={stale} onCancel={(job) => void cancel(job)} />
            ))}
          </div>
        </section>
      ) : null}
      {last && v.items.length === 0 && v.kind !== "lost" && v.kind !== "stuck" && v.kind !== "loading" ? <PreviousImport rec={last} now={nas} /> : null}
    </div>
  )
}
