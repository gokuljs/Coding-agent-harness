import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { Bootstrap } from "./bootstrap"
import { checkSettings } from "./setup-request"
import type { SetupInput, SetupRequest, SetupState } from "./setup"
import type { ExecutionMode, WorkerEvent, WorkerRequest } from "./protocol"
import type { SandboxRequest } from "./sandbox-request"

const ready: SetupState = {
  complete: true, provider: "openai", model: "sample", execution: "local", endpoint: "", region: "us-west",
  tracing: false, credentials: ["openai"], logfireAvailable: false, catalogs: { openai: ["sample"] },
}

async function render(request: SetupRequest, resume?: string, execution?: ExecutionMode, startup?: ReturnType<typeof checkSettings>,
  workspace = "/work", width = resume ? 120 : 80, controls?: { starting?: boolean; stop?: () => Promise<void> }) {
  const opened: { folder: string; resume?: string; mode?: ExecutionMode }[] = []
  const closed: string[] = []
  const workers: ((event: WorkerEvent) => void)[] = []
  const sent: WorkerRequest[] = []
  const requests: SetupInput[] = []
  const sandbox: SandboxRequest[] = []
  let exited = false
  const start = Promise.withResolvers<void>()
  const terminal = await testRender(
    <Bootstrap workspace={workspace} resume={resume} execution={execution} startup={startup}
      requestFor={() => async (input, signal) => {
        requests.push(input)
        await start.promise
        return request(input, signal)
      }}
      workerFor={(folder, resume, mode) => receive => {
        opened.push({ folder, resume, mode })
        workers.push(receive)
        if (!controls?.starting) receive({ type: "status", phase: "idle" })
        return { async send(input) { sent.push(input) }, async close() { closed.push(folder); await controls?.stop?.() } }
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
    { width, height: width === 60 ? 18 : width === 120 ? 36 : 24, exitOnCtrlC: false },
  )
  await act(async () => start.resolve())
  const keys = terminal.mockInput
  return {
    wait: (text: string) => terminal.waitForFrame(frame => frame.includes(text)),
    opened, closed, sent, requests, sandbox, keys, workers, exited: () => exited,
    enter: () => act(async () => { keys.pressEnter(); await Bun.sleep(1) }),
    back: () => act(async () => { keys.pressEscape(); await Bun.sleep(45) }),
    async close() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

for (const width of [60, 120]) test(`type and submit while settings load at ${width} columns`, async () => {
  const status = Promise.withResolvers<SetupState>()
  const app = await render(() => status.promise, undefined, undefined, undefined, process.cwd(), width)
  try {
    await app.wait("Checking private settings")
    await app.keys.typeText("first")
    await app.wait("first")
    await app.enter()
    await app.wait("Queued")
    await app.keys.typeText("second")
    expect(app.opened).toHaveLength(0)
    await act(async () => status.resolve(ready))
    await app.wait("second")
    expect(app.sent).toHaveLength(1)
    expect(app.sent[0]).toMatchObject({ type: "prompt", text: "first" })
  } finally { await app.close() }
})

test("startup consumes an early settings check once and retries failures with a new request", async () => {
  const startup = checkSettings(async () => { throw new Error("Private settings unavailable.") })
  // A quick read can finish before the renderer loads.
  await Bun.sleep(1)
  const app = await render(async () => ready, undefined, undefined, startup)
  try {
    await app.wait("Enter retry")
    expect(app.requests).toHaveLength(0)
    expect(app.opened).toHaveLength(0)
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.requests.map(item => item.action)).toEqual(["status", "refresh"])
  } finally { await app.close() }
})

test("exiting during the initial settings check cancels it without opening a worker", async () => {
  const startup = checkSettings(() => new Promise(() => {}))
  const app = await render(async () => ready, undefined, undefined, startup)
  try {
    await app.wait("Checking private settings")
    expect(app.requests).toHaveLength(0)
    expect(app.opened).toHaveLength(0)
  } finally { await app.close() }
  expect(startup.controller.signal.aborted).toBe(true)
})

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

test("reset stops all workers, aborts discovery and returns to setup without resuming the old chat", async () => {
  let refresh: AbortSignal | undefined
  const stop = Promise.withResolvers<void>()
  const app = await render(async (input, signal) => {
    if (input.action === "refresh" && !input.key) {
      refresh = signal
      return new Promise(() => {})
    }
    if (input.action === "reset_preview") return { ...ready, resetWarning: "3 saved patches across projects." }
    if (input.action === "reset") return { ...ready, complete: false, credentials: [] }
    return ready
  }, "old-session", undefined, undefined, "/work", 120, { stop: () => stop.promise })
  try {
    await app.wait("■ Message Cipher")
    act(() => app.keys.pressKey("\x0e"))
    await app.wait("■ Message Cipher")
    await app.keys.typeText("/reset")
    await app.enter()
    expect(await app.wait("y reset")).toContain("3 saved patches across projects.")
    expect(app.requests.map(r => r.action)).toEqual(["status", "refresh", "reset_preview"])
    await act(async () => { app.keys.pressKey("y"); await Bun.sleep(1) })
    await app.wait("Stopping workers")
    expect(app.requests.at(-1)?.action).toBe("reset_preview")
    expect(refresh?.aborted).toBe(true)
    expect(app.closed).toHaveLength(2)
    await act(async () => stop.resolve())
    await app.wait("Choose a provider")
    expect(app.closed).toHaveLength(2)
    expect(app.requests.at(-1)).toEqual({ action: "reset" })
    expect(app.sent.every(item => item.type === "changes")).toBe(true)
    await app.enter()
    await app.wait("Unverified")
    await app.enter()
    await app.wait("API key")
    await act(async () => { await app.keys.pasteBracketedText("new-private-key") })
    await app.enter()
    for (const text of ["billable", "Skip", "Choose where tools run"]) {
      await app.wait(text)
      await app.enter()
    }
    await app.wait("■ Message Cipher")
    expect(app.opened).toHaveLength(3)
    expect(app.opened.at(-1)?.resume).toBeUndefined()
    expect(JSON.stringify(app.sent)).not.toContain("new-private-key")
  } finally { await app.close() }
})

test("a failed reset needs another plain y before retrying", async () => {
  let attempts = 0
  const app = await render(async input => {
    if (input.action !== "reset") return ready
    if (!attempts++) throw new Error("Cannot clear settings")
    return { ...ready, complete: false }
  })
  try {
    await app.wait("■ Message Cipher")
    await app.keys.typeText("/reset")
    await app.enter()
    await app.wait("y reset")
    await act(async () => { app.keys.pressKey("y"); await Bun.sleep(1) })
    await app.wait("Cannot clear settings")
    expect(attempts).toBe(1)
    await app.enter()
    expect(attempts).toBe(1)
    await act(async () => { app.keys.pressKey("y"); await Bun.sleep(1) })
    await app.wait("Choose a provider")
    expect(attempts).toBe(2)
  } finally { await app.close() }
})

test("failed or cancelled reset previews never authorize deletion", async () => {
  let preview: AbortSignal | undefined
  const first = Promise.withResolvers<SetupState>()
  const app = await render(async (input, signal) => {
    if (input.action !== "reset_preview") return ready
    if (preview) throw new Error("History unavailable.")
    preview = signal
    return first.promise
  })
  try {
    await app.wait("■ Message Cipher")
    await app.keys.typeText("/reset")
    await app.enter()
    await app.wait("Checking saved work")
    act(() => app.keys.pressKey("y"))
    await app.back()
    expect(preview?.aborted).toBe(true)
    await app.wait("■ Message Cipher")
    await app.keys.typeText("/reset")
    await app.enter()
    await act(async () => first.resolve(ready))
    const error = await app.wait("History unavailable.")
    expect(error).not.toContain("y reset")
    act(() => app.keys.pressKey("y"))
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.closed).toHaveLength(0)
    expect(app.requests.some(r => r.action === "reset")).toBe(false)
  } finally { await app.close() }
})

test("a failed worker shutdown cancels reset before removing data", async () => {
  const app = await render(async () => ready, undefined, undefined, undefined, "/work", 80,
    { stop: async () => { throw new Error("worker still active") } })
  try {
    await app.wait("■ Message Cipher")
    await app.keys.typeText("/reset")
    await app.enter()
    await app.wait("y reset")
    await act(async () => { app.keys.pressKey("y"); await Bun.sleep(1) })
    await app.wait("Exit and restart")
    await app.enter()
    act(() => app.keys.pressKey("y"))
    expect(app.closed).toHaveLength(1)
    expect(app.requests.some(r => r.action === "reset")).toBe(false)
  } finally { await app.close() }
})

test("a queued startup prompt cannot run while resetting or return after setup", async () => {
  const status = Promise.withResolvers<SetupState>()
  const app = await render(async input => input.action === "status" ? status.promise : ready,
    undefined, undefined, undefined, process.cwd(), 80, { starting: true })
  try {
    await app.wait("Checking private settings")
    await app.keys.typeText("old draft")
    await app.enter()
    await app.wait("Queued")
    await act(async () => status.resolve(ready))
    expect(app.opened).toHaveLength(1)
    await app.keys.typeText("/reset")
    await app.enter()
    await app.wait("y reset")
    act(() => app.workers[0]({ type: "status", phase: "idle" }))
    expect(app.sent).toEqual([])
    await act(async () => { app.keys.pressKey("y"); await Bun.sleep(1) })
    await app.wait("Choose a provider")
    act(() => app.workers[0]({ type: "status", phase: "idle" }))
    for (const text of ["Choose a provider", "Unverified", "API key", "billable", "Skip", "Choose where tools run"]) {
      await app.wait(text)
      await app.enter()
    }
    act(() => app.workers[1]({ type: "status", phase: "idle" }))
    expect(await app.wait("■ Message Cipher")).not.toContain("old draft")
    expect(app.sent).toEqual([])
  } finally { await app.close() }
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

test("an explicit AWS launch checks for images before starting a worker with local defaults", async () => {
  const app = await render(async () => ({ ...ready, sandboxConfigured: false }), undefined, "microvm")
  try {
    await app.wait("Use Local")
    expect(app.opened).toEqual([])
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.opened[0].mode).toBe("local")
  } finally { await app.close() }
})
