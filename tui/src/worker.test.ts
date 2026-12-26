import { expect, test } from "bun:test"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import type { WorkerEvent, WorkerRequest } from "./protocol"
import { deferredWorker, preloadHistory } from "./worker"

const changes = { type: "changes" as const, files: [], truncated: false }

test("startup preloads only SQLite history and reuses it once for the launch folder", async () => {
  const state = mkdtempSync(join(tmpdir(), "cipher-history-"))
  const previous = process.env.XDG_STATE_HOME
  process.env.XDG_STATE_HOME = state
  try {
    const folders: string[] = []
    const read = async (folder: string) => { folders.push(folder); return [] }
    const ready = Promise.resolve({ complete: true })
    const empty = preloadHistory(read, "/one", ready)
    expect(folders).toEqual([])
    await empty("/one")
    expect(folders).toEqual(["/one"])

    mkdirSync(join(state, "cipher", "sessions"), { recursive: true, mode: 0o700 })
    const store = join(state, "cipher", "store")
    mkdirSync(store, { mode: 0o700 })
    folders.length = 0
    expect(preloadHistory(read, "/one", ready)).toBe(read)
    expect(folders).toEqual([])

    writeFileSync(join(store, "history.sqlite3"), "", { mode: 0o600 })
    const history = preloadHistory(read, "/one", ready)
    expect(folders).toEqual(["/one"])
    await history("/one")
    expect(folders).toEqual(["/one"])
    await history("/one")
    expect(folders).toEqual(["/one", "/one"])

    folders.length = 0
    const changed = preloadHistory(read, "/one", ready)
    await changed("/two")
    await changed("/one")
    expect(folders).toEqual(["/one", "/two", "/one"])

    for (const status of [Promise.resolve({ complete: false }), Promise.reject(new Error("unavailable"))]) {
      folders.length = 0
      const retry = preloadHistory(read, "/one", status)
      await status.catch(() => {})
      await retry("/one")
      expect(folders).toEqual(["/one", "/one"])
    }
  } finally {
    if (previous === undefined) delete process.env.XDG_STATE_HOME
    else process.env.XDG_STATE_HOME = previous
    rmSync(state, { recursive: true, force: true })
  }
})

test("the opening changes panel does not start a worker or reserve the project", async () => {
  const events: WorkerEvent[] = []
  const start = deferredWorker(() => { throw new Error("unexpected worker") }, async () => changes)
  const connection = start(e => events.push(e), () => {})
  await connection.send({ type: "changes" })
  expect(events).toEqual([{ type: "status", phase: "idle" }, changes])
  await connection.close()
})

test("a slow preview cannot overwrite the selected worker's actual worktree", async () => {
  const events: WorkerEvent[] = []
  const requests: WorkerRequest[] = []
  const waiting = Promise.withResolvers<typeof changes>()
  const start = deferredWorker(() => ({
    async send(request) { requests.push(request) }, async close() {},
  }), () => waiting.promise)
  const connection = start(e => events.push(e), () => {})
  const startup = connection.send({ type: "changes" })
  await connection.send({ type: "prompt", text: "hello" })
  await connection.send({ type: "changes" })
  waiting.resolve(changes)
  await startup
  expect(events).toEqual([{ type: "status", phase: "idle" }])
  expect(requests).toEqual([{ type: "prompt", text: "hello" }, { type: "changes" }])
  await connection.close()
})
