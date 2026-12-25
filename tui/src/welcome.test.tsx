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

test("tall terminals align panel headings and leave full model names beside short session IDs", async () => {
  const id = "a3b7".repeat(8)
  const app = await launch("/work/worktree-" + id)
  try {
    act(() => {
      app.resize(156, 46)
      app.emit({ type: "changes", branch: "cipher/" + id, truncated: false, files: [] })
      app.emit({ type: "context", model: "test-model", used: 3456, input_limit: 24000,
        capacity: 32000, reserved: 8000, estimated: false, breakdown: {} })
      app.emit({ type: "message", role: "user", text: "Check the project" })
    })
    const frame = await app.waitForFrame(f => f.includes("Check the project"))
    const lines = frame.split("\n")
    expect(lines[1]).toMatch(/■ conversations.*worktree-a3b7a3b7 +test-model.*■ changes.*cipher\/a3b7a3b7 · 0 files/)
    expect(lines[2]).toMatch(/Sandbox pending.*Context .*3,456/)
    expect(lines[4].slice(28, 108).trim()).toBe("")
    expect(lines[5].indexOf("You")).toBe(30)
    expect(lines[6].indexOf("Check the project")).toBe(30)
    expect(frame).not.toContain("0 active")
    act(() => app.emit({ type: "sandbox_status", status: "blocked" }))
    const blocked = await app.waitForFrame(f => f.includes("Commands blocked"))
    expect(blocked).not.toContain("Ready")
    expect(blocked).toContain("3,456")
  } finally { await app.close() }
})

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
    // 28 columns for conversations, 80 for chat and 48 for the diff.
    expect(heading(empty).indexOf("■ changes")).toBe(110)
    act(() => app.emit({ type: "changes", branch: "main", truncated: false,
      files: [{ path: "src/app.tsx", status: "M", text: "-before\n+after", owned: true }] }))
    const patch = await app.waitForFrame(f => f.includes("+ after"))
    expect(heading(patch).indexOf("■ changes")).toBe(110)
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
    expect(frame).toContain("openai · test-model")
    expect(frame).toContain("/work/cipher")
    expect(frame).toContain("test-model")
    expect(frame).toContain("Ctrl+N new")
    expect(frame).toContain("┏━━━━╸  ━━┳━━")
    expect(frame).not.toContain("▀")
    const row = frame.split("\n").findIndex(s => s.includes("┗━━━━╸"))
    expect(row).toBeGreaterThan(15)
    const cursor = app.captureSpans().lines[row].spans.find(s => s.text.trim() === "━━")
    expect(cursor?.fg.toInts()).toEqual([132, 225, 206, 255])
    act(() => {
      app.emit({ type: "warning", message: "Context limit unknown. Use /compact." })
      app.resize(80, 24)
    })
    const narrow = await app.waitForFrame(f => f.includes("Context limit unknown"))
    expect(narrow).toContain("openai · test-model")
    expect(narrow).toContain("■ Message Cipher")
    expect(narrow).not.toContain("■ changes")
    await app.mockInput.typeText("draft")
    act(() => app.emit({ type: "message", role: "assistant", text: "Transcript restored" }))
    const transcript = await app.waitForFrame(f => f.includes("Transcript restored"))
    expect(transcript).toContain("draft")
    expect(transcript).not.toContain("openai · test-model")
    expect(app.sent).toEqual([])
  } finally { await app.close() }
})

test("narrow welcome keeps the folder name and the input in view", async () => {
  const app = await launch("/work/" + "長い名前".repeat(12) + "/cipher")
  try {
    act(() => app.resize(40, 18))
    const frame = await app.waitForFrame(f => f.includes("C I P H E R"))
    expect(frame).toMatch(/openai · test-model +….*\/cipher/)
    expect(frame).toContain("■ Message Cipher")
    expect(frame).toContain("^N new")
  } finally { await app.close() }
})

test("review focus keeps one input, clear shortcuts and the unsent draft in place", async () => {
  const app = await launch("/work/cipher")
  try {
    await app.waitForFrame(f => f.includes("■ Message Cipher"))
    await app.mockInput.typeText("follow up")
    act(() => {
      app.emit({ type: "message", role: "user", text: "Review the update" })
      app.emit({ type: "approval_required", name: "edit", approval_id: "1", details: "+new" })
    })
    const frame = await app.waitForFrame(f => f.includes("Tab review"))
    expect(frame).toContain("■ follow up")
    expect(frame).not.toContain("▸ Message")
    act(() => app.mockInput.pressTab())
    const review = await app.waitForFrame(f => f.includes("▸ Deny"))
    expect(review).toContain("Enter confirm")
    expect(review.split("\n").findIndex(line => line.includes("follow up")))
      .toBe(frame.split("\n").findIndex(line => line.includes("follow up")))
    await act(async () => { app.mockInput.pressEscape(); await Bun.sleep(40) })
    await app.waitForFrame(f => f.includes("Tab review") && f.includes("follow up"))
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
    act(() => keys.pressKey("END"))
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
    await app.renderOnce()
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
