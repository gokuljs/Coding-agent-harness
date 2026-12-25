import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { App } from "./app"
import type { WorkerEvent, WorkerRequest } from "./protocol"
import type { SetupState } from "./setup"

const setup: SetupState = {
  complete: true, provider: "openai", model: "test-model", endpoint: "", region: "",
  execution: "local", tracing: false, credentials: [], logfireAvailable: false, catalogs: {},
}

async function launch(workspace: string) {
  const sent: WorkerRequest[] = []
  let emit!: (event: WorkerEvent) => void
  const terminal = await testRender(
    <App workspace={workspace} setup={setup} onExit={() => {}} workerFor={() => receive => {
      emit = receive
      emit({ type: "status", phase: "idle" })
      return { async send(request) { if (request.type !== "changes") sent.push(request) }, async close() {} }
    }} />, { width: 180, height: 40, exitOnCtrlC: false },
  )
  return { ...terminal, emit, sent, async close() {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  } }
}

test("the first prompt shares the screen with live panels and yields to a transcript", async () => {
  const app = await launch("/work/cipher")
  try {
    const frame = await app.waitForFrame(f => f.includes("■ Message Cipher"))
    expect(frame).toContain("■ conversations")
    expect(frame).toContain("+ new conversation")
    expect(frame).toContain("■ changes")
    expect(frame).toContain("CIPHER  openai")
    expect(frame).toContain("/work/cipher")
    expect(frame).toContain("test-model")
    expect(frame).toContain("ctrl+n new")
    const backgrounds = app.captureSpans().lines[0].spans.map(s => s.bg.toInts().slice(0, 3).join(","))
    expect(backgrounds).toContain("255,203,31")
    expect(backgrounds).toContain("63,102,255")
    act(() => {
      app.emit({ type: "warning", message: "Context limit unknown. Use /compact." })
      app.resize(80, 24)
    })
    const narrow = await app.waitForFrame(f => f.includes("Context limit unknown"))
    expect(narrow).toContain("CIPHER  openai")
    expect(narrow).toContain("■ Message Cipher")
    expect(narrow).not.toContain("■ changes")
    await app.mockInput.typeText("draft")
    act(() => app.emit({ type: "message", role: "assistant", text: "Transcript restored" }))
    const transcript = await app.waitForFrame(f => f.includes("Transcript restored"))
    expect(transcript).toContain("draft")
    expect(transcript).not.toContain("CIPHER  openai")
    expect(app.sent).toEqual([])
  } finally { await app.close() }
})
