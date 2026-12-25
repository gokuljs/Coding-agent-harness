import { expect, test } from "bun:test"
import type { WorkerEvent, WorkerRequest } from "./protocol"
import { deferredWorker } from "./worker"

const changes = { type: "changes" as const, files: [], truncated: false }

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
