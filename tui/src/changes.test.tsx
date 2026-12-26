import { TextAttributes } from "@opentui/core"
import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { Changes } from "./changes"
import { parseWorkerEvent, type ChangedFile, type WorkerRequest } from "./protocol"
import type { Chat } from "./sessions"

const example: ChangedFile = {
  path: "SPEC.md", owned: false, status: "M", additions: 1, deletions: 1,
  text: "Working tree\ndiff --git a/SPEC.md b/SPEC.md\n--- a/SPEC.md\n+++ b/SPEC.md\n" +
    "@@ -1,3 +1,3 @@\n-before\n+after\n same\n line\n@@ -40 +40 @@\n-old\n+new\n",
}

async function render(files: ChangedFile[], focused = false, width = 78, height = 38, pending = false) {
  const sent: WorkerRequest[] = []
  let clicks = 0
  const chat: Chat = {
    key: 1, label: "Work", project: "/workspace", folder: "/workspace", status: "idle",
    changes: { type: "changes", ...(pending ? { pending } : { branch: "feature/changes" }), files, truncated: false },
    start: () => { throw new Error("unexpected start") },
    worker: { async close() {}, async send(request) { sent.push(request) } },
  }
  function Panel() {
    const { width, height } = useTerminalDimensions()
    return <Changes chat={chat} width={width} height={height} focused={focused} onFocus={() => { clicks++ }} />
  }
  const terminal = await testRender(<Panel />, { width, height, useMouse: true })
  await terminal.renderOnce()
  return { ...terminal, chat, sent, clicks: () => clicks, async close() {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  } }
}

test("Git metadata is validated independently of diff text", () => {
  const data = { type: "changes", branch: "feature/example", files: [example], truncated: false }
  expect(parseWorkerEvent(JSON.stringify(data))).toMatchObject(data)
  for (const invalid of [{ additions: -1 }, { deletions: "oops" }, { status: "D\n" }]) {
    expect(() => parseWorkerEvent(JSON.stringify({ ...data, files: [{ ...example, ...invalid }] }))).toThrow()
  }
})

test("saved proposals are visibly distinct from checkout changes at both sizes", async () => {
  const data = { type: "changes", pending: true, files: [example], truncated: false }
  expect(parseWorkerEvent(JSON.stringify(data))).toMatchObject(data)
  expect(() => parseWorkerEvent(JSON.stringify({ ...data, pending: "true" }))).toThrow()
  const panel = await render(data.files, true, 72, 24, true)
  try {
    const frame = panel.captureCharFrame()
    expect(frame).toContain("saved for review")
    expect(frame).not.toContain("last commit")
    expect(frame).not.toContain("Checkout")
    act(() => panel.resize(36, 14))
    const small = await panel.waitForFrame(f => f.includes("Not applied"))
    expect(small).toContain("▸ pending changes")
    expect(small).toContain("1 + after")
  } finally { await panel.close() }
})

test("real unified diff headers become numbered, full-width highlighted rows", async () => {
  const terminal = await render([example])
  try {
    const frame = terminal.captureCharFrame()
    expect(frame).toMatch(/■ changes +feature\/changes · 1 file/)
    expect(frame).toMatch(/\+1 +-1 +since the last commit/)
    const row = frame.split("\n").findIndex(line => line.includes("▪ M"))
    const selected = terminal.captureSpans().lines[row].spans.find(span => span.text.includes("SPEC.md"))!
    expect(selected.attributes & TextAttributes.BOLD).toBe(TextAttributes.BOLD)
    expect(frame).toMatch(/▪ M +SPEC\.md +\+1 +-1/)
    expect(frame).not.toContain("diff --git")
    expect(frame).toContain("@@ -1,3 +1,3 @@")
    expect(frame).toContain("1 + after")
    expect(frame).toContain("2   same")
    expect(frame).toContain("40 + new")
    for (const [line, color] of [["- before", "30,14,12"], ["+ after", "10,25,17"]]) {
      const index = frame.split("\n").findIndex(row => row.includes(line))
      const spans = terminal.captureSpans().lines[index].spans
      const tinted = spans.filter(span => span.bg.toInts().slice(0, 3).join(",") === color)
      expect(tinted.map(span => span.text).join("").length).toBeGreaterThanOrEqual(74)
    }
    expect(terminal.sent).toEqual([{ type: "changes" }])
  } finally { await terminal.close() }
})

