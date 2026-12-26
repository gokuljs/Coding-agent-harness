import { testRender } from "@opentui/react/test-utils"
import { expect, spyOn, test } from "bun:test"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { act } from "react"
import { App } from "./app"
import { landingFrame, sunset } from "./sunset"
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
      app.resize(170, 46)
      app.mockInput.pressKey("\x07")
      app.emit({ type: "changes", branch: "cipher/" + id, truncated: false, files: [] })
      app.emit({ type: "context", model: "test-model", used: 3456, input_limit: 24000,
        capacity: 32000, reserved: 8000, estimated: false, breakdown: {} })
      app.emit({ type: "message", role: "user", text: "Check the project" })
    })
    const frame = await app.waitForFrame(f => f.includes("Check the project"))
    const lines = frame.split("\n")
    expect(lines[1]).toMatch(/worktree-a3b7a3b7 +test-model.*▸ changes.*cipher\/a3b7a3b7a3b7.* · 0 files/)
    expect(lines[1]).toContain("Sandbox pending")
    expect(lines[2]).toMatch(/Ready.*Context .*3,456/)
    expect(lines[4].slice(0, 105).trim()).toBe("")
    expect(lines[5].indexOf("You")).toBe(2)
    expect(lines[6].indexOf("Check the project")).toBe(2)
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
      app.mockInput.pressKey("\x07")
      app.emit({ type: "changes", branch: "main", truncated: false, files: [] })
      app.emit({ type: "message", role: "user", text: "Check the changes" })
    })
    const empty = await app.waitForFrame(f => f.includes("No local changes"))
    const heading = (frame: string) => frame.split("\n").find(row => row.includes("▸ changes"))!
    // 97 columns for chat and 59 for the diff, including its two-column inset.
    expect(heading(empty).indexOf("▸ changes")).toBe(99)
    act(() => app.emit({ type: "changes", branch: "main", truncated: false,
      files: [{ path: "src/app.tsx", status: "M", text: "-before\n+after", owned: true }] }))
    const patch = await app.waitForFrame(f => f.includes("+ after"))
    expect(heading(patch).indexOf("▸ changes")).toBe(99)
    expect(patch).toContain("Verified session edit")
  } finally { await app.close() }
})

