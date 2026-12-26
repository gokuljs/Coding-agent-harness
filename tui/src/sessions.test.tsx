import { TextAttributes } from "@opentui/core"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act, useState } from "react"
import { HISTORY_PAGE, SessionList, updateChat, type Chat, type History, type SavedChat } from "./sessions"

const chat: Chat = {
  key: 1, id: "1".repeat(32), label: "Build TypeScript tools", project: "/work", folder: "/work",
  status: "idle", updatedAt: Date.now() / 1000, start() { throw new Error("No worker needed") },
}
const saved: SavedChat = {
  id: "2".repeat(32), workspace: "/saved", original_workspace: "/work", execution: "local",
  title: "Fix the login page", model: "sonnet", provider: "anthropic", updated_at: Date.now() / 1000 - 125,
}

async function render(width: number, height: number, focused: boolean, chats: Chat[], history?: SavedChat[] | History, disabled = false, active = chats[0]) {
  const opened: (Chat | SavedChat | undefined)[] = []
  const closed: Chat[] = []
  const pending = Promise.withResolvers<SavedChat[]>()
  const load = typeof history === "function" ? history : () => pending.promise
  let refresh: () => void
  function Sidebar() {
    const [cursor, setCursor] = useState<string>()
    const [version, setVersion] = useState(0)
    refresh = () => setVersion(v => v + 1)
    return <SessionList chats={chats} active={active} width={width} height={height}
      focused={focused} disabled={disabled} history={load} historyVersion={version} cursor={cursor} setCursor={setCursor}
      select={row => opened.push(row)} close={row => closed.push(row)} />
  }
  const terminal = await act(async () => testRender(<Sidebar />, { width, height, useMouse: true }))
  if (Array.isArray(history)) await act(async () => pending.resolve(history))
  return {
    terminal, opened, closed, resolveHistory: pending.resolve, refresh: () => act(async () => refresh()),
    async destroy() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

test("the sidebar uses consecutive rows with subtle shading without duplicate history, model labels or ages", async () => {
  const active = { ...chat, model: "gpt-5" }
  const ui = await render(32, 40, false, [active], [saved, { ...saved, id: chat.id!, model: "gpt-5", provider: "openai" }])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("Fix the login page"))
    const rows = frame.split("\n")
    expect(rows[1]).toMatch(/^  ■ conversations +2  $/)
    expect(rows[3]).toStartWith("  + new conversation")
    expect(rows[4].trim()).toBe("")
    expect(rows[5].trimEnd()).toBe("  ▏ " + chat.label)
    expect(rows[6].trimEnd()).toBe("    Fix the login page")
    expect(frame).not.toMatch(/gpt-5|openai|anthropic|sonnet|now|2m|11111111|22222222/)
    expect(frame).not.toContain("Enter open")
    const lines = ui.terminal.captureSpans().lines
    expect(lines[0].spans[0].bg.toInts()).toEqual([8, 8, 8, 255])
    const span = (row: number, text: string) => lines[row].spans.find(s => s.text.includes(text))!
    expect(span(3, "new conversation").attributes & TextAttributes.BOLD).toBe(0)
    expect(span(5, chat.label).attributes & TextAttributes.BOLD).toBe(TextAttributes.BOLD)
    expect(span(6, "Fix the login page").attributes & TextAttributes.BOLD).toBe(TextAttributes.BOLD)
    expect(span(6, "Fix the login page").fg.toInts()).toEqual([245, 240, 235, 255])
    expect(span(6, "Fix the login page").bg.toInts()).toEqual([15, 15, 15, 255])
    act(() => ui.terminal.mockInput.pressEnter())
    expect(ui.opened).toHaveLength(0)
    await act(async () => ui.terminal.mockMouse.click(5, 5))
    await act(async () => ui.terminal.mockMouse.click(5, 4))
    await act(async () => ui.terminal.mockMouse.click(4, 3))
    expect(ui.opened).toEqual([active, undefined])
  } finally { await ui.destroy() }
})

test("open and saved conversations share one newest-first order", async () => {
  const older = { ...chat, updatedAt: saved.updated_at - 90 }
  const fresh = { ...chat, key: 2, id: undefined, label: "" }
  const last = { ...saved, title: "Review tests", id: "3".repeat(32), updated_at: saved.updated_at - 180 }
  const ui = await render(32, 24, true, [older, fresh], [last, saved, { ...saved, updated_at: 1 }])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("Review tests"))
    expect(frame).toMatch(/conversations +4/)
    expect(frame).toMatch(/new conversation.*New chat.*Fix the login page.*Build TypeScript tools.*Review tests/s)
    await act(async () => ui.terminal.mockMouse.click(6, 6))
    expect(ui.opened).toEqual([saved])
  } finally { await ui.destroy() }
})

