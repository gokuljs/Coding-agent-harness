import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { App } from "./app"
import type { WorkerEvent, WorkerRequest } from "./protocol"
import type { WorkerFactory } from "./sessions"
import type { SetupInput, SetupRequest, SetupState } from "./setup"

const setup: SetupState = {
  complete: true, provider: "openai", model: "original", endpoint: "", region: "us-west",
  execution: "local", tracing: true, credentials: ["openai"], logfireAvailable: true,
  catalogs: { openai: ["original"], anthropic: ["sonnet-test"] },
}

async function render(width = 80, height = 24) {
  const workers: { emit: (event: WorkerEvent) => void; sent: WorkerRequest[]; closed: boolean }[] = []
  const actions: SetupInput[] = []
  const request: SetupRequest = async input => {
    actions.push(input)
    return {
      ...setup, provider: input.provider ?? setup.provider, model: input.model ?? setup.model,
      tracing: input.tracing ?? setup.tracing,
    }
  }
  const workerFor: WorkerFactory = () => emit => {
    const worker = { emit, sent: [] as WorkerRequest[], closed: false }
    workers.push(worker)
    return {
      async send(input) { if (input.type !== "changes") worker.sent.push(input) },
      async close() { worker.closed = true },
    }
  }
  const props = { setup, requestFor: () => request, workerFor, workspace: "/repo", onExit() {} }
  const terminal = await testRender(<App {...props} />, { width, height, exitOnCtrlC: false })
  const keys = terminal.mockInput
  const wait = (text: string) => terminal.waitForFrame(frame => frame.includes(text))
  const enter = () => act(async () => { keys.pressEnter(); await Bun.sleep(1) })
  const open = (index: number) => act(() => {
    workers[index].emit({ type: "session_opened", id: String(index + 1).repeat(32), workspace: "/repo", model: "original" })
    workers[index].emit({ type: "status", phase: "idle" })
  })
  open(0)
  await wait("■ Message Cipher")
  return {
    workers, actions, keys, wait, enter, open,
    resize: (cols: number, rows: number) => act(() => terminal.resize(cols, rows)),
    back: () => act(async () => { keys.pressEscape(); await Bun.sleep(45) }),
    down: () => act(() => keys.pressArrow("down")),
    async submit(text: string) {
      await keys.typeText(text)
      await enter()
    },
    async close() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

test("Esc leaves settings on a narrow terminal and restores keyboard focus to the composer", async () => {
  const app = await render(120, 40)
  try {
    await app.submit("/settings")
    await app.wait("› Provider and model")
    app.resize(80, 24)
    app.down()
    expect(await app.wait("› Logfire tracing")).toContain("Esc")
    await app.back()
    await app.wait("■ Message Cipher")
    await app.submit("next request")
    expect(app.workers[0].sent).toEqual([{ type: "prompt", text: "next request" }])
    expect(app.actions.some(action => action.action === "save" || action.action === "trace")).toBe(false)
  } finally { await app.close() }
})

test("Skip disables Logfire on both live workers without sending a prompt", async () => {
  const app = await render()
  try {
    act(() => app.keys.pressKey("\x02"))
    await app.wait("▸ conversations")
    await app.enter()
    app.open(1)
    await app.wait("■ Message Cipher")
    await app.submit("/settings")
    await app.wait("› Provider and model")
    app.down()
    await app.enter()
    await app.wait("› Connect personal Logfire")
    act(() => app.keys.pressArrow("up"))
    await app.wait("› Skip")
    await app.enter()
    await app.wait("■ Message Cipher")
    expect(app.actions.at(-1)).toMatchObject({ action: "trace", tracing: false })
    expect(app.workers).toHaveLength(2)
    for (const worker of app.workers) {
      expect(worker.sent).toEqual([{ type: "tracing_changed", enabled: false }])
    }
  } finally { await app.close() }
})

for (const choice of ["continue", "fresh"] as const) {
  test(`/model ${choice} sends only the confirmed destination and routes the next prompt`, async () => {
    const app = await render(120, 40)
    try {
      const original = app.workers[0]
      act(() => original.emit({ type: "message", role: "assistant", text: "Existing transcript" }))
      await app.submit("/model")
      await app.wait("› OpenAI")
      app.down()
      await app.enter()
      await app.wait("› sonnet-test")
      await app.enter()
      app.resize(80, 24)
      await app.wait("API key")
      await act(async () => { await app.keys.pasteBracketedText("private-credential") })
      expect(await app.wait("••••")).not.toContain("private-credential")
      await app.enter()
      await app.wait("billable")
      await app.enter()
      const choiceFrame = await app.wait("› Continue")
      expect(choiceFrame).toContain("tool results")
      expect(original.sent).toEqual([])
      if (choice === "fresh") app.down()
      await app.enter()
      expect(original.sent).toEqual([{
        type: "switch_model", provider: "anthropic", model: "sonnet-test", endpoint: "", region: "us-west", choice,
      }])
      expect(original.closed).toBe(false)
      expect(app.workers).toHaveLength(choice === "fresh" ? 2 : 1)
      if (choice === "fresh") {
        expect(app.workers[1].sent).toEqual([{
          type: "bind_model", provider: "anthropic", model: "sonnet-test", endpoint: "", region: "us-west",
        }])
        app.open(1)
      }
      const frame = await app.wait(choice === "continue" ? "▸ Message" : "■ Message Cipher")
      expect(frame.includes("Existing transcript")).toBe(choice === "continue")
      expect(frame).not.toContain("private-credential")
      await app.submit("continue coding")
      expect(app.workers.at(-1)?.sent.at(-1)).toEqual({ type: "prompt", text: "continue coding" })
      expect(JSON.stringify(app.workers)).not.toContain("private-credential")
    } finally { await app.close() }
  })
}

test("preference commands with arguments never become user prompts", async () => {
  for (const command of ["/model", "/settings", "/sandbox"]) {
    const app = await render()
    try {
      await app.submit(command + " unexpected-argument")
      const frame = await app.wait("without arguments")
      expect(frame).not.toContain("unexpected-argument")
      expect(app.workers[0].sent).toEqual([])
      expect(app.actions).toEqual([])
    } finally { await app.close() }
  }
})