test("mouse and keyboard select files, narrow view keeps counts and the footer in view", async () => {
  const terminal = await render([example, { path: "folder/".repeat(9) + "new", status: "A",
    additions: 77, deletions: 0, text: "Binary file", owned: true }], true)
  try {
    const frame = terminal.captureCharFrame()
    const index = frame.split("\n").findIndex(line => line.includes("folder"))
    await act(async () => terminal.mockMouse.click(8, index))
    expect(terminal.clicks()).toBe(1)
    act(() => terminal.resize(36, 24))
    const small = await terminal.waitForFrame(f => f.includes("Binary file"))
    expect(small).toContain("▸ changes")
    expect(small).toContain("Verified session edit")
    expect(small).toContain("2 files")
    expect(small).toContain("+77")
    expect(small).toContain("Esc chat")
    act(() => terminal.mockInput.pressArrow("up"))
    await terminal.waitForFrame(f => f.includes("+ after"))
    act(() => terminal.mockInput.pressKey("r"))
    expect(terminal.sent).toEqual([{ type: "changes" }, { type: "changes" }])
  } finally { await terminal.close() }
})

test("narrow diffs wrap long lines without dropping code or inventing line numbers", async () => {
  const code = '  const unit = n === 1 ? " item" : " items"'
  const text = "@@ -1 +1,3 @@\n+" + code + "\n+" + "界".repeat(22) + "tail\n+next"
  const panel = await render([{ ...example, text }], true, 36, 24)
  try {
    const frame = panel.captureCharFrame()
    expect(frame).not.toContain("...")
    expect(frame).toMatch(/1 \+   const unit.*\n +↳ .*items"/)
    expect(frame).toMatch(/2 \+ 界.*\n +↳ .*tail/)
    expect(frame).toContain("3 + next")
    act(() => panel.resize(78, 24))
    const wide = await panel.waitForFrame(f => f.includes(code))
    expect(wide).not.toContain("↳")
    expect(wide).toContain("3 + next")
  } finally { await panel.close() }
})

test("page movement reaches later hunks in large patches and changing files resets the preview", async () => {
  const text = "@@ -1 +1,5000 @@\n" + Array.from({ length: 5000 }, (_, i) => "+line" + i).join("\n")
  const panel = await render([{ ...example, text }, { ...example, path: "other" }], true, 44, 24)
  try {
    expect(panel.captureCharFrame()).toContain("1 + line0")
    act(() => panel.mockInput.pressKey("\x1b[6~"))
    await panel.waitForFrame(frame => !frame.includes("1 + line0") && frame.includes("+ line"))
    act(() => panel.mockInput.pressArrow("down"))
    await panel.waitForFrame(frame => frame.includes("1 + after"))
  } finally { await panel.close() }
})

test("a deferred chat refreshes the diff after binding to its own worktree while idle", async () => {
  const panel = await render([example])
  try {
    expect(panel.sent).toHaveLength(1)
    Object.assign(panel.chat, { folder: "/worktree", id: "new", changes: undefined })
    act(() => panel.resize(72, 36))
    await panel.waitForFrame(frame => frame.includes("Reading changes"))
    expect(panel.sent).toEqual([{ type: "changes" }, { type: "changes" }])
  } finally { await panel.close() }
})

test("a clean branch has no artificial sample changes", async () => {
  const panel = await render([], false, 40, 24)
  try {
    expect(panel.captureCharFrame()).toContain("feature/changes · 0 files")
    expect(panel.captureCharFrame()).toContain("No local changes")
    expect(panel.captureSpans().lines[0].spans[0].bg.toInts()).toEqual([8, 8, 8, 255])
  } finally { await panel.close() }
})

test("deleted content resembling a file header survives a zero-length new range", async () => {
  const panel = await render([{ ...example, status: "D", text: "Staged\n--- a/file\n+++ /dev/null\n@@ -1 +0,0 @@\n--- removed\n" }])
  try {
    const frame = panel.captureCharFrame()
    expect(frame).toContain("Staged")
    expect(frame).toContain("- -- removed")
    expect(frame).not.toContain("/dev/null")
  } finally { await panel.close() }
})