test("hidden history loads without sorting the conversation list", async () => {
  let reads = 0
  const active = { ...chat, get updatedAt() { reads++; return chat.updatedAt } }
  const ui = await render(0, 24, false, [active], [saved])
  try {
    await ui.terminal.flush()
    expect(reads).toBe(0)
  } finally { await ui.destroy() }
})

test("a saved title stays in place through replay and clears with the conversation", () => {
  const starting: Chat = { ...chat, label: "", status: "starting" }
  const opened = updateChat(starting, { type: "session_opened", workspace: "/work", id: saved.id,
    model: saved.model, title: "Fix the login page" })
  const restored = { ...starting, ...opened }
  expect(restored.label).toBe("Fix the login page")
  expect(updateChat(restored, { type: "message", role: "user", text: "Compacted summary" })?.label)
    .toBe("Fix the login page")
  const cleared = { ...restored, ...updateChat(restored, { type: "cleared" }) }
  expect(cleared.label).toBe("")
  expect(updateChat(cleared, { type: "message", role: "user", text: "Add tests" })?.label).toBe("Add tests")
})

test("empty conversations have a readable fallback without exposing an ID", async () => {
  const ui = await render(24, 16, false, [{ ...chat, label: "" }], [{ ...saved, title: "" }])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("New chat") && !f.includes("Loading history"))
    expect(frame.match(/New chat/g)).toHaveLength(2)
    expect(frame).not.toMatch(/11111111|22222222/)
  } finally { await ui.destroy() }
})

test("restoring a transcript keeps its old position until a live message arrives", () => {
  const restored = { ...chat, status: "starting" as const, updatedAt: saved.updated_at }
  const message = { type: "message", role: "user", text: "Original request" } as const
  expect(updateChat(restored, message)?.updatedAt).toBe(saved.updated_at)
  expect(updateChat({ ...restored, status: "idle" }, message)?.updatedAt).toBeGreaterThan(saved.updated_at)
})

test("late history keeps keyboard focus on the same chat and cannot redirect a click", async () => {
  const older = { ...chat, updatedAt: saved.updated_at - 90 }
  const ui = await render(32, 24, true, [older])
  const { mockMouse, mockInput } = ui.terminal
  try {
    await ui.terminal.waitForFrame(f => f.includes("Loading history"))
    act(() => mockInput.pressArrow("down"))
    await ui.terminal.waitForFrame(f => f.includes("▸ " + older.label))
    await act(async () => mockMouse.pressDown(5, 5))
    await act(async () => ui.resolveHistory([saved]))
    const frame = await ui.terminal.waitForFrame(f => f.includes("Fix the login page"))
    expect(frame).toMatch(/Fix the login page.*▸ Build TypeScript tools/s)
    await act(async () => mockMouse.release(5, 5))
    expect(ui.opened).toEqual([])
    act(() => mockInput.pressEnter())
    expect(ui.opened).toEqual([older])
  } finally { await ui.destroy() }
})

test("a disconnected chat reopens from its single saved row", async () => {
  const offline: Chat = { ...chat, id: saved.id, status: "disconnected" }
  const ui = await render(32, 24, true, [offline], [saved])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("Offline"))
    expect(frame).toMatch(/conversations +1/)
    expect(frame).not.toContain("22222222")
    act(() => ui.terminal.mockInput.pressArrow("down"))
    act(() => ui.terminal.mockInput.pressEnter())
    expect(ui.opened).toEqual([saved])
  } finally { await ui.destroy() }
})

test("running chats use a box until the agent needs a decision", async () => {
  const working: Chat = { ...chat, status: "tool", label: "Run tests" }
  const review = { ...working, key: 2, id: "4".repeat(32), label: "Check access", approval: "a" }
  const ui = await render(28, 24, true, [working, review], [])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("Running"))
    expect(frame).toMatch(/[▛▜▟▙▣] Run tests +Running/)
    expect(frame).toMatch(/Check access +Review/)
    expect(frame).not.toMatch(/[▛▜▟▙▣] Check access/)
    act(() => ui.terminal.mockInput.pressArrow("down"))
    const selected = await ui.terminal.waitForFrame(f => f.includes("▸ Run tests"))
    expect(selected).toContain("Running")
  } finally { await ui.destroy() }
})

