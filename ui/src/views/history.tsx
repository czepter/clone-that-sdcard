import { useId, useEffect, type ReactNode } from "react"
import { DownloadIcon } from "lucide-react"
import { get } from "@/lib/api"
import { bytes, cardName, duration, RESULT_LABEL, when } from "@/lib/format"
import { detailHref, listHref, type Route } from "@/lib/router"
import { decodeImportDetail, decodePage, type ImportDetail, type ImportRecord } from "@/lib/types"
import { useLoad } from "@/hooks"
import { LoadError } from "@/components/errors"
import { ResultBadge } from "@/components/result-badge"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { buttonVariants } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from "@/components/ui/empty"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { cn } from "@/lib/utils"

const PAGE = 25
const ALL = "all"

const FILTER_ITEMS = [{ value: ALL, label: "All results" }, ...Object.entries(RESULT_LABEL).map(([value, label]) => ({ value, label }))]

const NUM = "text-right tabular-nums whitespace-nowrap"

function Facts({ pairs }: { pairs: Array<[string, ReactNode]> }) {
  return (
    <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2">
      {pairs
        .filter(([, v]) => v != null && v !== "")
        .map(([k, v]) => (
          <div key={k} className="flex min-w-0 flex-col gap-0.5">
            <dt className="text-sm text-muted-foreground">{k}</dt>
            <dd className="text-sm break-words">{v}</dd>
          </div>
        ))}
    </dl>
  )
}

function HistoryList({ route }: { route: Route }) {
  const result = route.query.get("result") ?? ""
  const page = Math.max(1, parseInt(route.query.get("page") ?? "1", 10) || 1)
  const filterId = useId()
  const { state, reload } = useLoad(async () => {
    const q = new URLSearchParams({ limit: String(PAGE), offset: String((page - 1) * PAGE) })
    if (result) q.set("result", result)
    return get(`/imports?${q}`, decodePage)
  }, `${result}|${page}`)

  useEffect(() => {
    document.title = "History | Card ingest"
  }, [])

  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-2xl font-semibold">History</h1>
      <div className="flex items-center gap-3">
        <Label htmlFor={filterId}>Result</Label>
        <Select
          items={FILTER_ITEMS}
          value={result || ALL}
          onValueChange={(v) => {
            location.hash = listHref("history", { result: v === ALL ? "" : String(v) })
          }}
        >
          <SelectTrigger id={filterId} className="min-w-44">
            <SelectValue />
          </SelectTrigger>
          <SelectContent alignItemWithTrigger={false}>
            <SelectGroup>
              {FILTER_ITEMS.map((o) => (
                <SelectItem key={o.value} value={o.value}>
                  {o.label}
                </SelectItem>
              ))}
            </SelectGroup>
          </SelectContent>
        </Select>
      </div>
      <div aria-live="polite">
        {state.kind === "loading" ? (
          <div className="flex flex-col gap-2" role="status" aria-label="Loading">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : state.kind === "error" ? (
          <LoadError message={`Could not load the history. ${state.message}`} onRetry={reload} />
        ) : state.data.items.length === 0 ? (
          <Empty className="border">
            <EmptyHeader>
              <EmptyTitle>{result ? "No imports with this result." : "No imports yet."}</EmptyTitle>
              {result ? null : <EmptyDescription>Insert a card to start one.</EmptyDescription>}
            </EmptyHeader>
          </Empty>
        ) : (
          <HistoryTable items={state.data.items} total={state.data.total} result={result} page={page} />
        )}
      </div>
    </div>
  )
}

