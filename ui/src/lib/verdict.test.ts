import { describe, expect, it } from "vitest"
import type { ImportRecord, Job, Medium, Status } from "@/lib/types"
import { decodeStatus } from "@/lib/types"
import { SCAN_STALE_S, STALE_MS, verdict, type Conn, type Verdict } from "@/lib/verdict"

const NOW = 1_000_000

function imp(result: string | null, extra: Partial<ImportRecord> = {}): ImportRecord {
  return {
    id: `id-${result ?? "none"}`,
    state: result ? "done" : "copying",
    started_at: null,
    finished_at: null,
    device: "/dev/sdb",
    label: null,
    serial: null,
    camera: null,
    fs_type: null,
    files: 3,
    bytes: 10,
    duration_s: 1,
    result,
    target_path: null,
    incomplete_path: null,
    error: null,
    warnings: [],
    excluded: 0,
    ...extra,
  }
}

function card(device: string, record: ImportRecord | null, extra: Partial<Medium> = {}): Medium {
  return { device, label: null, serial: "S", allowed: true, in_use: false, import: record, error: null, ...extra }
}

function job(state: string): Job {
  return {
    id: `j-${state}`,
    state,
    device: "/dev/sdb",
    label: null,
    serial: null,
    files_total: 1,
    files_done: 0,
    bytes_total: 1,
    bytes_done: 0,
    bytes_verified: 0,
    eta_seconds: null,
    started_at: null,
  }
}

function status(media: Medium[], jobs: Job[] = []): Status {
  return { state: "idle", jobs, last: null, media, config_error: null, scan_age_s: 1, now: null }
}

function say(media: Medium[], jobs: Job[] = [], conn: Conn = "ok", age = 0): Verdict {
  return verdict({ conn, status: status(media, jobs), receivedAt: NOW - age, now: NOW })
}