test("keyboard focus stays distinct from the active conversation without shifting titles", async () => {
  const pending = { ...chat, key: 2, id: "3".repeat(32), label: "Can you build a snake game", approval: "pending",
    model: "gpt-6-luna" }
  const ui = await render(32, 24, true, [chat, pending], [
    { ...saved, id: pending.id, model: pending.model, provider: "openai" },
  ])
  try {
    const before = await ui.terminal.waitForFrame(f => f.includes("Review"))
    expect(before).not.toContain("gpt-6-luna")
    expect(before.split("\n")[6]).toMatch(/^    Can you build a sn… +Review  $/)
    act(() => ui.terminal.mockInput.pressArrow("down"))
    act(() => ui.terminal.mockInput.pressArrow("down"))
    const frame = await ui.terminal.waitForFrame(f => f.includes("▸ Can you build"))
    const rows = frame.split("\n")
    expect(rows[5]).toStartWith("  ▏ " + chat.label)
    expect(rows[6]).toBe(before.split("\n")[6].replace(/^    /, "  ▸ "))
    const lines = ui.terminal.captureSpans().lines
    expect(lines[5].spans.find(s => s.text.includes(chat.label))!.bg.toInts()).toEqual([20, 20, 20, 255])
    expect(lines[6].spans.find(s => s.text.includes("Can you build"))!.bg.toInts()).toEqual([32, 32, 32, 255])
    await act(async () => ui.terminal.mockMouse.click(26, 6))
    expect(ui.opened).toEqual([pending])
  } finally { await ui.destroy() }
})

test("an idle title can use every available column", async () => {
  const finished = { ...chat, label: "Can you build a snake game", updatedAt: Date.now() / 1000 - 125 }
  const ui = await render(30, 24, false, [finished], [])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes(finished.label))
    expect(frame).toContain("▏ " + finished.label)
    expect(frame).not.toContain("2m")
  } finally { await ui.destroy() }
})

test("the spinner alone marks startup when the badge would clip a restored title", async () => {
  const restoring: Chat = { ...chat, status: "starting", label: "Fix the login page" }
  const ui = await render(28, 24, false, [restoring], [])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes(restoring.label))
    expect(frame).toMatch(/[▛▜▟▙▣] Fix the login page/)
    expect(frame).not.toContain("Starting")
  } finally { await ui.destroy() }
})

test("page down moves one full page of titles without covering the shortcuts", async () => {
  const many = Array.from({ length: 24 }, (_, i) => ({ ...chat, key: i + 1, label: "Task " + (i + 1) }))
  const ui = await render(25, 24, true, many, [])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("Task 17"))
    expect(frame.split("\n")[21]).toContain("Task 17")
    expect(frame.split("\n")[22]).toContain("Enter open")
    act(() => ui.terminal.mockInput.pressKey("\x1b[6~"))
    await ui.terminal.waitForFrame(f => f.includes("▸ Task 17"))
    act(() => ui.terminal.mockInput.pressEnter())
    expect(ui.opened).toEqual([many[16]])
  } finally { await ui.destroy() }
})

function page(start: number, count = HISTORY_PAGE) {
  return Array.from({ length: count }, (_, i) => ({
    ...saved, id: String(start + i), title: "Task " + (start + i), updated_at: saved.updated_at - start - i,
  }))
}

test("scrolling loads one page at a time and keeps the selection when rows overlap", async () => {
  const offsets: (number | undefined)[] = []
  const pending = Promise.withResolvers<SavedChat[]>()
  const ui = await render(32, 24, true, [chat], async (_, offset) => {
    offsets.push(offset)
    return offset ? pending.promise : page(0)
  })
  const { mockInput, mockMouse, waitForFrame } = ui.terminal
  try {
    await waitForFrame(f => f.includes("65+"))
    expect(offsets).toEqual([undefined])
    for (let i = 0; i < 4; i++) act(() => mockInput.pressKey("\x1b[6~"))
    await waitForFrame(f => f.includes("▸ Task 63"))
    await act(async () => mockMouse.scroll(6, 15, "up"))
    await waitForFrame(f => f.includes("▸ Task 60"))
    await act(async () => pending.resolve(page(63, 4)))
    const frame = await waitForFrame(f => /conversations +68 /.test(f))
    expect(frame).toContain("▸ Task 60")
    expect(frame.match(/Task 63/g)).toHaveLength(1)
    expect(offsets).toEqual([undefined, HISTORY_PAGE])
    act(() => mockInput.pressEnter())
    expect(ui.opened[0]?.id).toBe("60")
  } finally { await ui.destroy() }
})