function HistoryTable({ items, total, result, page }: { items: ImportRecord[]; total: number; result: string; page: number }) {
  const first = (page - 1) * PAGE + 1
  const last = first + items.length - 1
  const pages = Math.ceil(total / PAGE)
  return (
    <div className="flex flex-col gap-4">
      <Card className="hidden py-0 md:flex">
        <Table>
          <caption className="sr-only">Past imports, newest first</caption>
          <TableHeader>
            <TableRow>
              <TableHead>Started</TableHead>
              <TableHead>Card</TableHead>
              <TableHead className={NUM}>Files</TableHead>
              <TableHead className={NUM}>Size</TableHead>
              <TableHead className={NUM}>Duration</TableHead>
              <TableHead>Result</TableHead>
              <TableHead>Folder</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((r) => (
              <TableRow key={r.id}>
                <TableCell className="whitespace-nowrap">
                  <a href={detailHref("history", r.id)} className="underline underline-offset-4">
                    {when(r.started_at)}
                  </a>
                </TableCell>
                <TableCell>
                  <span className="block">{cardName(r)}</span>
                  {r.serial ? <span className="block text-xs text-muted-foreground">serial {r.serial}</span> : null}
                </TableCell>
                <TableCell className={NUM}>{r.files}</TableCell>
                <TableCell className={NUM}>{bytes(r.bytes)}</TableCell>
                <TableCell className={NUM}>{r.duration_s != null ? duration(r.duration_s) : ""}</TableCell>
                <TableCell>
                  <ResultBadge result={r.result} state={r.state} />
                </TableCell>
                <TableCell className="font-mono text-xs break-all whitespace-normal">{r.target_path || "No folder"}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Card>

      <ul className="flex flex-col gap-3 md:hidden">
        {items.map((r) => (
          <li key={r.id}>
            <Card>
              <CardHeader>
                <CardTitle className="flex items-start justify-between gap-3">
                  <a href={detailHref("history", r.id)} className="inline-flex min-h-11 items-center underline underline-offset-4">
                    {when(r.started_at)}
                  </a>
                  <ResultBadge result={r.result} state={r.state} />
                </CardTitle>
              </CardHeader>
              <CardContent className="flex flex-col gap-2">
                <p className="text-sm">
                  {cardName(r)}
                  {r.serial ? <span className="text-muted-foreground">, serial {r.serial}</span> : null}
                </p>
                <p className="text-sm text-muted-foreground tabular-nums">
                  <span className="whitespace-nowrap">{r.files} files</span>, <span className="whitespace-nowrap">{bytes(r.bytes)}</span>
                  {r.duration_s != null ? (
                    <>
                      , <span className="whitespace-nowrap">{duration(r.duration_s)}</span>
                    </>
                  ) : null}
                </p>
                <p className="font-mono text-xs break-all">{r.target_path || "No folder"}</p>
              </CardContent>
            </Card>
          </li>
        ))}
      </ul>

      <nav className="flex items-center justify-between gap-3" aria-label="Pages">
        {page > 1 ? (
          <a className={buttonVariants({ variant: "outline" })} href={listHref("history", { result, page: page - 1 > 1 ? page - 1 : undefined })}>
            Newer
          </a>
        ) : (
          <span />
        )}
        <span className="text-sm text-muted-foreground tabular-nums">
          {first} to {last} of {total}
        </span>
        {page < pages ? (
          <a className={buttonVariants({ variant: "outline" })} href={listHref("history", { result, page: page + 1 })}>
            Older
          </a>
        ) : (
          <span />
        )}
      </nav>
    </div>
  )
}

function Detail({ r }: { r: ImportDetail }) {
  useEffect(() => {
    document.title = `${cardName(r)} | Card ingest`
  }, [r])
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold break-words">{cardName(r)}</h1>
        <ResultBadge result={r.result} state={r.state} />
      </div>
      {r.error && r.result !== "already_imported" ? (
        <Alert variant="danger">
          <AlertTitle>Error</AlertTitle>
          <AlertDescription>{r.error}</AlertDescription>
        </Alert>
      ) : null}
      <Card>
        <CardContent>
          <Facts
            pairs={[
              ["Started", when(r.started_at)],
              ["Finished", when(r.finished_at)],
              ["Duration", r.duration_s != null ? duration(r.duration_s) : ""],
              ["Device", r.device],
              ["Serial", r.serial],
              ["Camera", r.camera],
              ["File system", r.fs_type],
              ["Files", String(r.files)],
              ["Size", bytes(r.bytes)],
              ["Files left out by the filters", r.excluded ? String(r.excluded) : ""],
              ["Folder on the NAS", r.target_path],
              ["Partial copy kept at", r.incomplete_path],
            ]}
          />
        </CardContent>
      </Card>
      {r.result === "already_imported" ? (
        <p className="text-sm text-muted-foreground">
          Nothing was copied. The card was recognised by its file names, sizes and times, and every file of the earlier import is still in the target. The content of the
          card was not compared.
        </p>
      ) : null}
      {r.warnings.length ? (
        <Card>
          <CardHeader>
            <CardTitle>
              <h2>Warnings</h2>
            </CardTitle>
          </CardHeader>
          <CardContent>
            <ul className="flex list-disc flex-col gap-1 pl-5 text-sm">
              {r.warnings.map((w, i) => (
                <li key={`${i}-${w}`}>{w}</li>
              ))}
            </ul>
          </CardContent>
        </Card>
      ) : null}
      {r.file_errors.length ? (
        <Card>
          <CardHeader>
            <CardTitle>
              <h2>Files with errors ({r.file_errors.length})</h2>
            </CardTitle>
          </CardHeader>
          <CardContent>
            <Table className="max-md:block">
              <TableHeader className="max-md:sr-only">
                <TableRow>
                  <TableHead>File</TableHead>
                  <TableHead>Error</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody className="max-md:block">
                {r.file_errors.map((f, i) => (
                  <TableRow key={`${i}-${f.path}`} className="max-md:flex max-md:flex-col max-md:gap-1 max-md:py-3">
                    <TableCell className="font-mono text-xs break-all whitespace-normal max-md:p-0">{f.path}</TableCell>
                    <TableCell className="whitespace-normal max-md:p-0">{f.error}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      ) : null}
      {r.manifest_entries > 0 ? (
        <p>
          <a
            className={buttonVariants({ variant: "outline" })}
            href={`/api/imports/${encodeURIComponent(r.id)}/manifest`}
            download={`manifest-${r.id}.json`}
          >
            <DownloadIcon data-icon="inline-start" />
            Download manifest
          </a>
        </p>
      ) : null}
    </div>
  )
}

function HistoryDetail({ id }: { id: string }) {
  const { state, reload } = useLoad(() => get(`/imports/${encodeURIComponent(id)}`, decodeImportDetail), id)
  return (
    <div className="flex flex-col gap-4">
      <p>
        <a href="#/history" className="inline-flex min-h-6 items-center text-sm underline underline-offset-4 max-sm:min-h-11">
          All imports
        </a>
      </p>
      <div aria-live="polite" className={cn(state.kind === "loading" && "min-h-24")}>
        {state.kind === "loading" ? (
          <div role="status" aria-label="Loading" className="flex flex-col gap-3">
            <Skeleton className="h-8 w-1/2" />
            <Skeleton className="h-40 w-full" />
          </div>
        ) : state.kind === "error" ? (
          <LoadError message={state.status === 404 ? "This import does not exist." : `Could not load the import. ${state.message}`} onRetry={reload} />
        ) : (
          <Detail r={state.data} />
        )}
      </div>
    </div>
  )
}

export function HistoryView({ route }: { route: Route }) {
  return route.id ? <HistoryDetail id={route.id} /> : <HistoryList route={route} />
}