describe("every state", () => {
  it("loading is never safe", () => {
    const v = verdict({ conn: "loading", status: null, receivedAt: null, now: NOW })
    expect(v.kind).toBe("loading")
    expect(v.safe).toBe(false)
  })

  it("loading with an old status in memory is never safe", () => {
    const v = verdict({ conn: "loading", status: status([card("/dev/sdb", imp("verified"))]), receivedAt: NOW, now: NOW })
    expect(v.kind).toBe("loading")
    expect(v.safe).toBe(false)
  })

  it("lost is never safe, whatever was known", () => {
    const v = verdict({ conn: "lost", status: status([card("/dev/sdb", imp("verified"))]), receivedAt: NOW, now: NOW })
    expect(v.kind).toBe("lost")
    expect(v.safe).toBe(false)
    expect(v.headline).toMatch(/Connection lost/)
    expect(v.detail).toMatch(/Last known: no import running/)
  })

  it("lost without any status says so and is not safe", () => {
    const v = verdict({ conn: "lost", status: null, receivedAt: null, now: NOW })
    expect(v.kind).toBe("lost")
    expect(v.safe).toBe(false)
  })

  it("lost remembers the jobs that were running", () => {
    const v = verdict({ conn: "lost", status: status([], [job("copying"), job("verifying")]), receivedAt: NOW, now: NOW })
    expect(v.detail).toMatch(/1 copying, 1 checking files/)
  })

  it("a stale answer counts as lost even though the connection looks fine", () => {
    const v = say([card("/dev/sdb", imp("verified"))], [], "ok", STALE_MS + 1)
    expect(v.kind).toBe("lost")
    expect(v.safe).toBe(false)
  })

  it("an answer at the edge of the limit is still fresh", () => {
    expect(say([card("/dev/sdb", imp("verified"))], [], "ok", STALE_MS).safe).toBe(true)
  })

  it("an ok connection that never received an answer is not safe", () => {
    const v = verdict({ conn: "ok", status: status([card("/dev/sdb", imp("verified"))]), receivedAt: null, now: NOW })
    expect(v.safe).toBe(false)
    expect(v.kind).toBe("lost")
  })

  it("busy beats everything else", () => {
    const v = say([card("/dev/sdb", imp("verified"))], [job("copying")])
    expect(v.kind).toBe("busy")
    expect(v.tone).toBe("wait")
    expect(v.safe).toBe(false)
    expect(v.headline).toBe("Do not remove the card")
    expect(v.detail).toBe("Copying files to the NAS.")
  })

  it("every job state keeps the page busy and never safe", () => {
    for (const state of ["queued", "preparing", "copying", "verifying", "finalizing", "something-new"]) {
      const v = say([card("/dev/sdb", imp("verified"))], [job(state)])
      expect(v.safe, state).toBe(false)
      expect(v.kind, state).toBe("busy")
    }
  })

  it("several jobs say how many and in which state", () => {
    const v = say([], [job("copying"), job("queued")])
    expect(v.headline).toBe("Do not remove any card")
    expect(v.detail).toBe("2 imports are running: 1 copying, 1 waiting.")
  })

  it("a card that was detected but has no import yet is waiting", () => {
    const v = say([card("/dev/sdb", null)])
    expect(v.kind).toBe("waiting")
    expect(v.tone).toBe("wait")
    expect(v.safe).toBe(false)
    expect(v.headline).toMatch(/Do not remove \/dev\/sdb yet/)
  })

  it("a card whose import is still without a result is waiting, not safe", () => {
    expect(say([card("/dev/sdb", imp(null))]).safe).toBe(false)
  })

  it("nothing in is idle and never safe", () => {
    const v = say([])
    expect(v.kind).toBe("idle")
    expect(v.tone).toBe("idle")
    expect(v.safe).toBe(false)
    expect(v.headline).toBe("Waiting for a card")
  })

  it("a verified card is safe and named", () => {
    const v = say([card("/dev/sdb", imp("verified", { label: "EOS_R5" }))])
    expect(v.kind).toBe("safe")
    expect(v.safe).toBe(true)
    expect(v.headline).toBe("Verified. Safe to remove EOS_R5 (/dev/sdb).")
    expect(v.detail).toMatch(/Every selected file/)
  })

  it("an already imported card says how it was recognised", () => {
    const v = say([card("/dev/sdb", imp("already_imported", { label: "EOS" }))])
    expect(v.safe).toBe(true)
    expect(v.headline).toBe("Already imported. Safe to remove EOS (/dev/sdb).")
    expect(v.detail).toMatch(/file names, sizes and times/)
    expect(v.detail).toMatch(/content was not compared/i)
  })

  it("verified plus already imported is safe for both without a lead", () => {
    const v = say([card("/dev/sdb", imp("verified", { label: "A" })), card("/dev/sdc", imp("already_imported", { label: "B" }))])
    expect(v.safe).toBe(true)
    expect(v.headline).toBe("Safe to remove A (/dev/sdb), B (/dev/sdc).")
  })

  it("each bad result names the card and tells the user to keep it", () => {
    expect(say([card("/dev/sdb", imp("failed", { error: "Disk full." }))]).headline).toBe("Import failed. Keep /dev/sdb.")
    expect(say([card("/dev/sdb", imp("failed", { error: "Disk full." }))]).detail).toBe("Disk full.")
    expect(say([card("/dev/sdb", imp("aborted", { label: "X" }))]).headline).toMatch(/Nothing was imported from X \(\/dev\/sdb\)/)
    expect(say([card("/dev/sdb", imp("interrupted", { label: "X" }))]).headline).toMatch(/Keep X \(\/dev\/sdb\)/)
    for (const r of ["failed", "aborted", "interrupted"]) {
      const v = say([card("/dev/sdb", imp(r))])
      expect(v.kind).toBe("bad")
      expect(v.tone).toBe("bad")
      expect(v.safe).toBe(false)
    }
  })

  it("a result this page does not know is bad, never safe", () => {
    const v = say([card("/dev/sdb", imp("teleported"))])
    expect(v.kind).toBe("bad")
    expect(v.safe).toBe(false)
  })

  it("a card whose import could not be started is a warning, never safe", () => {
    const v = say([card("/dev/sdb", null, { error: "The import could not be started (disk is full)." })])
    expect(v.safe).toBe(false)
    expect(v.kind).toBe("bad")
    expect(v.headline).toMatch(/\/dev\/sdb was not imported/)
    expect(v.detail).toMatch(/disk is full/)
  })

  it("an error on a card with a good import still wins over the green state", () => {
    expect(say([card("/dev/sdb", imp("verified"), { error: "History cannot be written." })]).safe).toBe(false)
  })
})

