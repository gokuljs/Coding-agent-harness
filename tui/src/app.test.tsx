import { TextAttributes } from "@opentui/core"
import { KeyCodes } from "@opentui/core/testing"
import { testRender } from "@opentui/react/test-utils"
import { expect, spyOn, test } from "bun:test"
import { mkdirSync, mkdtempSync, realpathSync, renameSync, rmSync, statSync, symlinkSync } from "node:fs"
import { tmpdir } from "node:os"
import { basename, dirname, join } from "node:path"
import { act } from "react"
import { App } from "./app"
import { type WorkerEvent, type WorkerRequest } from "./protocol"
import type { SavedChat } from "./sessions"

const ctrlT = "\x14"
const f2 = "\x1bOQ"

const context = {
  type: "context", model: "example", capacity: 16000, reserved: 4000, input_limit: 12000, used: 7200,
  estimated: true, breakdown: { system: 200, conversation: 7000 },
} as const

const agent = {
  type: "agent", prompt_id: "prompt", id: "fix", parent_id: "", role: "Implementer",
  assignment: "Fix release tests", status: "running", detail: "Reading tests", files: [],
  checks: [], elapsed_ms: 1310, tokens: 78, cost: 0.004,
} satisfies WorkerEvent

const usage = {
  type: "usage", prompt_id: "prompt", tokens: 987, model_cost: 0.06, infrastructure_cost: null, elapsed_ms: 4320,
} satisfies WorkerEvent

