import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { Bootstrap } from "./bootstrap"
import type { SetupInput, SetupRequest, SetupState } from "./setup"
import type { ExecutionMode, WorkerRequest } from "./protocol"
import type { SandboxRequest } from "./sandbox-request"

const ready: SetupState = {
  complete: true, provider: "openai", model: "sample", execution: "local", endpoint: "", region: "us-west",
  tracing: false, credentials: ["openai"], logfireAvailable: false, catalogs: { openai: ["sample"] },
}

async function render(request: SetupRequest, resume?: string, execution?: ExecutionMode) {
  const opened: { folder: string; resume?: string; mode?: ExecutionMode }[] = []
  const sent: WorkerRequest[] = []
  const requests: SetupInput[] = []
  const sandbox: SandboxRequest[] = []
  let exited = false
  const start = Promise.withResolvers<void>()
  const terminal = await testRender(
    <Bootstrap workspace="/work" resume={resume} execution={execution}
      requestFor={() => async (input, signal) => {
        requests.push(input)
        await start.promise
        return request(input, signal)
      }}
      workerFor={(folder, resume, mode) => receive => {
        opened.push({ folder, resume, mode })
        receive({ type: "status", phase: "idle" })
        return { async send(input) { sent.push(input) }, async close() {} }
      }}
      connectSandbox={() => ({
        async request(input) {
          sandbox.push(input)
          return input.action === "local" ? { mode: "local" } : {
            project: "/work", source: "Unconfigured", preferred: "cipher-base", allowed: false,
            destination: "", pins: {}, region: "", profile: "", override: "",
          }
        },
        close() {},
      })}
      onExit={() => { exited = true }}
    />,
    { width: resume ? 120 : 80, height: resume ? 40 : 24, exitOnCtrlC: false },
  )
  await act(async () => start.resolve())
  const keys = terminal.mockInput
  return {
    wait: (text: string) => terminal.waitForFrame(frame => frame.includes(text)),
    opened, sent, requests, sandbox, keys, exited: () => exited,
    enter: () => act(async () => { keys.pressEnter(); await Bun.sleep(1) }),
    back: () => act(async () => { keys.pressEscape(); await Bun.sleep(45) }),
    async close() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

test("no worker opens while checking settings or after cancelling the first launch", async () => {
  const status = Promise.withResolvers<SetupState>()
  const app = await render(() => status.promise)
  try {
    await app.wait("Checking private settings")
    expect(app.opened).toHaveLength(0)
    await act(async () => status.resolve({ ...ready, complete: false }))
    await app.wait("Choose a provider")
    await app.back()
    expect(app.exited()).toBe(true)
    expect(app.opened).toHaveLength(0)
    expect(app.requests).toEqual([{ action: "status" }])
  } finally { await app.close() }
})

test("a hanging refresh cannot block a fresh prompt and is aborted on exit", async () => {
  let pending: AbortSignal | undefined
  const app = await render(async (input, signal) => {
    if (input.action === "status") return ready
    pending = signal
    return new Promise(() => {})
  })
  try {
    await app.wait("■ Message Cipher")
    await app.keys.typeText("hello")
    await app.enter()
    expect(app.sent).toEqual([{ type: "prompt", text: "hello" }])
    expect(app.opened).toEqual([{ folder: "/work", resume: undefined, mode: undefined }])
    expect(app.requests.map(item => item.action)).toEqual(["status", "refresh"])
  } finally { await app.close() }
  expect(pending?.aborted).toBe(true)
})

test("explicit resume preserves saved execution unless a CLI override is given", async () => {
  for (const execution of [undefined, "microvm"] as const) {
    const app = await render(async input => {
      if (input.action === "refresh") throw new Error("unavailable")
      return ready
    }, "saved", execution)
    try {
      await app.wait("■ Message Cipher")
      expect(app.opened).toEqual([{ folder: "/work", resume: "saved", mode: execution }])
      expect(app.sent.every(item => item.type === "changes")).toBe(true)
    } finally { await app.close() }
  }
})

test("first AWS selection enters deployment settings before opening the requested chat", async () => {
  const app = await render(async input => input.action === "status" ? { ...ready, complete: false } :
    { ...ready, execution: input.execution ?? "local" }, "saved")
  try {
    for (const text of ["Choose a provider", "Unverified", "API key", "billable", "Skip"]) {
      await app.wait(text)
      await app.enter()
    }
    await app.wait("Choose where tools run")
    act(() => app.keys.pressArrow("down"))
    await app.enter()
    await app.wait("Use Local")
    expect(app.opened).toEqual([])
    expect(app.requests.at(-1)).toMatchObject({ action: "save", execution: "microvm" })
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.sandbox.map(item => item.action)).toEqual(["status", "local"])
    expect(app.opened).toEqual([{ folder: "/work", resume: "saved", mode: undefined }])
  } finally { await app.close() }
})

test("settings errors allow a retry before starting the terminal", async () => {
  let attempts = 0
  const app = await render(async () => {
    if (!attempts++) throw new Error("Private settings unavailable.")
    return ready
  })
  try {
    await app.wait("Enter retry")
    expect(app.opened).toHaveLength(0)
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.opened).toHaveLength(1)
  } finally { await app.close() }
})

test("cancelling first-launch AWS setup keeps the worker closed and offers a retry", async () => {
  const app = await render(async input => input.action === "status" ? { ...ready, complete: false } :
    { ...ready, execution: input.execution ?? "local" })
  try {
    for (const text of ["Choose a provider", "Unverified", "API key", "billable", "Skip"]) {
      await app.wait(text)
      await app.enter()
    }
    await app.wait("Choose where tools run")
    act(() => app.keys.pressArrow("down"))
    await app.enter()
    await app.wait("Use Local")
    await app.back()
    expect(app.opened).toHaveLength(0)
    await app.wait("Enter retry")
    await app.enter()
    await app.wait("Use Local")
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.opened).toHaveLength(1)
    expect(app.requests.filter(item => item.action === "verify")).toHaveLength(1)
  } finally { await app.close() }
})

test("relaunch after interrupted AWS setup resumes configuration unless overridden", async () => {
  for (const mode of [undefined, "local"] as const) {
    const app = await render(async () => ({ ...ready, execution: "microvm", sandboxPending: true }), undefined, mode)
    try {
      if (mode) {
        await app.wait("■ Message Cipher")
        expect(app.sandbox).toHaveLength(0)
      } else {
        expect(app.opened).toHaveLength(0)
        await app.wait("Use Local")
        await app.back()
        await app.wait("Enter retry")
        await app.back()
        expect(app.exited()).toBe(true)
        expect(app.opened).toHaveLength(0)
      }
    } finally { await app.close() }
  }
})