describe("several cards", () => {
  it("a failed card is not called safe because another card verified later", () => {
    const v = say([card("/dev/sdb", imp("failed", { id: "a", label: "EOS_A" })), card("/dev/sdc", imp("verified", { id: "b", label: "EOS_B" }))])
    expect(v.safe).toBe(false)
    expect(v.tone).toBe("bad")
    expect(v.headline).toMatch(/Keep EOS_A \(\/dev\/sdb\)/)
    expect(v.items.map((i) => i.rec?.id)).toEqual(["a", "b"])
  })

  it("two cards that both failed are both named", () => {
    const v = say([card("/dev/sdb", imp("failed")), card("/dev/sdc", imp("interrupted"))])
    expect(v.tone).toBe("bad")
    expect(v.headline).toMatch(/\/dev\/sdb, \/dev\/sdc/)
  })

  it("a waiting card holds back a verified one", () => {
    const v = say([card("/dev/sdb", imp("verified")), card("/dev/sdc", null)])
    expect(v.safe).toBe(false)
    expect(v.kind).toBe("waiting")
  })

  it("the green verdict goes when the verified card is pulled", () => {
    expect(say([]).safe).toBe(false)
  })
})

describe("readers and disks that are not importable", () => {
  it("a card in a reader that is not allowed does not inherit the green verdict", () => {
    const v = say([card("/dev/sdd", null, { allowed: false, label: "NEW" })])
    expect(v.safe).toBe(false)
    expect(v.detail).toMatch(/NEW \(\/dev\/sdd\) is not on the allow-list/)
  })

  it("a stranger is listed and does not change the verdict of a verified card", () => {
    const v = say([card("/dev/sdb", imp("verified", { label: "A" })), card("/dev/sdd", null, { allowed: false })])
    expect(v.safe).toBe(true)
    expect(v.strangers.map((m) => m.device)).toEqual(["/dev/sdd"])
  })

  it("a disk the host uses is a note: not bad, not waited for, does not hide a verified card", () => {
    const v = say([card("/dev/sda", null, { label: "BOOT", in_use: true }), card("/dev/sdb", imp("verified", { label: "EOS" }))])
    expect(v.safe).toBe(true)
    expect(v.tone).toBe("safe")
    expect(v.inUse.map((m) => m.device)).toEqual(["/dev/sda"])
    expect(v.items.map((i) => i.medium.device)).toEqual(["/dev/sdb"])
  })

  it("a disk the host uses alone leaves the page idle, not red", () => {
    const v = say([card("/dev/sda", null, { in_use: true })])
    expect(v.tone).toBe("idle")
    expect(v.safe).toBe(false)
    expect(v.inUse.map((m) => m.device)).toEqual(["/dev/sda"])
  })

  it("a failed card is still bad when a host disk is also listed", () => {
    const v = say([card("/dev/sda", null, { in_use: true }), card("/dev/sdb", imp("failed"))])
    expect(v.tone).toBe("bad")
    expect(v.safe).toBe(false)
  })
})