test("the chat keeps a black background except for the Cipher masthead", async () => {
  const { terminal, emit } = await renderApp(120, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit(context)
      emit({ type: "message", role: "user", text: "Check the tests" })
      emit(agent)
      emit({ type: "approval_required", name: "bash", approval_id: "check", details: "bun test" })
    })
    await terminal.waitForFrame((frame) => frame.includes("Approve once"))
    act(() => terminal.mockInput.pressKey(ctrlT))
    await terminal.waitForFrame(f => !f.includes("ACTIVITY") && f.includes("Approve once"))
    const painted = terminal.captureSpans().lines.flatMap((line, row) =>
      line.spans.filter((span) => span.bg.toInts().join(",") !== "0,0,0,255")
        .map((span) => [row, span.text]))
    expect(painted).toEqual([[0, " CIPHER "]])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("an idle /workspace change closes the old session before opening the parent", async () => {
  const { terminal, emit, sent, lifecycle } = await renderApp(120, 24, false, undefined, import.meta.dir)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    const initial = await terminal.waitForFrame((frame) => frame.includes("Ready"))
    expect(initial).toContain("Message Cipher…")
    await terminal.mockInput.typeText("/workspace ..")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prepare_workspace_switch" }])
    expect(lifecycle).toEqual([import.meta.dir])
    await act(async () => emit({ type: "workspace_switch_ready" }))
    const starting = await terminal.waitForFrame((frame) => frame.includes("Starting worker"))
    expect(starting.split("\n")[0]).toContain(basename(dirname(import.meta.dir)))
    expect(lifecycle).toEqual([import.meta.dir, "closed", dirname(import.meta.dir)])
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("hello")
    act(() => terminal.mockInput.pressEnter())
    expect(sent.at(-1)).toEqual({ type: "prompt", text: "hello" })
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a workspace change after a prompt can be cancelled and resets chat and approvals when confirmed", async () => {
  const { terminal, emit, sent, lifecycle } = await renderApp(48, 12, false, undefined, import.meta.dir)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "message", role: "user", text: "Old conversation" })
      emit(context)
      emit({ ...agent, status: "completed" })
      emit({ type: "verification", name: "tests", status: "passed", duration_ms: 10, existing: 0, repairs: 0 })
      emit({ type: "approval_state", active: true })
    })
    await terminal.waitForFrame((frame) => frame.includes("Approve all active"))
    await terminal.mockInput.typeText("/workspace ..")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([])
    const confirmation = await terminal.waitForFrame((frame) => frame.includes("Esc cancel"))
    expect(confirmation).toContain("Enter switch")
    expect(confirmation).toContain("unapplied")
    act(() => terminal.resize(34, 8))
    await terminal.renderOnce()
    expect(terminal.captureCharFrame()).toContain("Enter switch · Esc cancel")
    act(() => terminal.resize(48, 12))
    await act(async () => {
      terminal.mockInput.pressEscape()
      await Bun.sleep(40)
    })
    const cancelled = await terminal.waitForFrame((frame) => frame.includes("Enter send"))
    expect(cancelled).toContain("Old conversation")
    expect(cancelled).toContain("/workspace ..")
    act(() => terminal.mockInput.pressEnter())
    await terminal.waitForFrame((frame) => frame.includes("Enter switch"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prepare_workspace_switch" }])
    await act(async () => emit({ type: "workspace_switch_ready" }))
    const next = await terminal.waitForFrame((frame) => frame.includes("Starting worker"))
    expect(lifecycle).toEqual([import.meta.dir, "closed", dirname(import.meta.dir)])
    expect(next).not.toContain("Old conversation")
    expect(next).not.toContain("Approve all active")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("workspace help, unchanged and invalid paths stay local and preserve the session", async () => {
  const { terminal, emit, sent } = await renderApp(88, 24, false, undefined, import.meta.dir)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    for (const [command, feedback] of [
      ["/workspace", "/workspace <directory>"],
      ["/workspace .", "Already"],
      ["/workspace app.test.tsx", "existing"],
    ]) {
      await terminal.mockInput.typeText(command)
      act(() => terminal.mockInput.pressEnter())
      expect(sent).toEqual([])
      expect(await terminal.waitForFrame((frame) => frame.includes(feedback))).toContain("Ready")
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a worker that just became busy can block a workspace switch without losing the draft", async () => {
  const { terminal, emit, sent, lifecycle } = await renderApp(48, 12, false, undefined, import.meta.dir)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("/workspace ..")
    act(() => terminal.mockInput.pressEnter())
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prepare_workspace_switch" }])
    act(() => emit({ type: "workspace_switch_blocked", message: "Finish the current task." }))
    const blocked = await terminal.waitForFrame((frame) => frame.includes("Finish the current task."))
    expect(blocked).toContain("/workspace ..")
    expect(lifecycle).toEqual([import.meta.dir])
    await terminal.mockInput.typeText("/src")
    expect(await terminal.waitForFrame((frame) => frame.includes("/workspace ../src"))).toContain("Ready")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a workspace redirected while waiting for the worker keeps the current session open", async () => {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "cipher-switch-")))
  const target = join(base, "other project")
  mkdirSync(target)
  const { terminal, emit, sent, lifecycle } = await renderApp(88, 24, false, undefined, base)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("/workspace other project")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prepare_workspace_switch" }])
    renameSync(target, join(base, "moved"))
    symlinkSync("moved", target)
    await act(async () => emit({ type: "workspace_switch_ready" }))
    expect(lifecycle).toEqual([base])
    const frame = await terminal.waitForFrame((frame) => frame.includes("Workspace unchanged"))
    expect(frame).toContain("/workspace other project")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
    rmSync(base, { recursive: true, force: true })
  }
})

test("an idle worker can check a workspace switch after an interrupted verification", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24, false, undefined, import.meta.dir)
  try {
    act(() => {
      emit({ type: "verification", name: "tests", status: "running", duration_ms: 0, existing: 0, repairs: 0 })
      emit({ type: "status", phase: "idle" })
    })
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("/workspace ..")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prepare_workspace_switch" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Activity opens without taking the draft and keeps the selected agent as priorities change", async () => {
  const { terminal, emit, sent } = await renderApp(108, 24)
  const keys = terminal.mockInput
  try {
    act(() => {
      emit({ type: "status", phase: "tool" })
      emit({ type: "message", role: "user", text: "Check release" })
      emit(context)
      emit(usage)
      emit(agent)
      emit({ ...agent, id: "scan", role: "Explorer", assignment: "Find release jobs", status: "completed",
        files: ["jobs.yml"], checks: ["lint passed"] })
      emit({ type: "stage_started", stage_id: "check", kind: "tool", name: "read_file" })
      emit({ type: "stage_finished", stage_id: "check", duration_ms: 58, outcome: "completed" })
    })
    const wide = await terminal.waitForFrame(f => f.includes("Check release"))
    expect(wide).toContain("ACTIVITY")
    expect(wide).toContain("Ctrl+T hide")
    await keys.typeText("keep")
    act(() => keys.pressKey(ctrlT))
    await terminal.waitForFrame(f => f.includes("keep") && !f.includes("ACTIVITY"))
    act(() => emit({ type: "message", role: "assistant", text: "Still checking" }))
    act(() => keys.pressKey("\x02"))
    await terminal.waitForFrame(f => f.includes("▸ conversations"))
    act(() => keys.pressKey("\x02"))
    const hidden = await terminal.waitForFrame(f => f.includes("Still checking") && !f.includes("▸ conversations"))
    expect(hidden).not.toContain("ACTIVITY")
    act(() => keys.pressKey(ctrlT))
    const open = await terminal.waitForFrame(f => f.includes("ACTIVITY"))
    expect(open.split("\n")[0].indexOf("ACTIVITY")).toBe(74)
    expect(open).toContain("Check release")
    expect(open).toContain("Tab agents")
    expect(open).toContain("Implementer")
    expect(open).toContain("Explorer")
    expect(open).toMatch(/✓ read_file +58ms/)
    expect(open).toMatch(/Model cost +\$0.06/)
    await keys.typeText(" typing")
    act(() => keys.pressTab())
    await terminal.waitForFrame(f => f.includes("▸ Implementer"))
    act(() => keys.pressArrow("down"))
    await terminal.waitForFrame(f => f.includes("▸ Explorer"))
    act(() => emit({ ...agent, id: "scan", role: "Explorer", assignment: "Find release jobs", status: "failed",
      files: ["jobs.yml"], checks: ["lint passed"] }))
    const reordered = await terminal.waitForFrame(f => f.includes("▸ Explorer") && f.includes("failed"))
    expect(reordered.indexOf("▸ Explorer")).toBeLessThan(reordered.indexOf("Implementer"))
    act(() => keys.pressEnter())
    const details = await terminal.waitForFrame(f => f.includes("Find release jobs"))
    expect(details).toContain("keep typing")
    expect(details).toContain("jobs.yml")
    expect(details).toContain("lint passed")
    expect(details).toContain("Check release")
    act(() => emit({ ...agent, id: "scan", role: "Explorer", status: "blocked", detail: "No access" }))
    await terminal.waitForFrame(f => f.includes("No access"))
    await act(async () => { keys.pressEscape(); await Bun.sleep(40) })
    await terminal.waitForFrame(f => f.includes("▸ Explorer") && f.includes("Enter inspect"))
    await act(async () => { keys.pressEscape(); await Bun.sleep(40) })
    await terminal.waitForFrame(f => f.includes("▸ Message") && f.includes("ACTIVITY"))
    act(() => keys.pressKey(f2))
    await terminal.waitForFrame(f => !f.includes("ACTIVITY") && f.includes("keep typing"))
    act(() => keys.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "keep typing" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("resizing while typing collapses activity and narrow terminals only show it on request", async () => {
  const { terminal, emit, sent } = await renderApp(108, 24)
  const keys = terminal.mockInput
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "message", role: "user", text: "Original message" })
      emit(agent)
    })
    await terminal.waitForFrame(f => f.includes("Original message") && f.includes("ACTIVITY"))
    await keys.typeText("/activity")
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => !f.includes("ACTIVITY"))
    await keys.typeText("/activity")
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("ACTIVITY"))
    await keys.typeText("my draft")
    act(() => terminal.resize(107, 24))
    await terminal.waitForFrame(f => f.includes("my draft") && !f.includes("ACTIVITY"))
    for (const [width, height] of [[108, 23], [80, 24], [40, 18]]) {
      act(() => terminal.resize(width, height))
      act(() => keys.pressKey(ctrlT))
      const view = await terminal.waitForFrame(f => f.includes("ACTIVITY"))
      expect(view).not.toContain("my draft")
      expect(view).toContain("▸ Implementer")
      act(() => keys.pressEnter())
      await terminal.waitForFrame(f => f.includes("Fix release tests"))
      await act(async () => { keys.pressEscape(); await Bun.sleep(40) })
      await terminal.waitForFrame(f => f.includes("Enter inspect"))
      await act(async () => { keys.pressEscape(); await Bun.sleep(40) })
      await terminal.waitForFrame(f => f.includes("my draft") && !f.includes("ACTIVITY"))
    }
    act(() => terminal.resize(80, 24))
    act(() => keys.pressTab())
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Fix release tests"))
    act(() => terminal.resize(108, 24))
    await terminal.waitForFrame(f => f.includes("ACTIVITY") && f.includes("Fix release tests"))
    act(() => keys.pressKey(ctrlT))
    await terminal.waitForFrame(f => f.includes("my draft") && !f.includes("ACTIVITY"))
    act(() => keys.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "my draft" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Activity keeps background approvals private and returns the right draft when switching chats", async () => {
  const workers: { emit: (event: WorkerEvent) => void; sent: WorkerRequest[] }[] = []
  const terminal = await testRender(<App workspace="/test" onExit={() => {}} workerFor={() => emit => {
    const sent: WorkerRequest[] = []
    workers.push({ emit, sent })
    emit({ type: "status", phase: "idle" })
    return { async send(request) { sent.push(request) }, async close() {} }
  }} />, { width: 108, height: 24, exitOnCtrlC: false })
  const keys = terminal.mockInput
  try {
    act(() => {
      workers[0].emit({ type: "message", role: "user", text: "First task" })
      workers[0].emit({ ...agent, role: "Researcher" })
    })
    await keys.typeText("first draft")
    await terminal.waitForFrame(f => f.includes("Researcher"))
    act(() => keys.pressKey(ctrlT))
    await terminal.waitForFrame(f => !f.includes("ACTIVITY"))
    act(() => keys.pressKey("\x0e"))
    await terminal.waitForFrame(f => f.includes("Ready") && !f.includes("ACTIVITY"))
    act(() => {
      workers[1].emit({ type: "message", role: "user", text: "Second task" })
      workers[1].emit(agent)
    })
    await keys.typeText("second draft")
    act(() => keys.pressTab())
    act(() => keys.pressEnter())
    act(() => {
      workers[0].emit({ type: "approval_required", approval_id: "a", name: "bash", details: "Private approval" })
      workers[1].emit({ type: "approval_required", approval_id: "b", name: "edit", details: "Review the edit" })
    })
    const view = await terminal.waitForFrame(f => f.includes("1 other chat to review"))
    expect(view).toContain("Review the edit")
    expect(view).toContain("Needs review")
    expect(view).toContain("Fix release tests")
    expect(view).not.toMatch(/Researcher|Private approval|first draft/)
    act(() => keys.pressEnter())
    expect(workers.flatMap(worker => worker.sent)).toEqual([])
    act(() => keys.pressKey("\x02"))
    await terminal.waitForFrame(f => f.includes("▸ conversations") && !f.includes("ACTIVITY"))
    act(() => keys.pressKey("END"))
    act(() => keys.pressEnter())
    const back = await terminal.waitForFrame(f => f.includes("first draft") && f.includes("Private approval"))
    expect(back).not.toContain("ACTIVITY")
    act(() => keys.pressKey(ctrlT))
    const first = await terminal.waitForFrame(f => f.includes("Researcher"))
    expect(first).not.toMatch(/Implementer|second draft|Review the edit/)
    act(() => keys.pressKey("\x07"))
    await terminal.waitForFrame(f => f.includes("▸ changes") && !f.includes("ACTIVITY"))
    expect(workers[0].sent).toEqual([{ type: "changes" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Activity keeps a scrolled transcript in place and allows long agent details to scroll separately", async () => {
  const { terminal, emit, sent } = await renderApp(108, 24)
  const keys = terminal.mockInput
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "message", role: "assistant", text: Array.from({length: 60}, (_, i) => "Result " + i).join("\n") })
      emit({ ...agent, checks: Array.from({ length: 24 }, (_, i) => "Check " + i) })
    })
    await terminal.waitForFrame(f => f.includes("Result 59"))
    act(() => keys.pressKey("\x1b[5~"))
    const before = await terminal.waitForFrame(f => !f.includes("Result 59"))
    const top = before.match(/Result \d+/)?.[0]
    expect(top).toBeDefined()
    act(() => keys.pressTab())
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Check 0"))
    for (let i = 0; i < 4; i++) act(() => keys.pressKey("\x1b[6~"))
    const after = await terminal.waitForFrame(f => f.includes("Check 23"))
    expect(after).toContain(top!)
    act(() => keys.pressKey(f2))
    const chat = await terminal.waitForFrame(f => !f.includes("ACTIVITY"))
    expect(chat.match(/Result \d+/)?.[0]).toBe(top)
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the agent inspector follows the task tree and restores the draft after resize", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => emit({ type: "status", phase: "tool" }))
    await terminal.waitForFrame((frame) => frame.includes("Running tool"))
    await terminal.mockInput.typeText("my draft")
    const child = {
      ...agent, id: "scan", role: "Explorer", parent_id: "fix",
      assignment: "Find release jobs", detail: "Found scripts", status: "completed",
    } satisfies WorkerEvent
    act(() => {
      emit(context)
      emit(agent)
      emit({ ...agent, id: "test", role: "Reviewer", status: "queued" })
      emit(child)
      emit(usage)
    })
    const compact = await terminal.waitForFrame((frame) => frame.includes("my draft"))
    expect(compact).toContain("1 active")
    expect(compact).toContain("✓ 1 done")
    expect(compact).toContain("· 1 queued")
    expect(compact).toContain("Ctrl+T Activity")
    expect(compact).toContain("/cancel")
    act(() => terminal.mockInput.pressTab())
    const focused = await terminal.waitForFrame((frame) => frame.includes("▸ Agents"))
    expect(focused).toContain("Enter inspect")
    act(() => terminal.mockInput.pressEnter())
    const panel = await terminal.waitForFrame((frame) => frame.includes("Fix release tests"))
    expect(panel).toContain("▸ Implementer")
    expect(panel).toContain("↳ Explorer")
    expect(panel).toContain("78 tokens")
    expect(panel).toContain("1.3s")
    expect(panel).toContain("$0.004")
    expect(panel).toContain("987 tokens")
    expect(panel).toContain("Model $0.06")
    expect(panel).toContain("Infrastructure unknown")
    expect(panel).toContain("/steer @fix")
    act(() => terminal.mockInput.pressArrow("down"))
    await terminal.waitForFrame((frame) => frame.includes("Find release jobs"))
    act(() => {
      emit({ ...agent, status: "waiting", detail: "Waiting on scan" })
      emit({ ...child, status: "failed", detail: "Missing release job", checks: ["pytest failed"], files: ["build.py"],
             retries: 1, repairs: 2 })
    })
    const failed = await terminal.waitForFrame((frame) => frame.includes("Missing release job"))
    expect(failed).toContain("1 failed")
    expect(failed).toContain("pytest failed")
    expect(failed).toContain("1 retry")
    expect(failed).toContain("2 repairs")
    expect(failed).toContain("build.py")
    expect(failed).not.toContain("1 completed")
    act(() => {
      terminal.resize(48, 12)
      emit({ type: "verification", name: "lint", status: "running", duration_ms: 0, existing: 0, repairs: 0 })
    })
    const narrow = await terminal.waitForFrame((frame) => frame.includes("Esc back") && frame.includes("Explorer") && !frame.includes("Reviewer"))
    expect(narrow).toContain("Missing release job")
    await act(async () => {
      terminal.mockInput.pressEscape()
      await Bun.sleep(40)
    })
    const restored = await terminal.waitForFrame((frame) => frame.includes("my draft"))
    expect(restored).toContain("Esc stop checks")
    expect(restored).toContain("1 failed")
    await terminal.mockInput.typeText(" kept")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "my draft kept" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("narrow agent view scrolls long checks and does not take over a new review", async () => {
  const { terminal, emit, sent } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "tool" })
      emit(context)
      emit({ ...agent, status: "blocked", detail: "Dependency denied", checks: Array.from({ length: 10 }, (_, i) => `test ${i}`) })
    })
    expect(await terminal.waitForFrame((frame) => frame.includes("Running tool"))).toContain("1 blocked")
    await terminal.mockInput.typeText("/agents")
    act(() => terminal.mockInput.pressEnter())
    const start = await terminal.waitForFrame((frame) => frame.includes("Dependency denied"))
    expect(start).not.toContain("test 9")
    expect(start).toContain("PgUp/PgDn")
    for (let i = 0; i < 5; i++) act(() => terminal.mockInput.pressKey("\x1b[6~"))
    await terminal.waitForFrame((frame) => frame.includes("test 9"))
    act(() => emit({ type: "approval_required", approval_id: "a", name: "edit", details: "Review changes", allow_all: true }))
    expect(await terminal.waitForFrame((frame) => frame.includes("Approval needed"))).toContain("test 9")
    await act(async () => {
      terminal.mockInput.pressEscape()
      await Bun.sleep(40)
    })
    const review = await terminal.waitForFrame((frame) => frame.includes("Review changes"))
    expect(review).toContain("Tab review")
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    act(() => emit({ ...agent, status: "cancelled" }))
    expect(await terminal.waitForFrame((frame) => frame.includes("1 cancelled"))).toContain("▸ Deny")
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("steering can target one task while cancellation addresses the entire prompt", async () => {
  const { terminal, emit, sent } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "tool" })
      emit(agent)
      emit(usage)
    })
    const running = await terminal.waitForFrame((frame) => frame.includes("1 active"))
    expect(running).not.toContain("1 running")
    await terminal.mockInput.typeText("/steer @fix Skip packaging")
    act(() => terminal.mockInput.pressEnter())
    await terminal.mockInput.typeText("/cancel")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "steer", task_id: "fix", text: "Skip packaging" }, { type: "cancel_prompt" }])
    act(() => emit({ ...agent, status: "cancelled" }))
    await terminal.waitForFrame((frame) => frame.includes("1 cancelled"))
    act(() => emit({ type: "message", role: "user", text: "Next prompt" }))
    expect(await terminal.waitForFrame((frame) => frame.includes("Next prompt"))).not.toContain("1 cancelled")
    await terminal.mockInput.typeText("/agents")
    act(() => terminal.mockInput.pressEnter())
    const next = await terminal.waitForFrame((frame) => frame.includes("987 tokens"))
    expect(next).toContain("No agents")
    expect(next).not.toContain("Fix release tests")
    expect(sent).toHaveLength(2)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the inspector keeps selection as parents report and returns from an expired review", async () => {
  const { terminal, emit, sent } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "tool" })
      emit({ ...agent, parent_id: "plan" })
      emit({ type: "approval_required", approval_id: "a", name: "edit", details: "Review changes" })
    })
    await terminal.waitForFrame((frame) => frame.includes("Tab review"))
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressEnter())
    await terminal.waitForFrame((frame) => frame.includes("Fix release tests"))
    act(() => {
      emit({ ...agent, id: "plan", role: "Planner", assignment: "Plan the release", status: "waiting" })
      for (const status of ["completed", "queued", "failed", "cancelled", "blocked"] as const) {
        emit({ ...agent, id: status, status })
      }
      emit({ type: "approval_resolved", approval_id: "a" })
      emit({ type: "status", phase: "tool" })
    })
    const update = await terminal.waitForFrame((frame) => frame.includes("Running tool"))
    expect(update).toContain("1 failed")
    expect(update).toContain("1 blocked")
    expect(update).toContain("Fix release tests")
    expect(update).toContain("2/7")
    await act(async () => {
      terminal.mockInput.pressEscape()
      await Bun.sleep(40)
    })
    await terminal.waitForFrame((frame) => frame.includes("Enter send"))
    await terminal.mockInput.typeText("continue")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "continue" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("/context fits all six categories without sending a prompt or moving focus", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({
        ...context,
        breakdown: { instructions: 200, memory: 50, skills: 100, tools: 150, conversation: 6200, tool_results: 500 },
      })
    })
    await terminal.waitForFrame((frame) => frame.includes("60%"))
    await terminal.mockInput.typeText("/context")
    act(() => terminal.mockInput.pressEnter())
    const frame = await terminal.waitForFrame((frame) => frame.includes("9,600"))
    expect(frame).toContain("Context usage")
    expect(frame).toContain("example")
    expect(frame).toContain("Estimated")
    expect(frame).toMatch(/Context window +16,000/u)
    expect(frame).toMatch(/Reply reserve +4,000/u)
    expect(frame).toMatch(/Input budget +12,000/u)
    expect(frame).toMatch(/Remaining +4,800/u)
    expect(frame).toMatch(/Instructions +200/u)
    expect(frame).toMatch(/Memory +50/u)
    expect(frame).toMatch(/Skills +100/u)
    expect(frame).toMatch(/Tool definitions +150/u)
    expect(frame).toMatch(/Conversation +6,200/u)
    expect(frame).toMatch(/Tool results +500/u)
    expect(frame).toContain("60%")
    expect(frame).toContain("80%")
    expect(frame).toContain("9,600")
    expect(sent).toEqual([])
    await terminal.mockInput.typeText("continue")
    terminal.mockInput.pressEnter()
    expect(sent).toEqual([{ type: "prompt", text: "continue" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("/context forwards to the worker before the first snapshot and avoids unknown percentages", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("/context")
    terminal.mockInput.pressEnter()
    expect(sent).toEqual([{ type: "command", name: "context" }])
    act(() => emit({ ...context, input_limit: null, capacity: null }))
    await terminal.waitForFrame((frame) => frame.includes("Limit unknown"))
    const frame = await terminal.waitForFrame((frame) => frame.includes("Context usage"))
    expect(frame).not.toContain("%")
    expect(frame).toContain("7,200")
    expect(sent).toHaveLength(1)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the header distinguishes backend selection from command isolation and freezes on disconnect", async () => {
  const { terminal, emit, disconnect } = await renderApp(48, 16, false, undefined, "/work/調査-project")
  try {
    act(() => {
      emit({ type: "execution_mode", mode: "microvm" })
      emit({ type: "status", phase: "idle" })
      emit({ ...usage, elapsed_ms: 3_723_000 })
    })
    const ready = await terminal.waitForFrame((frame) => frame.includes("Ready"))
    expect(ready).toContain("01:02:03")
    expect(ready).toContain("調査-project")
    expect(ready).not.toContain("/work/")
    expect(ready).toContain("MicroVM")
    expect(ready).toContain("Sandbox pending")
    for (const [status, label] of [
      ["checking", "Checking sandbox"], ["blocked", "Commands blocked"], ["verified", "Sandbox verified"],
    ] as const) {
      act(() => emit({ type: "sandbox_status", status }))
      await terminal.waitForFrame((frame) => frame.includes(label))
    }
    act(() => emit({ type: "cleared" }))
    expect(await terminal.waitForFrame((frame) => frame.includes("Ready"))).toContain("01:02:03")
    act(() => disconnect("offline"))
    const closed = await terminal.waitForFrame((frame) => frame.includes("Disconnected"))
    expect(closed).not.toContain("Sandbox verified")
    expect(closed).toContain("01:02:03")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the compact status shows context, activity and model above the transcript", async () => {
  const { terminal, emit } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "execution_mode", mode: "microvm" })
      emit({ type: "status", phase: "idle" })
      emit({ ...context, model: "gpt-5-mini" })
      emit({ type: "message", role: "user", text: "Review this change" })
    })
    const ready = await terminal.waitForFrame((frame) => frame.includes("60%"))
    const [title, state, rule, transcript] = ready.split("\n")
    expect(title).toMatch(/CIPHER +workspace +gpt-5-mini +MicroVM +Sandbox pending/)
    expect(state).toContain("~7,200 / 12,000")
    expect(state).toContain("Ready")
    expect(rule).toContain("────")
    expect(transcript).toContain("You")
    expect(ready).not.toMatch(/SUBAGENTS|TOOL CALLS/)
    expect(ready.match(/60%/gu)).toHaveLength(1)
    expect(ready).toContain("Message Cipher…")
    expect(ready).not.toContain("/context")
    expect(ready).toContain("▸ Message")
    expect(ready).toContain("Tab transcript")
    const shortcuts = terminal.captureSpans().lines.at(-1)!.spans
    const enter = shortcuts.find((span) => span.text.includes("Enter"))
    const send = shortcuts.find((span) => span.text.includes("send"))
    expect(enter?.fg.toInts()).toEqual([255, 134, 46, 255])
    expect(enter!.attributes & TextAttributes.BOLD).toBe(TextAttributes.BOLD)
    expect(send?.fg.toInts()).toEqual([155, 164, 172, 255])
    act(() => {
      terminal.resize(48, 12)
      emit({ type: "approval_required", name: "edit", approval_id: "1", details: "Review this diff" })
      emit({ ...context, estimated: false, input_limit: 9000 })
    })
    const compact = await terminal.waitForFrame((frame) => frame.includes("80%"))
    expect(compact).toContain("Review this diff")
    const [mode, updated] = compact.split("\n")
    expect(mode).toContain("example")
    expect(updated).toContain("MicroVM Sandbox pending")
    expect(updated).toContain("7,200 / 9,000")
    expect(updated).toContain("80%")
    expect(compact).not.toContain("gpt-5-mini")
    expect(compact).not.toContain("~7,200")
    expect(compact).toContain("Tab review · Enter send")
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    act(() => emit({ ...context, capacity: null, input_limit: null }))
    const unknown = await terminal.waitForFrame((frame) => frame.includes("~7,200 / ?"))
    expect(unknown.split("\n")[1]).toContain("~7,200 / ?")
    expect(unknown).not.toContain("%")
    expect(unknown).toContain("▸ Deny")
    expect(unknown).toContain("Esc compose")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("long model IDs leave room for the local mode and usage in narrow terminals", async () => {
  const { terminal, emit, sent } = await renderApp(34, 12)
  try {
    act(() => {
      emit({ type: "execution_mode", mode: "local" })
      emit({ type: "status", phase: "model" })
      emit({ ...context, model: "provider/claude-sonnet-4.5-with-a-very-long-suffix" })
    })
    const frame = await terminal.waitForFrame((frame) => frame.includes("Model running"))
    const [title, usage, phase] = frame.split("\n")
    expect(title).toMatch(/workspace.*◷ 00:00:00/)
    expect(usage).toContain("Local Sandbox pending")
    expect(usage).toContain("~60%")
    expect(phase).toContain("Model running")
    expect(phase).not.toContain("0 active")
    act(() => {
      emit({ ...context, model: "gpt-5-mini", used: 123456, capacity: 400000, input_limit: 396000 })
      emit({ type: "approval_state", active: true })
      emit({ type: "status", phase: "approval" })
    })
    const narrow = await terminal.waitForFrame((frame) => frame.includes("31.1%"))
    expect(narrow.split("\n")[0]).toContain("Approve all active")
    expect(narrow.split("\n")[1]).toContain("Local Sandbox pending ~31.1%")
    expect(narrow.split("\n")[2]).toContain("Approval needed")
    await terminal.mockInput.typeText("continue")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "continue" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each([
  ["local", "Local"],
  ["microvm", "MicroVM"],
] as const)("the terminal displays the selected %s execution mode", async (mode, label) => {
  const { terminal, emit } = await renderApp()
  try {
    act(() => emit({ type: "execution_mode", mode }))
    await terminal.waitForFrame((frame) => frame.includes(label))
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the smallest header keeps the sandbox result, timer, context and active count together", async () => {
  const { terminal, emit } = await renderApp(34, 12, false, undefined, "/work/coding-agent-harness")
  try {
    act(() => {
      emit({ type: "execution_mode", mode: "microvm" })
      emit({ type: "sandbox_status", status: "verified" })
      emit({ type: "status", phase: "tool" })
      emit({ ...context, used: 3780 })
      emit(agent)
    })
    const frame = await terminal.waitForFrame((frame) => frame.includes("1 active"))
    const [root, budget, stage] = frame.split("\n")
    expect(root).toMatch(/coding-agent-harness +◷ 00:00:00/)
    expect(budget).toMatch(/MicroVM +Sandbox verified +~31.5%/)
    expect(stage).toContain("Running tool")
    expect(stage).toContain("1 active")
    act(() => {
      emit({ ...agent, id: "review", status: "waiting" })
      emit({ type: "stage_started", stage_id: "test", kind: "tool", name: "verify_http" })
    })
    const work = await terminal.waitForFrame((frame) => frame.includes("1 waiting"))
    expect(work.split("\n")[2]).toMatch(/verify_http +00:00 +1 active/)
    expect(work).not.toContain("1 running")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Ctrl+O restores tool IDs and repeat failures without sending the draft", async () => {
  const { terminal, emit, sent } = await renderApp(88, 32)
  const keys = terminal.mockInput
  try {
    const reason = "Command isolation unavailable."
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "sandbox_activity", label: "Tool requested", text: "Turn 1 · bash · call_123\npwd" })
      emit({ type: "sandbox_activity", label: "Guest commands disabled", text: reason })
      emit({ type: "error", message: "Tool error: " + reason })
    })
    const compact = await terminal.waitForFrame(f => f.includes("Ctrl+O details"))
    expect(compact).toContain("bash  requested")
    expect(compact).toContain("pwd")
    expect(compact).not.toContain("call_123")
    expect(compact).toContain("Guest commands disabled  ×2")
    expect(compact.split(reason)).toHaveLength(2)
    await keys.typeText("next step")
    act(() => keys.pressKey("\x0f"))
    const full = await terminal.waitForFrame(f => f.includes("Ctrl+O summary"))
    expect(full).toContain("Turn 1 · bash · call_123")
    expect(full.split(reason)).toHaveLength(3)
    expect(full).toContain("next step")
    act(() => keys.pressTab())
    act(() => keys.pressKey("\x0f"))
    const back = await terminal.waitForFrame(f => f.includes("Ctrl+O details"))
    expect(back).toContain("▸ Transcript")
    expect(back).not.toContain("call_123")
    expect(back).toContain("next step")
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("only the busy indicator animates and reduced motion keeps the stage label and timer", async () => {
  const original = process.env.CIPHER_REDUCED_MOTION
  process.env.CIPHER_REDUCED_MOTION = "0"
  const { terminal, emit } = await renderApp(120, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "tool" })
      emit({ type: "stage_started", stage_id: "read", kind: "tool", name: "read_file" })
    })
    const first = await terminal.waitForFrame((frame) => frame.includes("Running read_file 00:00"))
    const phase = (frame: string) => frame.split("\n")[1].trim()
    expect(phase(first)).toMatch(/^[▛▜▟▙] Running read_file 00:00/)
    expect(first).not.toContain("TOOL CALLS")
    await act(async () => { await Bun.sleep(145) })
    await terminal.waitForFrame((frame) => phase(frame)[0] !== phase(first)[0])
    act(() => emit({ type: "status", phase: "approval" }))
    const waiting = await terminal.waitForFrame((frame) => frame.includes("! Approval needed"))
    expect(phase(waiting)).toBe("! Approval needed")
    process.env.CIPHER_REDUCED_MOTION = "1"
    act(() => emit({ type: "status", phase: "tool" }))
    const reduced = await terminal.waitForFrame((frame) => phase(frame).startsWith("▣ Running read_file"))
    expect(phase(reduced)).toMatch(/^▣ Running read_file 00:\d{2}/)
  } finally {
    if (original === undefined) delete process.env.CIPHER_REDUCED_MOTION
    else process.env.CIPHER_REDUCED_MOTION = original
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the composer submits while a model runs and displays steering acknowledgments", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => emit({ type: "status", phase: "model" }))
    await terminal.waitForFrame((frame) => frame.includes("Model running"))
    await terminal.mockInput.typeText("run tests")
    terminal.mockInput.pressEnter()
    await terminal.mockInput.typeText("/steer explain only")
    terminal.mockInput.pressEnter()
    expect(sent).toEqual([
      { type: "prompt", text: "run tests" },
      { type: "steer", text: "explain only" },
    ])

    act(() => emit({ type: "queued", kind: "steer", count: 1, text: "explain only" }))
    await terminal.waitForFrame((frame) => frame.includes("Steering queued"))
    act(() => emit({ type: "steering_applied", text: "explain only" }))
    await terminal.waitForFrame((frame) => frame.includes("Steering applied"))
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("timed stages update the same transcript rows and preserve summaries and approval previews", async () => {
  const { terminal, emit } = await renderApp(100, 32)
  try {
    act(() => {
      emit({ type: "status", phase: "model" })
      emit({ type: "message", role: "user", text: "Update README.md" })
      emit({ type: "stage_started", stage_id: "think-1", kind: "model" })
    })
    await terminal.waitForFrame((frame) => frame.includes("› Thinking · 0ms …"))
    await act(async () => { await Bun.sleep(125) })
    await terminal.waitForFrame((frame) => /Thinking · [1-9]\d*ms …/u.test(frame))

    act(() => {
      emit({ type: "stage_finished", stage_id: "think-1", duration_ms: 1200, outcome: "completed" })
      emit({ type: "stage_started", stage_id: "approval-1", kind: "approval", name: "edit" })
      emit({ type: "approval_required", approval_id: "a1", name: "edit", details: "README.md diff" })
    })
    const reviewing = await terminal.waitForFrame((frame) => frame.includes("Review edit"))
    expect(reviewing).toContain("! Waiting for approval ·")
    expect(reviewing).toContain("README.md diff")

    act(() => {
      emit({ type: "approval_resolved", approval_id: "a1" })
      emit({ type: "stage_finished", stage_id: "approval-1", duration_ms: 4600, outcome: "approved" })
      emit({ type: "stage_started", stage_id: "edit-1", kind: "tool", name: "edit" })
      emit({ type: "stage_finished", stage_id: "edit-1", duration_ms: 100, outcome: "completed" })
      emit({ type: "tool", name: "edit", phase: "finished", text: "Raw tool output" })
      emit({ type: "stage_started", stage_id: "think-2", kind: "model" })
      emit({ type: "stage_finished", stage_id: "think-2", duration_ms: 900, outcome: "completed" })
      emit({ type: "message", role: "assistant", text: "Updated README.md." })
      emit({ type: "status", phase: "idle" })
    })
    const summary = await terminal.waitForFrame((frame) => frame.includes("Updated README.md."))
    expect(summary).toMatch(/CIPHER +\n +Updated README\.md\./)
    expect(summary).toContain("✓ Thinking · 1.2s")
    expect(summary).toContain("✓ Review · 4.6s · Approved")
    expect(summary).toContain("✓ edit · 100ms")
    expect(summary).toContain("Thinking · 900ms")
    expect(summary.match(/Thinking ·/gu)).toHaveLength(2)
    expect(summary).not.toContain("Raw tool output")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("unsuccessful stages have distinct symbols and text even without color", async () => {
  const { terminal, emit, disconnect } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "tool" })
      emit({ type: "stage_started", kind: "tool", stage_id: "1", name: "read" })
      emit({ type: "stage_finished", stage_id: "1", duration_ms: 30, outcome: "failed" })
      emit({ type: "stage_started", kind: "approval", stage_id: "2", name: "edit" })
      emit({ type: "stage_finished", stage_id: "2", duration_ms: 300, outcome: "denied" })
      emit({ type: "stage_started", kind: "tool", stage_id: "3", name: "bash" })
      disconnect("offline")
    })
    const frame = await terminal.waitForFrame((frame) => frame.includes("Disconnected"))
    expect(frame).toContain("× read · 30ms · Failed")
    expect(frame).toContain("! Review · 300ms · Denied")
    expect(frame).toMatch(/– bash · .* · Interrupted/)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

const image = "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher-microvm"
const upload = {
  type: "approval_required", name: "upload_project", approval_id: "upload",
  details: "Send filtered project files to AWS?\nProject: /work/example\n" +
    `Destination: ${image} · version 1.0 · AWS profile default credentials\n` +
    "This includes non-ignored new files and future sessions in this project's linked worktrees. " +
    "AWS charges may apply. Revoke future uploads in /sandbox. Files already sent cannot be recalled.",
} satisfies WorkerEvent

test("project upload shows the full destination, consent scope and costs before the decision", async () => {
  const { terminal, emit, sent } = await renderApp(68, 46)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit(upload)
    })
    const frame = await terminal.waitForFrame(f => f.includes("Allow project"))
    expect(frame).toContain("Review project upload")
    expect(frame).toContain("Tab review")
    expect(frame).toMatch(/Project +\/work\/example/)
    expect(frame).toContain("┌─ Review project upload")
    const body = frame.replaceAll("│", "")
    expect(body.replace(/\s+/g, "")).toContain(image)
    expect(frame).toMatch(/Version +1\.0/)
    expect(frame).toMatch(/AWS profile +default credentials/)
    expect(body.replace(/\s+/g, " ")).toContain("future sessions in this project's linked worktrees.")
    expect(frame).toContain("AWS charges may apply.")
    expect(frame).toContain("Revoke future uploads in /sandbox.")
    expect(frame).toContain("Files already sent cannot be recalled.")
    const question = terminal.captureSpans().lines.flatMap(l => l.spans).find(s => s.text.includes("Send filtered"))!
    expect(question.attributes & TextAttributes.BOLD).toBe(TextAttributes.BOLD)
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("narrow uploads scroll without changing the draft or the default decision", async () => {
  const { terminal, emit, sent } = await renderApp(54, 24)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.mockInput.typeText("Save this draft")
    act(() => emit(upload))
    await terminal.waitForFrame(f => f.includes("Tab review"))
    act(() => terminal.mockInput.pressTab())
    const first = await terminal.waitForFrame(f => f.includes("▸ Deny"))
    expect(first).toContain("Send filtered project files to AWS?")
    expect(first).toContain("Allow project")
    expect(first).toContain("PgUp/PgDn")
    expect(first).toContain("/sandbox")
    act(() => terminal.resize(34, 12))
    const narrow = await terminal.waitForFrame(f => f.includes("▸ Deny") && !f.includes("AWS charges"))
    expect(narrow).toContain("PgUp/PgDn")
    expect(narrow).toContain("▸ Deny")
    for (let i = 0; i < 24; i++) act(() => terminal.mockInput.pressKey("\x1b[6~"))
    const bottom = await terminal.waitForFrame(f => f.includes("recalled."))
    expect(bottom).toContain("▸ Deny")
    expect(bottom).toContain("Save this draft")
    expect(sent).toEqual([])
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "upload", approved: false }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("sandbox activity stays in the transcript without taking approval focus", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => emit({ type: "approval_required", approval_id: "a1", name: "bash", details: "Run tests" }))
    await terminal.waitForFrame((frame) => frame.includes("Review bash"))
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    act(() => emit({ type: "sandbox_activity", label: "Sandbox activity", text: "Running \x1b[31mtests" }))
    const frame = await terminal.waitForFrame((frame) => frame.includes("Sandbox activity"))
    expect(frame).toContain("Running \\u001b[31mtests")
    expect(frame).toContain("▸ Deny")

    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "a1", approved: false }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("short reviews fit their content and long previews keep the decision and recent messages visible", async () => {
  const { terminal, emit, sent } = await renderApp(108, 24)
  const keys = terminal.mockInput
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "message", role: "user", text: "Fix the login test" })
      emit({ type: "message", role: "assistant", text: "I found the missing expiry check." })
      emit({ type: "approval_required", approval_id: "a", name: "edit", details: "auth.py\n+ check_expiry()" })
    })
    await keys.typeText("keep this draft")
    const small = await terminal.waitForFrame(f => f.includes("Needs review"))
    const rows = small.split("\n")
    const diff = rows.findIndex(row => row.includes("+ check_expiry()"))
    expect(small).toContain("Fix the login test")
    expect(rows[diff + 1]).toContain("Approve once")
    expect(small).toContain("keep this draft")
    act(() => {
      emit({ type: "approval_resolved", approval_id: "a" })
      emit({ ...upload, details: "line\n".repeat(40) + "Last line of consent" })
    })
    act(() => keys.pressTab())
    const long = await terminal.waitForFrame(f => f.includes("▸ Deny"))
    expect(long).toContain("I found the missing expiry check.")
    expect(long).toContain("Allow project")
    for (let i = 0; i < 12; i++) act(() => keys.pressKey("\x1b[6~"))
    const end = await terminal.waitForFrame(f => f.includes("Last line of consent"))
    expect(end).toContain("▸ Deny")
    expect(end).toContain("keep this draft")
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("review defaults to deny and preserves the composer draft", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.mockInput.typeText("continue")
    act(() => emit({ type: "approval_required", approval_id: "a1", name: "edit", details: "--- a/README.md\n+New title" }))
    const review = await terminal.waitForFrame((frame) => frame.includes("Review edit"))
    expect(review).toContain("README.md")
    expect(review).toContain("continue")
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "a1", approved: false }])

    act(() => emit({ type: "approval_resolved", approval_id: "a1" }))
    await terminal.waitForFrame((frame) => !frame.includes("Review edit"))
    terminal.mockInput.pressEnter()
    expect(sent[1]).toEqual({ type: "prompt", text: "continue" })
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Approve all covers this folder for the session after worker confirmation", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => {
      emit({ type: "execution_mode", mode: "local" })
      emit({ type: "status", phase: "approval" })
      emit({ type: "approval_required", approval_id: "a", name: "edit", details: "+new", allow_all: true })
    })
    const review = await terminal.waitForFrame((frame) => frame.includes("Review edit"))
    expect(review).toContain("Approve all")
    expect(review).toContain("this folder for this session")
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    act(() => terminal.mockInput.pressArrow("right"))
    await terminal.waitForFrame((frame) => frame.includes("▸ Approve once"))
    act(() => terminal.mockInput.pressArrow("right"))
    await terminal.waitForFrame((frame) => frame.includes("▸ Approve all"))
    act(() => terminal.mockInput.pressEnter())
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "a", approved: true, all: true }])
    const waiting = await terminal.waitForFrame((frame) => frame.includes("Sending approval"))
    expect(waiting).not.toContain("Approve all active")
    act(() => {
      emit({ type: "approval_resolved", approval_id: "a" })
      emit({ type: "approval_state", active: true })
      emit({ type: "status", phase: "tool" })
    })
    const active = await terminal.waitForFrame((frame) => frame.includes("Running tool"))
    expect(active.split("\n")[0]).toMatch(/CIPHER.*Local +Sandbox pending +Approve all active/)
    expect(active).toContain("/approvals off")
    act(() => {
      emit({ type: "cleared" })
      emit({ type: "message", role: "user", text: "Next prompt" })
    })
    expect(await terminal.waitForFrame((frame) => frame.includes("Next prompt"))).toContain("Approve all active")
    await terminal.mockInput.typeText("/keep web")
    act(() => terminal.mockInput.pressEnter())
    expect(sent[1]).toEqual({ type: "keep_service", name: "web" })
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each([
  ["local", "Review local patch"],
  ["microvm", "Review sandbox patch"],
] as const)("/apply requires a separate %s patch review", async (mode, title) => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "execution_mode", mode })
      emit({ type: "status", phase: "idle" })
      emit({ type: "approval_state", active: true })
    })
    expect(await terminal.waitForFrame((frame) => frame.includes("Ready"))).not.toContain("/apply")
    act(() => emit({ type: "publication", state: "review", turn: 1, verified: false, files: 1 }))
    await terminal.waitForFrame(f => f.includes("/apply review patch"))
    await terminal.mockInput.typeText("/apply")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "apply_patch" }])
    act(() => emit({ type: "approval_required", approval_id: "a", name: "apply_patch", details: "+new", allow_all: true }))
    act(() => terminal.mockInput.pressTab())
    const review = await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    expect(review).toContain(title)
    expect(review).toContain("Apply locally")
    expect(review).not.toContain("this session")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a protected action preserves the grant until the worker confirms revocation", async () => {
  const { terminal, emit, sent } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "execution_mode", mode: "local" })
      emit({ type: "status", phase: "approval" })
      emit(context)
      emit({ type: "approval_state", active: true })
      emit({ type: "approval_required", approval_id: "b", name: "bash", details: "Delete a file" })
    })
    const review = await terminal.waitForFrame((frame) => frame.includes("Delete a file"))
    expect(review.split("\n")[0]).toContain("Approve all active")
    expect(review.split("\n")[1]).toContain("Local Sandbox pending")
    expect(review.split("\n")[1]).toContain("60%")
    expect(review.match(/Approve all/g)).toHaveLength(1)
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressEnter())
    expect(sent[0]).toEqual({ type: "approval", approval_id: "b", approved: false })
    act(() => {
      emit({ type: "approval_resolved", approval_id: "b" })
      emit({ type: "verification", name: "tests", status: "running", duration_ms: 0, existing: 0, repairs: 0 })
    })
    await terminal.waitForFrame((frame) => frame.includes("tests running"))
    await terminal.mockInput.typeText("/approvals off")
    act(() => terminal.mockInput.pressEnter())
    expect(sent[1]).toEqual({ type: "approvals_off" })
    expect(terminal.captureCharFrame()).toContain("Approve all active")
    act(() => emit({ type: "approval_state", active: false }))
    const off = await terminal.waitForFrame((frame) => frame.includes("Approve all disabled"))
    expect(off).not.toContain("Approve all active")
    expect(off).toContain("tests running")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each([
  ["save_memory", "Reject", "Save locally"],
  ["discard_memory", "Keep pending", "Discard"],
  ["retry_extraction", "Skip", "Retry"],
  ["retry_save", "Discard unsaved", "Retry"],
] as const)("the %s review explains both choices and lets Escape cancel", async (name, no, yes) => {
  const { terminal, emit, sent } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit(context)
      emit({ type: "approval_required", approval_id: "m", name, details: "Project memory diff" })
    })
    const prompt = await terminal.waitForFrame((frame) => frame.includes("Project memory diff"))
    expect(prompt).toContain(no)
    expect(prompt).toContain(yes)
    act(() => terminal.mockInput.pressTab())
    const focused = await terminal.waitForFrame((frame) => frame.includes("Esc cancel"))
    expect(focused).toContain("60%")
    // A lone Escape is delayed while the terminal waits for a possible key sequence.
    await act(async () => {
      terminal.mockInput.pressEscape()
      await Bun.sleep(40)
    })
    await terminal.waitForFrame((frame) => frame.includes("Sending decision"))
    expect(sent).toEqual([{ type: "approval", approval_id: "m", approved: false, cancelled: true }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each([
  ["save_memory", "/steer explain"],
  ["save_memory", "continue"],
  ["apply_patch", "/steer explain"],
] as const)("%s keeps the review actionable and preserves the draft for %s", async (name, draft) => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit({ type: "approval_required", approval_id: "r", name, details: "Proposed diff" })
    })
    await terminal.waitForFrame((frame) => frame.includes("Proposed diff"))
    await terminal.mockInput.typeText(draft)
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([])
    const review = await terminal.waitForFrame((frame) => frame.includes("Finish the review"))
    expect(review).toContain(draft)
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "r", approved: false }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a failed save can be retried without clearing the conversation prematurely", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "message", role: "user", text: "Keep until cleared" })
    })
    await terminal.waitForFrame((frame) => frame.includes("Keep until cleared"))
    await terminal.mockInput.typeText("/clear")
    terminal.mockInput.pressEnter()
    act(() => emit({ type: "approval_required", approval_id: "m", name: "retry_save", details: "MEMORY.md changed" }))
    await terminal.waitForFrame((frame) => frame.includes("MEMORY.md changed"))
    act(() => terminal.mockInput.pressTab())
    const retry = await terminal.waitForFrame((frame) => frame.includes("▸ Retry"))
    expect(retry).toContain("Keep until cleared")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([
      { type: "command", name: "clear" },
      { type: "approval", approval_id: "m", approved: true },
    ])
    act(() => {
      emit({ type: "approval_resolved", approval_id: "m" })
      emit({ type: "cleared" })
      emit({ type: "status", phase: "idle" })
    })
    const cleared = await terminal.waitForFrame((frame) => !frame.includes("Keep until cleared"))
    expect(cleared).toContain("Message Cipher")
    expect(cleared).not.toContain("MEMORY.md changed")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("steering and queued prompts can be sent directly from the composer during approval", async () => {
  const { terminal, emit, sent } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit({ type: "approval_required", approval_id: "a2", name: "bash", details: "Command: bun test\nDirectory: /test/workspace" })
    })
    const preview = await terminal.waitForFrame((frame) => frame.includes("Review bash"))
    expect(preview).toContain("Command: bun test")
    expect(preview).toContain("Approve once")
    expect(preview).toContain("Enter send")
    expect(preview).toContain("/steer")
    expect(preview).not.toContain("Backend logs")

    await terminal.mockInput.typeText("run after the current task")
    terminal.mockInput.pressEnter()
    await terminal.mockInput.typeText("/steer just explain")
    act(() => terminal.mockInput.pressEnter())
    await terminal.waitForFrame((frame) => frame.includes("Sending steering"))
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([
      { type: "prompt", text: "run after the current task" },
      { type: "steer", text: "just explain" },
    ])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("approval submitted first remains ahead of steering in the outgoing requests", async () => {
  const { terminal, emit, sent } = await renderApp()
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit({ type: "approval_required", approval_id: "a3", name: "edit", details: "+New title" })
    })
    await terminal.waitForFrame((frame) => frame.includes("Review edit"))
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressKey(KeyCodes.ARROW_RIGHT))
    await terminal.waitForFrame((frame) => frame.includes("▸ Approve once"))
    act(() => terminal.mockInput.pressEnter())
    act(() => terminal.mockInput.pressEnter())

    act(() => terminal.mockInput.pressTab({ shift: true }))
    await terminal.waitForFrame((frame) => frame.includes("Enter send"))
    await terminal.mockInput.typeText("/steer explain after editing")
    terminal.mockInput.pressEnter()
    expect(sent).toEqual([
      { type: "approval", approval_id: "a3", approved: true },
      { type: "steer", text: "explain after editing" },
    ])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a mouse release over Approve does not count as a click on the control", async () => {
  const { terminal, emit, sent } = await renderApp(88, 24, true)
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit({ type: "approval_required", approval_id: "a4", name: "edit", details: "+New title" })
    })
    const frame = await terminal.waitForFrame((frame) => frame.includes("Approve once"))
    const rows = frame.split("\n")
    const y = rows.findIndex((line) => line.includes("Approve once"))
    const x = rows[y].indexOf("Approve once")
    await act(async () => {
      await terminal.mockMouse.pressDown(x, y - 1)
      await terminal.mockMouse.release(x, y)
    })
    expect(sent).toEqual([])

    await act(async () => terminal.mockMouse.click(x, y))
    expect(sent).toEqual([{ type: "approval", approval_id: "a4", approved: true }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the manual developer log path stays visible while the worker starts", async () => {
  const devLogPath = "/test/dev directory/backend.log"
  const { terminal, emit } = await renderApp(88, 24, false, devLogPath)
  try {
    const startup = await terminal.waitForFrame((frame) => frame.includes(devLogPath))
    expect(startup).toContain("Backend log")
    act(() => emit({ type: "status", phase: "idle" }))
    const ready = await terminal.waitForFrame((frame) => frame.includes("Ready"))
    expect(ready).toContain(devLogPath)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("exit offers review before closing and waits for the worker to finish", async () => {
  const { terminal, emit, sent, exited } = await renderApp(48, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit(context)
      emit({ type: "memory_pending", count: 2 })
    })
    const ready = await terminal.waitForFrame((frame) => frame.includes("Ready"))
    expect(ready).not.toContain("unsaved")
    act(() => terminal.mockInput.pressCtrlC())
    const menu = await terminal.waitForFrame((frame) => frame.includes("▸ Review memories"))
    expect(menu).toContain("2 unsaved memory suggestions")
    expect(menu).toContain("Discard and exit")
    expect(menu).toContain("Esc cancel")
    expect(menu).toContain("60%")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "command", name: "exit" }])
    expect(exited()).toBe(false)
    act(() => emit({ type: "approval_required", approval_id: "q", name: "save_memory", details: "Local diff" }))
    await terminal.waitForFrame((frame) => frame.includes("Local diff"))
    act(() => terminal.mockInput.pressTab())
    act(() => terminal.mockInput.pressArrow("right"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent[1]).toEqual({ type: "approval", approval_id: "q", approved: true })
    expect(exited()).toBe(false)
    act(() => emit({ type: "exit_ready" }))
    expect(exited()).toBe(true)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("cancel restores the draft and discard exits without a memory write", async () => {
  const { terminal, emit, sent, exited } = await renderApp()
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "memory_pending", count: 1 })
    })
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("unfinished draft")
    act(() => terminal.mockInput.pressCtrlC())
    await terminal.waitForFrame((frame) => frame.includes("1 unsaved memory suggestion"))
    act(() => terminal.mockInput.pressArrow("up"))
    await terminal.waitForFrame((frame) => frame.includes("▸ Cancel"))
    act(() => terminal.mockInput.pressEnter())
    await terminal.waitForFrame((frame) => !frame.includes("Discard and exit") && frame.includes("unfinished draft"))
    expect(exited()).toBe(false)
    act(() => terminal.mockInput.pressCtrlC())
    act(() => terminal.mockInput.pressArrow("down"))
    await terminal.waitForFrame((frame) => frame.includes("▸ Discard and exit"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([])
    expect(exited()).toBe(true)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Ctrl+C copies selected text before checking pending suggestions and exits directly for an empty queue", async () => {
  const { terminal, emit, sent, exited } = await renderApp(88, 24, true)
  const copy = spyOn(terminal.renderer, "copyToClipboardOSC52").mockReturnValue(true)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "message", role: "assistant", text: "Copy this sentence" })
      emit({ type: "memory_pending", count: 1 })
    })
    const frame = await terminal.waitForFrame((frame) => frame.includes("Copy this sentence"))
    const lines = frame.split("\n")
    const y = lines.findIndex((line) => line.includes("Copy this sentence"))
    const x = lines[y].indexOf("Copy this sentence")
    await act(async () => terminal.mockMouse.drag(x, y, x + 7, y))
    act(() => terminal.mockInput.pressCtrlC())
    expect(copy).toHaveBeenCalledTimes(1)
    expect(exited()).toBe(false)
    expect(terminal.captureCharFrame()).not.toContain("Discard and exit")
    act(() => {
      terminal.renderer.clearSelection()
      emit({ type: "memory_pending", count: 0 })
    })
    act(() => terminal.mockInput.pressCtrlC())
    expect(exited()).toBe(true)
    expect(sent).toEqual([])
  } finally {
    copy.mockRestore()
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

function firstDraft(text: string) {
  const { dev, ino } = statSync(import.meta.dir, { bigint: true })
  const identity: [string, string] = [String(dev), String(ino)]
  return { text, submitted: true, identity }
}

test("the first queued message stays in its original chat until its worker accepts it", async () => {
  const draft = { ...firstDraft("Build a game"), nextText: "Second draft", sessions: true }
  const { terminal, sent, emit } = await renderApp(88, 24, false, undefined, import.meta.dir, draft)
  try {
    const frame = await terminal.waitForFrame(f => f.includes("Queued") && f.includes(draft.text))
    expect(frame).toContain("▸ conversations")
    expect(frame).toContain(draft.nextText)
    act(() => terminal.mockInput.pressKey("\x02"))
    expect(sent).toEqual([])
    act(() => emit({ type: "status", phase: "idle" }))
    expect(sent).toEqual([{ type: "prompt", text: draft.text, workspace_identity: draft.identity,
      request_id: expect.stringMatching(/^[a-f0-9]{32}$/) }])
    const request = sent[0]
    if (request.type !== "prompt") throw new Error("Expected queued prompt")
    act(() => emit({ type: "prompt_accepted", request_id: "0".repeat(32) }))
    await terminal.waitForFrame(f => f.includes("Queued"))
    act(() => emit({ type: "prompt_accepted", request_id: request.request_id! }))
    await terminal.waitForFrame(f => !f.includes("Queued") && f.includes(draft.nextText))
    act(() => emit({ type: "status", phase: "idle" }))
    act(() => terminal.mockInput.pressKey("\x0e"))
    act(() => emit({ type: "status", phase: "idle" }))
    const next = await terminal.waitForFrame(f => !f.includes(draft.nextText))
    expect(next).not.toContain("Queued")
    expect(sent).toHaveLength(1)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each(["rejected", "disconnected"])("a %s startup prompt is recoverable alongside newer input", async reason => {
  const draft = firstDraft("Original message")
  const { terminal, sent, emit, disconnect } = await renderApp(56, 16, false, undefined, import.meta.dir, draft)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    const request = sent[0]
    if (request.type !== "prompt") throw new Error("Expected queued prompt")
    await terminal.mockInput.typeText("New draft")
    act(() => {
      if (reason === "disconnected") disconnect("Worker stopped")
      else emit({ type: "prompt_rejected", request_id: request.request_id!, message: "Please retry" })
    })
    const frame = await terminal.waitForFrame(f => f.includes("Draft kept"))
    expect(frame).toContain("New draft")
    expect(frame).toContain(draft.text)
    expect(frame).not.toContain("Queued")
    expect(sent).toHaveLength(1)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each(["/settings", "Changed folder"])("startup leaves %s editable without automatic delivery", async text => {
  const draft = firstDraft(text)
  if (!text.startsWith("/")) draft.identity[1] = "0"
  const { terminal, sent, emit } = await renderApp(56, 16, false, undefined, import.meta.dir, draft)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame(f => f.includes(text) && !f.includes("Queued"))
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

async function renderApp(width = 88, height = 24, useMouse = false, devLogPath?: string, workspace = "/test/workspace",
  initialDraft?: ReturnType<typeof firstDraft>) {
  const sent: WorkerRequest[] = []
  const lifecycle: string[] = []
  let didExit = false
  let receive: ((event: WorkerEvent) => void) | undefined
  let closeWorker: ((reason: string) => void) | undefined
  const terminal = await testRender(
    <App
      initialDraft={initialDraft}
      workspace={workspace}
      devLogPath={devLogPath}
      workerFor={(folder) => (handle, disconnected) => {
        closeWorker = disconnected
        lifecycle.push(folder)
        receive = handle
        return {
          async send(request) {
            sent.push(request)
          },
          async close() { lifecycle.push("closed") },
        }
      }}
      onExit={() => { didExit = true }}
    />,
    { width, height, useMouse, exitOnCtrlC: false },
  )
  await terminal.waitForFrame((frame) => frame.includes("Starting worker"))
  return {
    terminal,
    sent,
    lifecycle,
    exited: () => didExit,
    disconnect(reason: string) {
      if (!closeWorker) throw new Error("No worker connected.")
      closeWorker(reason)
    },
    emit(event: WorkerEvent) {
      if (!receive) throw new Error("Worker event handler is missing.")
      receive(event)
    },
  }
}

test("persistent trust requires a separate confirmation and cannot grant task approval", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => emit({ type: "status", phase: "approval" }))
    act(() => emit({ type: "approval_required", approval_id: "check", name: "verification", details: "pytest", allow_all: true }))
    await terminal.waitForFrame((frame) => frame.includes("Review verification"))
    await terminal.mockInput.typeText("testing")
    act(() => terminal.mockInput.pressTab())
    const review = await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    expect(review).toContain("testing")
    expect(review).toContain("t Trust command")
    act(() => terminal.mockInput.pressKey(KeyCodes.ARROW_RIGHT))
    await terminal.waitForFrame((frame) => frame.includes("▸ Approve once"))
    act(() => terminal.mockInput.pressKey(KeyCodes.ARROW_RIGHT))
    await terminal.waitForFrame((frame) => frame.includes("▸ Approve all"))
    act(() => terminal.mockInput.pressKey("t"))
    const confirm = await terminal.waitForFrame((frame) => frame.includes("▸ Back"))
    expect(confirm).toContain("across tasks")
    expect(confirm).toContain("pytest")
    expect(confirm).not.toContain("Approve all")
    expect(sent).toEqual([])
    act(() => terminal.mockInput.pressKey(KeyCodes.ARROW_RIGHT))
    await terminal.waitForFrame((frame) => frame.includes("▸ Trust command"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "check", approved: true, trust: true }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a small review keeps both the approval shortcut and agent focus visible", async () => {
  const { terminal, emit } = await renderApp(34, 12)
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit({ ...agent, status: "waiting" })
      emit({ type: "verification", name: "tests", status: "running", duration_ms: 0, existing: 0, repairs: 0 })
      emit({ type: "approval_required", approval_id: "check", name: "verification", details: "pytest", allow_all: true })
    })
    const review = await terminal.waitForFrame((frame) => frame.includes("Trust command"))
    expect(review).toContain("Tab review")
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    act(() => terminal.mockInput.pressTab())
    const agents = await terminal.waitForFrame((frame) => frame.includes("▸ Agents"))
    expect(agents).toContain("Enter inspect")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("narrow verification keeps task approval and trust separately clickable", async () => {
  const { terminal, emit, sent } = await renderApp(34, 12, true)
  async function click(frame: string, label: string) {
    const rows = frame.split("\n")
    const y = rows.findIndex((line) => line.includes(label))
    expect(y).toBeGreaterThanOrEqual(0)
    await act(async () => terminal.mockMouse.click(rows[y].indexOf(label), y))
  }
  try {
    act(() => {
      emit({ type: "status", phase: "approval" })
      emit(context)
      emit({ type: "verification", name: "tests", status: "running", duration_ms: 0, existing: 0, repairs: 0 })
      emit({ type: "approval_required", approval_id: "check", name: "verification", details: "pytest", allow_all: true })
    })
    const review = await terminal.waitForFrame((frame) => frame.includes("Review verification"))
    expect(review).toContain("pytest")
    expect(review).toContain("Approve once")
    expect(review).toContain("Approve all")
    expect(review).toContain("Tab review · Enter send · /steer")
    act(() => terminal.mockInput.pressTab({ shift: true }))
    const transcript = await terminal.waitForFrame((frame) => frame.includes("PgUp/PgDn scroll"))
    expect(transcript).toContain("▸ Transcript")
    expect(transcript).toContain("Tab compose")
    act(() => terminal.mockInput.pressTab())
    await click(await terminal.waitForFrame((frame) => frame.includes("Enter send")), "Trust command")
    const confirm = await terminal.waitForFrame((frame) => frame.includes("▸ Back"))
    expect(sent).toEqual([])
    await click(confirm, "Back")
    const again = await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    expect(again).toContain("Enter confirm")
    await click(again, "Approve all")
    expect(sent).toEqual([{ type: "approval", approval_id: "check", approved: true, all: true }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("review restores transcript focus and cannot extend a one-time exception", async () => {
  const workspace = "/long-path".repeat(10) + "/project"
  const { terminal, emit, sent } = await renderApp(80, 24, false, undefined, workspace)
  try {
    act(() => emit({ type: "status", phase: "model" }))
    act(() => terminal.mockInput.pressTab())
    const focused = await terminal.waitForFrame((frame) => frame.includes("▸ Transcript"))
    expect(focused).not.toContain("▸ Message")
    expect(focused.split("\n")[0]).toMatch(/▸ Transcript +project/u)
    expect(focused.split("\n")[1]).toContain("Model running")
    act(() => emit({ type: "approval_required", approval_id: "outside", name: "edit", details: "Outside workspace" }))
    act(() => terminal.mockInput.pressTab({ shift: true }))
    const review = await terminal.waitForFrame((frame) => frame.includes("▸ Deny"))
    expect(review).not.toContain("Approve all")
    expect(review).not.toContain("Trust command")
    act(() => terminal.mockInput.pressArrow("right"))
    act(() => terminal.mockInput.pressArrow("right"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "approval", approval_id: "outside", approved: true }])
    act(() => emit({ type: "approval_resolved", approval_id: "outside" }))
    const restored = await terminal.waitForFrame((frame) => !frame.includes("Review edit"))
    expect(restored).toContain("▸ Transcript")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("verification progress keeps composer focus at compact and standard widths", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => emit({ type: "status", phase: "model" }))
    await terminal.waitForFrame((frame) => frame.includes("Model running"))
    await terminal.mockInput.typeText("keep")
    const check = {
      type: "verification", name: "tests", status: "running", duration_ms: 0, existing: 0, repairs: 0,
    } as const
    act(() => emit(check))
    await terminal.waitForFrame((frame) => frame.includes("tests running"))
    act(() => emit({ ...check, status: "failed", duration_ms: 450, existing: 2, repairs: 1 }))
    const frame = await terminal.waitForFrame((frame) => frame.includes("tests failed"))
    expect(frame).toContain("450ms")
    expect(frame).toContain("2 existing")
    expect(frame).toContain("1 repair")
    act(() => terminal.resize(48, 12))
    await terminal.waitForFrame((frame) => frame.includes("tests failed") && frame.includes("keep"))
    await terminal.mockInput.typeText(" going")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "keep going" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("Escape interrupts a running verification and keeps the draft", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Ready"))
    await terminal.mockInput.typeText("/verify")
    act(() => terminal.mockInput.pressEnter())
    const event = {
      type: "verification", name: "tests", status: "running", duration_ms: 0, existing: 0, repairs: 0,
    } as const
    act(() => emit(event))
    await terminal.waitForFrame((frame) => frame.includes("Esc stop checks"))
    await terminal.mockInput.typeText("continue")
    await act(async () => {
      terminal.mockInput.pressEscape()
      await Bun.sleep(40)
    })
    act(() => emit({ ...event, status: "cancelled" }))
    await terminal.waitForFrame((frame) => frame.includes("cancelled") && frame.includes("continue"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([
      { type: "command", name: "verify" },
      { type: "cancel_verification" },
      { type: "prompt", text: "continue" },
    ])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("/usage shows the selected session breakdown without sending chat", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ ...usage, input_tokens: 980, output_tokens: 7, completed_agents: 3, partial: false,
        models: [{ provider: "custom", model: "test", cost: 0.06, source: "estimate" }] })
    })
    const idle = await terminal.waitForFrame(f => f.includes("Ready"))
    expect(idle).not.toMatch(/987 tokens|\$0.06|\/usage/)
    await terminal.mockInput.typeText("/usage")
    act(() => terminal.mockInput.pressEnter())
    const frame = await terminal.waitForFrame((f) => f.includes("custom/test"))
    expect(frame).toContain("980 in · 7 out")
    expect(frame).toContain("3 subagents completed")
    expect(frame).toContain("$0.06 estimated")
    expect(frame).toContain("Infrastructure unknown")
    expect(sent).toEqual([])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("new chats share the pending history read and reopening shows all loaded titles during refresh", async () => {
  const reads: PromiseWithResolvers<SavedChat[]>[] = []
  const saved = { id: "1".repeat(32), workspace: "/test", original_workspace: "/test",
    title: "Explain this codebase", model: "test", execution: "local", updated_at: 10 } satisfies SavedChat
  const second = { ...saved, id: "2".repeat(32), title: "Can you build a snake game", updated_at: 5 }
  const terminal = await testRender(
    <App workspace="/test" onExit={() => {}} history={() => {
      const read = Promise.withResolvers<SavedChat[]>()
      reads.push(read)
      return read.promise
    }} workerFor={() => emit => {
      emit({ type: "status", phase: "idle" })
      return { async send() {}, async close() {} }
    }} />, { width: 80, height: 24, exitOnCtrlC: false })
  const keys = terminal.mockInput
  try {
    expect(reads).toHaveLength(1)
    act(() => keys.pressKey("\x0e"))
    act(() => keys.pressKey("\x02"))
    await terminal.waitForFrame(f => f.includes("Loading history"))
    expect(reads).toHaveLength(1)
    await act(async () => reads[0].resolve([saved, second]))
    const first = await terminal.waitForFrame(f => f.includes("Can you build"))
    expect(first).toContain("Explain this code…")
    expect(first).toContain("Can you build a s…")
    act(() => keys.pressKey("\x02"))
    await terminal.waitForFrame(f => !f.includes("conversations"))
    act(() => keys.pressKey("\x02"))
    const reopened = await terminal.waitForFrame(f => f.includes("▸ conversations"))
    expect(reopened).toContain("Explain this code…")
    expect(reopened).toContain("Can you build a s…")
    expect(reopened).not.toContain("Loading history")
    expect(reads).toHaveLength(2)
    await act(async () => reads[1].resolve([{ ...saved, title: "Updated title" }]))
    const refreshed = await terminal.waitForFrame(f => f.includes("Updated title"))
    expect(refreshed).not.toContain("Can you build")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the sidebar keeps the saved title before, during and after replay", async () => {
  const saved = { id: "225a7f74".repeat(4), workspace: "/test", original_workspace: "/test",
    title: "Fix the login page", model: "test", execution: "local" as const, updated_at: 100 }
  let replay: ((event: WorkerEvent) => void) | undefined
  const terminal = await testRender(
    <App workspace="/test" onExit={() => {}} history={async () => [saved]}
      workerFor={(_, id) => emit => {
        if (id) replay = emit
        else emit({ type: "status", phase: "idle" })
        return { async send() {}, async close() {} }
      }} />, { width: 156, height: 32, exitOnCtrlC: false })
  const keys = terminal.mockInput
  try {
    await act(async () => keys.pressKey("\x02"))
    const initial = await terminal.waitForFrame(f => f.includes(saved.title))
    expect(initial).not.toContain("225a7f74")
    expect(replay).toBeUndefined()
    act(() => keys.pressKey("END"))
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Starting") && !f.includes("conversations"))
    await act(async () => keys.pressKey("\x02"))
    const opening = await terminal.waitForFrame(f => f.includes("▸ conversations"))
    expect(opening).toContain(saved.title)
    expect(opening).not.toContain("225a7f74")
    act(() => {
      replay!({ type: "session_opened", id: saved.id, workspace: saved.workspace, model: saved.model, title: saved.title })
      replay!({ type: "message", role: "user", text: "Latest request after compaction" })
      replay!({ type: "status", phase: "idle" })
    })
    const loaded = await terminal.waitForFrame(f => f.includes("Latest request after compaction"))
    expect(loaded).toContain("▏ " + saved.title)
    expect(loaded).not.toContain("225a7f74")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("two live chats keep separate drafts and approvals through resize and disconnect", async () => {
  const workers: { emit: (e: WorkerEvent) => void; disconnect: (why: string) => void; sent: WorkerRequest[]; closed: boolean }[] = []
  const terminal = await testRender(
    <App workspace="/test" workerFor={() => (emit, disconnect) => {
      const item = { emit, disconnect, sent: [] as WorkerRequest[], closed: false }
      workers.push(item)
      return { async send(request) { item.sent.push(request) }, async close() { item.closed = true } }
    }} onExit={() => {}} />, { width: 120, height: 40, exitOnCtrlC: false })
  const keys = terminal.mockInput
  try {
    act(() => workers[0].emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame(f => f.includes("Ready"))
    await keys.typeText("Login draft")
    act(() => keys.pressKey("\x02"))
    await terminal.waitForFrame(f => f.includes("▸ conversations"))
    act(() => keys.pressEnter())
    expect(workers).toHaveLength(2)
    act(() => workers[1].emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame(f => f.includes("Ready") && !f.includes("Login draft"))
    await keys.typeText("Billing draft")
    const review = { type: "approval_required", approval_id: "same", name: "bash" } as const
    act(() => {
      workers[0].emit({ ...review, details: "Login request" })
      workers[1].emit({ ...review, details: "Billing request" })
      terminal.resize(80, 24)
    })
    const narrow = await terminal.waitForFrame(f => f.includes("Billing request") && f.includes("waiting for approval"))
    expect(narrow).not.toContain("Login request")
    expect(narrow).toContain("Billing draft")
    act(() => keys.pressTab())
    act(() => keys.pressEnter())
    expect(workers[0].sent.filter(e => e.type !== "changes")).toHaveLength(0)
    expect(workers[1].sent.filter(e => e.type !== "changes")).toEqual([{ type: "approval", approval_id: "same", approved: false }])
    act(() => keys.pressKey("\x02"))
    act(() => keys.pressKey("END"))
    act(() => keys.pressEnter())
    act(() => workers[1].disconnect("gone"))
    const restored = await terminal.waitForFrame(f => f.includes("Login request") && f.includes("Login draft"))
    expect(restored).not.toContain("gone")
    expect(workers[0].closed).toBe(false)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test.each([40, 80, 156])("panels open on demand and dismiss back to the draft at %i columns", async width => {
  const { terminal, emit, sent } = await renderApp(width, 24, true)
  const keys = terminal.mockInput
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    const start = await terminal.waitForFrame(f => f.includes("Ready"))
    expect(start).not.toMatch(/conversations|Reading changes/)
    expect(sent).toEqual([])
    await keys.typeText("draft")
    const draft = () => terminal.waitForFrame(f => f.includes("draft") && !/conversations|Reading changes/.test(f))
    for (const [shortcut, label] of [["\x02", "▸ conversations"], ["\x07", "▸ changes"]]) {
      act(() => keys.pressKey(shortcut))
      const open = await terminal.waitForFrame(f => f.includes(label))
      expect(open.includes("draft")).toBe(width >= 68)
      act(() => keys.pressKey(shortcut))
      await draft()
    }
    act(() => keys.pressKey("\x02"))
    act(() => keys.pressTab())
    await draft()
    if (width >= 68) {
      act(() => keys.pressKey("\x02"))
      await terminal.waitForFrame(f => f.includes("▸ conversations"))
      await act(async () => terminal.mockMouse.click(width - 3, 12))
      await draft()
    }
    await keys.typeText(" kept")
    act(() => keys.pressEnter())
    expect(sent).toEqual([{ type: "changes" }, { type: "prompt", text: "draft kept" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("only the requested panel remains open across resizes until Escape restores the draft", async () => {
  const { terminal, emit, sent } = await renderApp(120, 40)
  const keys = terminal.mockInput
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame(f => f.includes("Ready"))
    await keys.typeText("still here")
    act(() => keys.pressKey("\x02"))
    act(() => keys.pressKey("\x07"))
    const changes = await terminal.waitForFrame(f => f.includes("▸ changes"))
    expect(changes).not.toContain("conversations")
    expect(sent).toEqual([{ type: "changes" }])
    act(() => emit({ type: "changes", truncated: true, files: [
      { path: "src/app.tsx", text: "-before\n+after", owned: true },
      { path: "long/".repeat(12) + "image.png", text: "Binary file", owned: false },
    ] }))
    const wide = await terminal.waitForFrame(f => f.includes("+ after"))
    expect(wide).toContain("Verified session edit")
    act(() => keys.pressArrow("down"))
    act(() => terminal.resize(80, 24))
    const narrow = await terminal.waitForFrame(f => f.includes("Binary file"))
    expect(narrow).not.toContain("+ new conversation")
    expect(narrow).toContain("still here")
    act(() => keys.pressKey("\x02"))
    await terminal.waitForFrame(f => f.includes("▸ conversations") && !f.includes("Binary file"))
    act(() => terminal.resize(40, 16))
    await terminal.waitForFrame(f => f.includes("▸ conversations") && !f.includes("still here"))
    act(() => terminal.resize(120, 40))
    const restored = await terminal.waitForFrame(f => f.includes("▸ conversations") && f.includes("still here"))
    expect(restored).not.toContain("Binary file")
    expect(sent).toHaveLength(1)
    await act(async () => { keys.pressEscape(); await Bun.sleep(40) })
    await terminal.waitForFrame(f => f.includes("▸ Message") && !f.includes("conversations"))
    act(() => keys.pressEnter())
    expect(sent.at(-1)).toEqual({ type: "prompt", text: "still here" })
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("finishing memory review still warns before losing an unapplied patch", async () => {
  const { terminal, emit, exited } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "publication", state: "review", turn: 1, verified: false, files: 1 })
    })
    act(() => emit({ type: "exit_ready" }))
    await terminal.waitForFrame(frame => frame.includes("unapplied changes"))
    expect(exited()).toBe(false)
    act(() => terminal.mockInput.pressKey("y"))
    expect(exited()).toBe(true)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a verified conflict still defaults to deny and needs a separate merge approval", async () => {
  const { terminal, emit, sent } = await renderApp(80, 24)
  try {
    act(() => {
      emit({ type: "status", phase: "idle" })
      emit({ type: "merge_state", state: "denied", message: "Declined. Use /merge to retry." })
    })
    await terminal.waitForFrame(frame => frame.includes("Declined. Use /merge"))
    await terminal.mockInput.typeText("/merge")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "merge" }])
    act(() => {
      emit({ type: "merge_state", state: "checking", message: "Checking the combined result." })
      emit({ type: "approval_required", approval_id: "merge", name: "merge_conflict",
        details: "main · Verified\n-parent\n+both", allow_all: true })
    })
    const frame = await terminal.waitForFrame(text => text.includes("Merge locally"))
    expect(frame).toContain("Review resolved conflict")
    expect(frame).not.toContain("Approve all")
    act(() => terminal.mockInput.pressTab())
    await terminal.waitForFrame(text => text.includes("▸ Deny"))
    act(() => terminal.mockInput.pressArrow("right"))
    act(() => terminal.mockInput.pressEnter())
    expect(sent.at(-1)).toEqual({ type: "approval", approval_id: "merge", approved: true })
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the saved tail stays visible during replay and is replaced once when ready", async () => {
  const { terminal, emit } = await renderApp(90, 24)
  try {
    act(() => emit({ type: "recent_messages", messages: [{ role: "assistant", text: "Last saved line" }] }))
    await terminal.waitForFrame(f => f.includes("Last saved line"))
    act(() => emit({ type: "message", role: "user", text: "Older line" }))
    await terminal.flush()
    expect(terminal.captureCharFrame()).not.toContain("Older line")
    act(() => {
      emit({ type: "message", role: "assistant", text: "Last saved line" })
      emit({ type: "status", phase: "idle" })
    })
    const frame = await terminal.waitForFrame(f => f.includes("Older line"))
    expect(frame.match(/Last saved line/g)).toHaveLength(1)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})
