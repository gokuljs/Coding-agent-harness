import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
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

test("the conversation gets more space than the diff and stays put as files change", async () => {
  const app = await launch("/work/cipher")
  try {
    act(() => {
      app.resize(156, 46)
      app.emit({ type: "changes", branch: "main", truncated: false, files: [] })
      app.emit({ type: "message", role: "user", text: "Check the changes" })
    })
    const empty = await app.waitForFrame(f => f.includes("No local changes"))
    const heading = (frame: string) => frame.split("\n").find(row => row.includes("■ changes"))!
    // 31 columns for conversations, 69 for chat and 56 for the diff.
    expect(heading(empty).indexOf("■ changes")).toBe(102)
    act(() => app.emit({ type: "changes", branch: "main", truncated: false,
      files: [{ path: "src/app.tsx", status: "M", text: "-before\n+after", owned: true }] }))
    const patch = await app.waitForFrame(f => f.includes("+ after"))
    expect(heading(patch).indexOf("■ changes")).toBe(102)
    expect(patch).toContain("Verified session edit")
  } finally { await app.close() }
})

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

test("each conversation keeps its own multiline draft when switching from the keyboard", async () => {
  const app = await launch("/work/cipher")
  const keys = app.mockInput
  try {
    await app.waitForFrame(f => f.includes("■ Message Cipher"))
    await act(async () => { await keys.pasteBracketedText("Check the build\nThen run tests") })
    await app.waitForFrame(f => f.includes("Check the build") && f.includes("Then run tests"))
    act(() => keys.pressKey("\x0e"))
    const fresh = await app.waitForFrame(f => f.includes("■ Message Cipher"))
    expect(fresh).not.toContain("Then run tests")
    await keys.typeText("other draft")
    act(() => keys.pressKey("\x02"))
    act(() => keys.pressArrow("down"))
    act(() => keys.pressEnter())
    const back = await app.waitForFrame(f => f.includes("Check the build"))
    expect(back).toContain("Then run tests")
    expect(back).not.toContain("other draft")
    expect(app.sent).toEqual([])
  } finally { await app.close() }
})

test("choose a path with Tab and Enter, then send the prompt once", async () => {
  const root = mkdtempSync(join(tmpdir(), "cipher-input-"))
  mkdirSync(join(root, "src"))
  writeFileSync(join(root, "src", "app.ts"), "file contents")
  writeFileSync(join(root, "README.md"), "")
  const app = await launch(root)
  const keys = app.mockInput
  const wait = (text: string) => app.waitForFrame(async frame => {
    if (frame.includes(text)) return true
    await act(async () => { await Bun.sleep(5) })
    return false
  }, { maxPasses: 60 })
  try {
    await wait("■ Message Cipher")
    await act(async () => { await keys.typeText("See @") })
    expect(await wait("› @src/")).toContain("tab, enter choose")
    act(() => keys.pressArrow("down"))
    await wait("› @README.md")
    act(() => keys.pressArrow("up"))
    act(() => keys.pressTab())
    const next = await wait("› @src/app.ts")
    expect(next).not.toContain("file contents")
    act(() => keys.pressEnter())
    expect(await wait("■ See @src/app.ts")).not.toContain("› @")
    expect(app.sent).toEqual([])
    await act(async () => { await keys.typeText("please") })
    act(() => keys.pressEnter())
    expect(app.sent).toEqual([{ type: "prompt", text: "See @src/app.ts please" }])
    act(() => {
      app.emit({ type: "message", role: "assistant", text: "Continuing the conversation" })
      app.resize(80, 24)
    })
    await act(async () => { await keys.typeText("Again @") })
    await wait("› @src/")
    await act(async () => { keys.pressEscape(); await Bun.sleep(45) })
    const dismissed = await wait("Again @")
    expect(dismissed).not.toContain("› @src/")
    expect(app.sent).toHaveLength(1)
  } finally {
    await app.close()
    rmSync(root, { recursive: true, force: true })
  }
})