describe("old services and announcements", () => {
  it("a status without the media list is idle", () => {
    const old: Status = { state: "idle", jobs: [], last: imp("verified"), media: [], config_error: null, scan_age_s: 1, now: null }
    expect(verdict({ conn: "ok", status: old, receivedAt: NOW, now: NOW }).safe).toBe(false)
  })

  it("an answer from a service that has no media list is idle, never green", () => {
    const old = decodeStatus({ state: "idle", jobs: [], last: { id: "1", result: "verified", label: "EOS" }, scan_age_s: 1 })
    const v = verdict({ conn: "ok", status: old, receivedAt: NOW, now: NOW })
    expect(v.kind).toBe("idle")
    expect(v.safe).toBe(false)
  })

  it("a failed card says why, keeps its place in the list and is never called safe", () => {
    const v = say([
      card("/dev/sdb", imp("failed", { id: "a", label: "EOS_A", error: "No files on the medium match the source settings." })),
      card("/dev/sdc", imp("verified", { id: "b", label: "EOS_B" })),
    ])
    expect(v.headline).not.toMatch(/Safe to remove/)
    expect(v.detail).toMatch(/No files on the medium/)
    expect(v.items.map((i) => i.medium.device)).toEqual(["/dev/sdb", "/dev/sdc"])
  })

  it("the filters note does not weaken the sentence about copied files", () => {
    expect(say([card("/dev/sdb", imp("verified", { excluded: 12 }))]).detail).toMatch(/Every selected file/)
  })

  it("the key changes when the cards or results change, so that the page announces it", () => {
    const a = say([card("/dev/sdb", imp("verified", { id: "1" }))]).key
    const b = say([card("/dev/sdb", imp("verified", { id: "2" }))]).key
    const c = say([card("/dev/sdb", imp("failed", { id: "2" }))]).key
    expect(new Set([a, b, c]).size).toBe(3)
  })

  it("safe is true only for the safe kind", () => {
    const samples: Verdict[] = [
      say([]),
      say([card("/dev/sdb", null)]),
      say([card("/dev/sdb", imp("failed"))]),
      say([], [job("copying")]),
      say([], [], "lost"),
      say([card("/dev/sdb", imp("verified"))]),
    ]
    for (const v of samples) expect(v.safe).toBe(v.kind === "safe")
  })
})

describe("a scan of the readers that is stuck", () => {
  const verified = [card("/dev/sdb", imp("verified"), { label: "EOS_R5" })]
  const withAge = (scan_age_s: number | null, receivedAgo = 0, media = verified, jobs: Job[] = []): Verdict =>
    verdict({ conn: "ok", status: { ...status(media, jobs), scan_age_s }, receivedAt: NOW - receivedAgo, now: NOW })

  it("is safe while the list of devices is fresh", () => {
    expect(withAge(SCAN_STALE_S - 1).safe).toBe(true)
  })

  it("is not safe when the service says its device list is old, although the answer itself is fresh", () => {
    const v = withAge(SCAN_STALE_S + 1)
    expect(v.safe).toBe(false)
    expect(v.kind).toBe("stuck")
    expect(v.headline).toBe("The service cannot check the readers. Do not remove the card.")
  })

  it("counts the time since the answer came", () => {
    expect(withAge(SCAN_STALE_S - 2, 5000).kind).toBe("stuck")
  })

  it("is not safe when the service gives no age", () => {
    expect(withAge(null).safe).toBe(false)
  })

  it("does not hide a running import", () => {
    expect(withAge(30, 0, [], [job("copying")]).kind).toBe("busy")
  })

  it("is read from the answer of the service", () => {
    const s = decodeStatus({ state: "idle", jobs: [], last: null, media: [], config_error: null, scan_age_s: 3.5, now: "2026-12-16T10:00:00+00:00" })
    expect(s.scan_age_s).toBe(3.5)
    expect(s.now).toBe("2026-12-16T10:00:00+00:00")
    expect(decodeStatus({ state: "idle", jobs: [] }).scan_age_s).toBeNull()
  })
})
