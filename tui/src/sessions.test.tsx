import { TextAttributes } from "@opentui/core"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act, useState } from "react"
import { SessionList, updateChat, type Chat, type SavedChat } from "./sessions"

const chat: Chat = {
  key: 1, id: "1".repeat(32), label: "Build TypeScript tools", project: "/work", folder: "/work",
  status: "idle", start() { throw new Error("No worker needed") },
}
const saved: SavedChat = {
  id: "2".repeat(32), workspace: "/saved", original_workspace: "/work", execution: "local",
  model: "sonnet", provider: "anthropic", updated_at: Date.now() / 1000 - 125,
}

async function render(width: number, height: number, focused: boolean, chats: Chat[], history: SavedChat[], disabled = false, active = chats[0]) {
  const opened: (Chat | SavedChat | undefined)[] = []
  const closed: Chat[] = []
  const pending = Promise.withResolvers<SavedChat[]>()
  const load = () => pending.promise
  function Sidebar() {
    const [cursor, setCursor] = useState(0)
    return <SessionList chats={chats} active={active} width={width} height={height}
      focused={focused} disabled={disabled} history={load} cursor={cursor} setCursor={setCursor}
      defaultModel="gpt-5" defaultProvider="openai" select={row => opened.push(row)} close={row => closed.push(row)} />
  }
  const terminal = await testRender(<Sidebar />, { width, height, useMouse: true })
  await act(async () => pending.resolve(history))
  return {
    terminal, opened, closed,
    async destroy() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

test("the flat sidebar shows a count, open conversations and dated history without duplicates", async () => {
  const ui = await render(32, 40, false, [chat], [saved, { ...saved, id: chat.id!, model: "gpt-5", provider: "openai" }])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("sonnet"))
    const rows = frame.split("\n")
    expect(rows[1]).toMatch(/^  ■ conversations +2  $/)
    expect(rows[3]).toStartWith("  + new conversation")
    expect(rows[4].trim()).toBe("")
    expect(rows[5]).toStartWith("  open now")
    expect(rows[6]).toStartWith("  ● " + chat.label)
    expect(rows[7]).toStartWith("    openai · gpt-5")
    expect(rows[8].trim()).toBe("")
    expect(rows[9]).toStartWith("  recent")
    expect(rows[10]).toMatch(/^    22222222 +2m/)
    expect(rows[11]).toStartWith("    anthropic · sonnet")
    expect(frame).not.toContain("11111111")
    expect(frame).not.toContain("Enter open")
    const lines = ui.terminal.captureSpans().lines
    expect(lines[0].spans[0].bg.toInts()).toEqual([8, 8, 8, 255])
    const span = (row: number, text: string) => lines[row].spans.find(s => s.text.includes(text))!
    expect(span(3, "new conversation").attributes & TextAttributes.BOLD).toBe(0)
    expect(span(6, chat.label).attributes & TextAttributes.BOLD).toBe(TextAttributes.BOLD)
    expect(span(7, "openai").attributes & TextAttributes.BOLD).toBe(0)
    act(() => ui.terminal.mockInput.pressEnter())
    expect(ui.opened).toHaveLength(0)
    await act(async () => ui.terminal.mockMouse.click(5, 6))
    await act(async () => ui.terminal.mockMouse.click(4, 3))
    expect(ui.opened).toEqual([chat, undefined])
  } finally { await ui.destroy() }
})

test("keyboard focus stays distinct from the active conversation without shifting titles", async () => {
  const pending = { ...chat, key: 2, id: "3".repeat(32), label: "Can you build a snake game", approval: "pending",
    model: "gpt-6-luna" }
  const ui = await render(32, 24, true, [chat, pending], [
    { ...saved, id: pending.id, model: pending.model, provider: "openai" },
  ])
  try {
    const before = await ui.terminal.waitForFrame(f => f.includes("openai · gpt-6-luna"))
    expect(before.split("\n")[8].trim()).toBe("")
    expect(before.split("\n")[9]).toStartWith("    " + pending.label)
    act(() => ui.terminal.mockInput.pressArrow("down"))
    act(() => ui.terminal.mockInput.pressArrow("down"))
    const frame = await ui.terminal.waitForFrame(f => f.includes("▸ " + pending.label))
    const rows = frame.split("\n")
    expect(rows[6]).toStartWith("  ● " + chat.label)
    expect(rows[9]).toStartWith("  ▸ " + pending.label)
    expect(rows[10]).toBe("    openai · gpt-6-luna Review  ")
    const lines = ui.terminal.captureSpans().lines
    expect(lines[6].spans.find(s => s.text.includes(chat.label))!.bg.toInts()).toEqual([20, 20, 20, 255])
    expect(lines[9].spans.find(s => s.text.includes(pending.label))!.bg.toInts()).toEqual([32, 32, 32, 255])
    await act(async () => ui.terminal.mockMouse.click(6, 10))
    expect(ui.opened).toEqual([pending])
  } finally { await ui.destroy() }
})

test("a timestamp moves beside the model before it clips a conversation title", async () => {
  const finished = { ...chat, label: "Can you build a snake game", updatedAt: Date.now() / 1000 - 125 }
  const ui = await render(32, 24, false, [finished], [])
  try {
    const frame = await ui.terminal.waitForFrame(f => f.includes("2m"))
    expect(frame).toContain("● " + finished.label)
    expect(frame).toMatch(/openai · gpt-5 +2m/)
  } finally { await ui.destroy() }
})

test("a narrow conversations list keeps review status and the selected row visible", async () => {
  const pending = { ...chat, key: 2, label: "Fix " + "長い".repeat(20), id: "3".repeat(32), approval: "pending" }
  const many = Array.from({ length: 30 }, (_, i) => ({ ...saved, id: String(i + 40000000).padEnd(32, "0") }))
  const ui = await render(24, 16, true, [chat, pending], many)
  const keys = ui.terminal.mockInput
  try {
    const focus = await ui.terminal.waitForFrame(f => f.includes("▸ conversations"))
    expect(focus).toContain("Review")
    expect(focus).toContain("Enter open")
    act(() => keys.pressEnter())
    act(() => keys.pressArrow("down"))
    act(() => keys.pressArrow("down"))
    const selected = await ui.terminal.waitForFrame(f => f.includes("▸ Fix"))
    expect(selected).toMatch(/▸ Fix 長い.*… +Review/)
    act(() => keys.pressKey("x"))
    expect(ui.closed).toEqual([pending])
    act(() => keys.pressKey("END"))
    const last = await ui.terminal.waitForFrame(f => f.includes("▸ 40000029"))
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
    const frame = await ui.terminal.waitForFrame(f => f.includes("● Task 19"))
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
    await act(async () => ui.terminal.mockMouse.click(4, 6))
    expect(ui.opened).toHaveLength(0)
  } finally { await ui.destroy() }
})

test("context changes update the model on the owning conversation", () => {
  const context = { type: "context", model: "private-model", capacity: null, input_limit: null,
    used: 0, reserved: 0, estimated: false, breakdown: {} } as const
  expect(updateChat(chat, context)?.model).toBe("private-model")
})