test("the first prompt starts full width, shows panel shortcuts and yields to a transcript", async () => {
  const app = await launch("/work/cipher")
  try {
    const frame = await app.waitForFrame(f => f.includes("■ Message Cipher"))
    expect(frame).not.toContain("conversations")
    expect(frame).not.toContain("+ new conversation")
    expect(frame).not.toMatch(/[■▸] changes/)
    expect(frame).toContain("Ctrl+B chats")
    expect(frame).toContain("Ctrl+G changes")
    expect(frame).toContain("openai · test-model")
    expect(frame).toContain("/work/cipher")
    expect(frame).toContain("test-model")
    expect(frame).toContain("Ctrl+N new")
    expect(frame).not.toMatch(/[▀▄]/)
    expect(frame).not.toContain(" CIPHER ")
    const lines = app.captureSpans().lines
    const title = lines.filter(line => line.spans.some(span =>
      span.text.includes("█") && span.fg.toInts().join() === "255,242,214,255"))
    expect(title).toHaveLength(7)
    expect(title[0].spans.filter(span => span.text.includes("█")).map(span => span.text.length))
      .toEqual([8, 8, 10, 4, 4, 12, 10])
    expect(title[1].spans.some(span => span.fg.toInts().join() === "247,90,31,255")).toBe(true)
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

test("Activity follows the first message and leaves the sunset full width after clearing", async () => {
  const app = await launch("/work/cipher")
  try {
    const start = await app.waitForFrame(f => f.includes("■ Message Cipher"))
    expect(start).not.toContain("ACTIVITY")
    act(() => app.emit({ type: "message", role: "user", text: "Check this" }))
    const active = await app.waitForFrame(f => f.includes("Check this"))
    expect(active).toContain("ACTIVITY")
    act(() => app.mockInput.pressKey("\x14"))
    await app.waitForFrame(f => !f.includes("ACTIVITY"))
    act(() => app.emit({ type: "cleared" }))
    const fresh = await app.waitForFrame(f => f.includes("Ctrl+N new"))
    expect(fresh).not.toContain("ACTIVITY")
    act(() => app.emit({ type: "message", role: "assistant", text: "Restored chat" }))
    const restored = await app.waitForFrame(f => f.includes("Restored chat"))
    expect(restored).toContain("ACTIVITY")
  } finally { await app.close() }
})

test("a wide chat keeps usage and command lists out of the composer with or without Activity", async () => {
  const app = await launch("/work/cipher")
  const bottom = (view: string) => view.trimEnd().split("\n").slice(-5).map(line => line.trimEnd())
  try {
    act(() => {
      app.resize(156, 46)
      app.emit({ type: "execution_mode", mode: "microvm" })
      app.emit({ type: "message", role: "user", text: "Check the workspace" })
      app.emit({ type: "sandbox_activity", label: "Tool requested", text: "Turn 1 · bash · call_123\npwd" })
      app.emit({ type: "usage", prompt_id: "p", tokens: 12858, model_cost: 0.06, infrastructure_cost: null,
        elapsed_ms: 50000, models: [{ provider: "custom", model: "test", cost: 0.06, source: "estimate" }] })
    })
    const split = await app.waitForFrame(f => f.includes("ACTIVITY") && f.includes("Check the workspace"))
    expect(split).toMatch(/Tokens +12,858/)
    expect(split).toMatch(/Model cost +~\$0.06/)
    expect(bottom(split).at(-1)?.split("│")[0].trim()).toBe("Enter send · Ctrl+O details · Ctrl+B chats")
    act(() => app.mockInput.pressKey("\x14"))
    const full = await app.waitForFrame(f => f.includes("Check the workspace") && !f.includes("ACTIVITY"))
    expect(bottom(full).at(-1)?.trim()).toBe("Enter send · Ctrl+T Activity · Ctrl+O details")
    for (const frame of [split, full]) {
      const composer = bottom(frame).join("\n")
      expect(composer).toContain("■ Message Cipher…")
      expect(composer).not.toMatch(/tokens|usage|\$|@ files|\/ commands|\/apply|\/steer|Ctrl\+C|Ctrl\+G/i)
    }
    act(() => app.resize(40, 18))
    const narrow = await app.waitForFrame(f => f.includes("Check the workspace") && !f.includes("Ctrl+O details"))
    expect(bottom(narrow).at(-1)?.trim()).toBe("Enter send · Ctrl+T Activity")
    act(() => app.emit({ type: "status", phase: "tool" }))
    const running = await app.waitForFrame(f => f.includes("/cancel"))
    expect(bottom(running).at(-1)?.trim()).toBe("Enter send · Ctrl+T Activity · /cancel")
    expect(app.sent).toEqual([])
  } finally { await app.close() }
})

test("sunset frames fill the grid without seams between rows", () => {
  for (const [width, height] of [[170, 54], [156, 40], [121, 29], [80, 18], [40, 12], [33, 9]]) {
    for (const chat of [1, 2, 3, 4]) {
      for (let frame = 0; frame <= landingFrame; frame++) {
        const art = sunset(width, height, chat, frame)!
        expect(art.height).toBeLessThanOrEqual(height)
        expect(art.width).toBeLessThanOrEqual(width)
        const rows = art.content.chunks.map(chunk => chunk.text).join("").split("\n")
        expect(rows).toHaveLength(art.height)
        expect(rows.every(row => Bun.stringWidth(row) === width)).toBe(true)
        expect(art.content.chunks.every(c => c.fg === c.bg)).toBe(true)
      }
    }
  }
})

test("the compact logo keeps every stroke at its minimum width", () => {
  const art = sunset(33, 12, 1, landingFrame)!
  const rows = art.content.chunks.map(c => c.text).join("").split("\n")
  expect(rows[5].trim()).toBe("████ ███ ████  █  █ ████ ████")
  expect(sunset(32, 12, 1, landingFrame)).toBeUndefined()
})

test("the sunset pauses in the sidebar and releases its timer when the sky settles", async () => {
  const original = process.env.CIPHER_REDUCED_MOTION
  process.env.CIPHER_REDUCED_MOTION = "0"
  const start = spyOn(globalThis, "setInterval")
  const stop = spyOn(globalThis, "clearInterval")
  try {
    const app = await launch("/work/cipher")
    try {
      await app.waitForFrame(f => f.includes("■ Message Cipher"))
      const picture = () => app.captureSpans().lines.map(line => line.spans.map(span => [span.text, span.bg.toInts()]))
      const first = picture()
      const before = start.mock.calls.findIndex(([, delay]) => delay === 80)
      expect(before).toBeGreaterThanOrEqual(0)
      act(() => app.mockInput.pressKey("\x02"))
      expect(stop).toHaveBeenCalledWith(start.mock.results[before].value)
      act(() => app.mockInput.pressTab())
      const resumed = start.mock.calls.findIndex(([, delay], i) => i > before && delay === 80)
      expect(resumed).toBeGreaterThan(before)
      const [advance] = start.mock.calls[resumed]
      act(() => {
        for (let i = 0; i < landingFrame; i++) advance()
      })
      expect(stop).toHaveBeenCalledWith(start.mock.results[resumed].value)
      await app.renderOnce()
      expect(picture()).not.toEqual(first)
    } finally { await app.close() }
  } finally {
    start.mockRestore()
    stop.mockRestore()
    if (original === undefined) delete process.env.CIPHER_REDUCED_MOTION
    else process.env.CIPHER_REDUCED_MOTION = original
  }
})

test("the valley varies between new chats and stays with the draft across focus changes", async () => {
  const original = process.env.CIPHER_REDUCED_MOTION
  process.env.CIPHER_REDUCED_MOTION = "1"
  const app = await launch("/work/cipher")
  try {
    act(() => app.resize(80, 24))
    const picture = (frame: string) => frame.split("\n").slice(0, 18).map(row => row.slice(22)).join("\n")
    const first = picture(await app.waitForFrame(f => f.includes("■ Message Cipher")))
    expect(first).toContain("█")
    expect(app.captureSpans().lines.some(line => line.spans.some(span =>
      span.text.includes("█") && span.fg.toInts()[0] === 255 && span.bg.toInts()[0] > 0))).toBe(true)
    await app.mockInput.typeText("Keep this draft")
    await app.waitForFrame(f => f.includes("■ Keep this draft"))
    act(() => app.mockInput.pressKey("\x0e"))
    const next = picture(await app.waitForFrame(f => f.includes("■ Message Cipher")))
    expect(next).toContain("█")
    expect(next).not.toBe(first)
    act(() => app.mockInput.pressKey("\x02"))
    act(() => app.mockInput.pressKey("END"))
    act(() => app.mockInput.pressEnter())
    const restored = await app.waitForFrame(f => f.includes("■ Keep this draft"))
    expect(picture(restored)).toBe(first)
    expect(app.sent).toEqual([])
  } finally {
    await app.close()
    if (original === undefined) delete process.env.CIPHER_REDUCED_MOTION
    else process.env.CIPHER_REDUCED_MOTION = original
  }
})

test("all four sunsets use the top of tall panes and leave the input visible after a resize", async () => {
  const original = process.env.CIPHER_REDUCED_MOTION
  process.env.CIPHER_REDUCED_MOTION = "1"
  const app = await launch("/work/cipher")
  try {
    for (let chat = 1; chat <= 4; chat++) {
      if (chat > 1) act(() => app.mockInput.pressKey("\x0e"))
      for (const [width, height] of [[134, 60], [156, 46], [80, 24], [40, 18]]) {
        act(() => app.resize(width, height))
        await app.flush()
        const rows = app.captureCharFrame().split("\n")
        const first = rows.findIndex(line => line.includes("█"))
        expect(first).toBe(0)
        expect(rows.some(line => /[▀▄]/.test(line))).toBe(false)
        expect(rows.at(height - 3)).toContain("■ Message Cipher")
        expect(rows.at(height - 1)).toContain("new")
        if (height >= 46) {
          const bottom = rows.findLastIndex(line => line.includes("█"))
          expect(bottom).toBeGreaterThan(height * 0.6)
          expect(bottom).toBeLessThan(height - 6)
        }
      }
    }
  } finally {
    await app.close()
    if (original === undefined) delete process.env.CIPHER_REDUCED_MOTION
    else process.env.CIPHER_REDUCED_MOTION = original
  }
})

test("narrow welcome keeps the folder name and the input in view", async () => {
  const app = await launch("/work/" + "長い名前".repeat(12) + "/cipher")
  try {
    act(() => app.resize(40, 18))
    const frame = await app.waitForFrame(f => f.includes("■ Message Cipher"))
    expect(frame).toContain("█")
    expect(frame).not.toContain(" CIPHER ")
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
