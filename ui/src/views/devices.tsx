import { useCallback, useEffect, useRef, useState } from "react"
import { PlusIcon } from "lucide-react"
import { announce } from "@/lib/announce"
import { get, message, send } from "@/lib/api"
import { bytes } from "@/lib/format"
import { decodeDevices, decodeRule, type Device } from "@/lib/types"
import { LoadError, Notice } from "@/components/errors"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from "@/components/ui/empty"
import { Spinner } from "@/components/ui/spinner"
import { Skeleton } from "@/components/ui/skeleton"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"

function statusText(d: Device): string {
  if (d.in_use_by_import) return "Being imported now"
  return d.allowed ? "On the allow-list. Cards in it are imported." : "Not on the allow-list. This device is ignored."
}

// What the button will add, as the service says it. A rule by path matches every card that is put into that device.
function ruleText(d: Device): string {
  const rule = d.rule
  if (rule?.serial) return `Matches serial ${rule.serial}`
  const path = rule?.path ?? d.path
  return `Matches path ${path}, so every card put into this device is imported`
}

export function DeviceCard({ d, busy, onAllow }: { d: Device; busy: boolean; onAllow: (d: Device) => void }) {
  const facts: Array<[string, string]> = [
    ["Size", bytes(d.size)],
    ["Bus", d.bus],
    ["Removable", d.removable ? "Yes" : "No"],
    ["Serial", d.serial || "None"],
  ]
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2 className="text-base font-medium break-all">{d.path}</h2>
        </CardTitle>
        <CardDescription>{statusText(d)}</CardDescription>
        <CardAction>{d.allowed ? <Badge variant="success">Allowed</Badge> : <Badge variant="secondary">Ignored</Badge>}</CardAction>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <dl className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-4">
          {facts.map(([k, v]) => (
            <div key={k} className="flex min-w-0 flex-col gap-0.5">
              <dt className="text-sm text-muted-foreground">{k}</dt>
              <dd className="text-sm break-all">{v}</dd>
            </div>
          ))}
        </dl>
        {d.partitions.length ? (
          <>
            {/* The wrapper, not the table, is hidden on a phone: the table's own container would stay as an empty flex item and add a gap. */}
            <div className="max-sm:hidden">
              <Table>
                <caption className="sr-only">Partitions of {d.path}</caption>
                <TableHeader>
                  <TableRow>
                    <TableHead>Partition</TableHead>
                    <TableHead className="text-right">Size</TableHead>
                    <TableHead>File system</TableHead>
                    <TableHead>Label</TableHead>
                    <TableHead>Import</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.partitions.map((p) => (
                    <TableRow key={p.path}>
                      <TableCell className="font-mono text-xs">{p.path}</TableCell>
                      <TableCell className="text-right whitespace-nowrap tabular-nums">{bytes(p.size)}</TableCell>
                      <TableCell>{p.fs_type || "Unknown"}</TableCell>
                      <TableCell>{p.label || "None"}</TableCell>
                      <TableCell>{p.supported ? "Supported" : "Not supported"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
            <ul className="flex flex-col gap-2 sm:hidden" aria-label={`Partitions of ${d.path}`}>
              {d.partitions.map((p) => (
                <li key={p.path} className="rounded-lg border p-3 text-sm">
                  <p className="font-mono text-xs break-all">{p.path}</p>
                  <p className="mt-1 tabular-nums">
                    <span className="whitespace-nowrap">{bytes(p.size)}</span>, {p.fs_type || "Unknown"}, label {p.label || "none"}
                  </p>
                  <p className="text-muted-foreground">{p.supported ? "Supported" : "Not supported"}</p>
                </li>
              ))}
            </ul>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">No partitions found.</p>
        )}
        {d.allowed ? null : (
          <div className="flex flex-col items-start gap-2">
            <Button data-fk={`allow-${d.name}`} disabled={busy} onClick={() => onAllow(d)}>
              {busy ? <Spinner data-icon="inline-start" /> : <PlusIcon data-icon="inline-start" />}
              {busy ? "Adding" : "Add to allow-list"}
            </Button>
            <p className="text-sm text-muted-foreground">{ruleText(d)}</p>
          </div>
        )}
      </CardContent>
    </Card>
  )
}

export function DevicesView() {
  const [items, setItems] = useState<Device[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const sig = useRef("")
  const noticeRef = useRef<HTMLDivElement>(null)

  const load = useCallback(async () => {
    try {
      const data = await get("/devices", decodeDevices)
      setError(null)
      const s = JSON.stringify(data)
      if (s !== sig.current) {
        sig.current = s
        setItems(data)
      }
    } catch (e) {
      setError(`Could not load devices. ${message(e)}`)
    }
  }, [])

  useEffect(() => {
    document.title = "Devices | Card ingest"
    let live = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const tick = async () => {
      await load()
      if (live) timer = setTimeout(() => void tick(), 3000)
    }
    void tick()
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [load])

  async function allow(d: Device) {
    setBusy(d.name)
    try {
      const rule = await send("POST", "/devices/allow", { name: d.name }, decodeRule)
      const what = rule.serial ? `serial ${rule.serial}` : rule.path ? `path ${rule.path}` : "this device"
      const text = `${d.path} was added to the allow-list by ${what}.`
      setNotice(text)
      announce(text)
    } catch (e) {
      setNotice(`Could not add ${d.path}: ${message(e)}`)
    }
    setBusy(null)
    sig.current = ""
    await load()
    noticeRef.current?.focus()
  }

  return (
    <div className="flex flex-col gap-4">
      <h1 className="text-2xl font-semibold">Devices</h1>
      {notice ? (
        <div ref={noticeRef} tabIndex={-1} className="outline-none">
          <Notice>{notice}</Notice>
        </div>
      ) : null}
      {error ? <LoadError message={error} /> : null}
      {items === null ? (
        error ? null : <Skeleton className="h-48 w-full" />
      ) : items.length === 0 ? (
        <Empty className="border">
          <EmptyHeader>
            <EmptyTitle>No removable media seen.</EmptyTitle>
            <EmptyDescription>Insert a card and this list updates within a few seconds.</EmptyDescription>
          </EmptyHeader>
        </Empty>
      ) : (
        <div className="flex flex-col gap-4">
          {items.map((d) => (
            <DeviceCard key={d.name} d={d} busy={busy === d.name} onAllow={(x) => void allow(x)} />
          ))}
        </div>
      )}
    </div>
  )
}