test("End reaches the last conversation across pages on a narrow screen", async () => {
  const offsets: number[] = []
  const ui = await render(24, 8, true, [chat], async (_, offset = 0, toEnd) => {
    offsets.push(offset)
    return page(offset, toEnd ? 130 - offset : HISTORY_PAGE)
  })
  try {
    await ui.terminal.waitForFrame(f => f.includes("65+"))
    await act(async () => ui.terminal.mockInput.pressKey("END"))
    await ui.terminal.waitForFrame(f => f.includes("▸ Task 129"))
    expect(offsets).toEqual([0, 64])
    act(() => ui.terminal.mockInput.pressEnter())
    expect(ui.opened[0]?.id).toBe("129")
  } finally { await ui.destroy() }
})

test("refresh discards a late page and resets the history offset", async () => {
  const pending = Promise.withResolvers<SavedChat[]>()
  const offsets: number[] = []
  const ui = await render(28, 16, true, [chat], async (_, offset = 0) => {
    offsets.push(offset)
    return offset ? pending.promise : offsets.length === 1 ? page(0) : [saved]
  })
  try {
    await ui.terminal.waitForFrame(f => f.includes("65+"))
    act(() => ui.terminal.mockInput.pressKey("END"))
    await ui.terminal.waitForFrame(f => f.includes("▸ Task 63"))
    await ui.refresh()
    await ui.terminal.waitForFrame(f => f.includes(saved.title!))
    await act(async () => pending.resolve(page(64, 2)))
    await ui.terminal.flush()
    expect(ui.terminal.captureCharFrame()).not.toContain("Task 64")
    expect(offsets).toEqual([0, 64, 0])
  } finally { await ui.destroy() }
})

test.each([8, 16])("a narrow list keeps review status and the selected row visible at %i rows", async (height) => {
  const pending = { ...chat, key: 2, label: "Fix " + "長い".repeat(20), id: "3".repeat(32), approval: "pending" }
  const many = Array.from({ length: 30 }, (_, i) => ({ ...saved, title: "Task " + i, id: String(i + 40000000).padEnd(32, "0") }))
  const ui = await render(24, height, true, [chat, pending], many)
  const keys = ui.terminal.mockInput
  try {
    const focus = await ui.terminal.waitForFrame(f => f.includes("▸ conversations"))
    expect(focus).toContain("Review")
    expect(focus).toContain("Enter open")
    expect(focus).not.toMatch(/gpt-5|sonnet|now|2m/)
    act(() => keys.pressEnter())
    act(() => keys.pressArrow("down"))
    act(() => keys.pressArrow("down"))
    const selected = await ui.terminal.waitForFrame(f => f.includes("▸ Fix"))
    expect(selected).toMatch(/▸ Fix 長い.*… +Review/)
    act(() => keys.pressKey("x"))
    expect(ui.closed).toEqual([pending])
    act(() => keys.pressKey("END"))
    const last = await ui.terminal.waitForFrame(f => f.includes("▸ Task 29"))
    expect(last).toContain("Esc chat")
    act(() => keys.pressKey("x"))
    act(() => keys.pressEnter())
    expect(ui.closed).toEqual([pending])
    expect(ui.opened).toEqual([undefined, many.at(-1)])
  } finally { await ui.destroy() }
})

test.each([16, 24])("a new chat stays visible in a long list at %i rows", async (height) => {
  const many = Array.from({ length: 20 }, (_, key) => ({ ...chat, key, label: "Task " + key }))
  const ui = await render(26, height, false, many, [], false, many[19])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("▏ Task 19"))
    expect(frame).toContain("+ new conversation")
    expect(frame).not.toContain("Task 0")
  } finally { await ui.destroy() }
})

test("a modal keeps sidebar keyboard and mouse input out of the live chat", async () => {
  const ui = await render(30, 22, false, [chat], [], true)
  try {
    await ui.terminal.waitForFrame(f => f.includes(chat.label))
    act(() => ui.terminal.mockInput.pressEnter())
    await act(async () => ui.terminal.mockMouse.click(4, 3))
    await act(async () => ui.terminal.mockMouse.click(4, 5))
    expect(ui.opened).toHaveLength(0)
  } finally { await ui.destroy() }
})

test("context changes update the model on the owning conversation", () => {
  const context = { type: "context", model: "private-model", capacity: null, input_limit: null,
    used: 0, reserved: 0, estimated: false, breakdown: {} } as const
  expect(updateChat(chat, context)?.model).toBe("private-model")
})
