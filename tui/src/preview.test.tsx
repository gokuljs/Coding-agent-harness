import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { Preview } from "./preview"

test("the offline preview keeps the sample review and diff separate from new chats", async () => {
  let exited = false
  const terminal = await testRender(<Preview onExit={() => { exited = true }} />,
    { width: 156, height: 46, exitOnCtrlC: false })
  const keys = terminal.mockInput
  try {
    const frame = await terminal.waitForFrame(f => f.includes("Allow project"))
    expect(frame).toContain("Offline preview")
    expect(frame).toContain("No uploads or model calls")
    expect(frame).toContain("Tab review")
    expect(frame).not.toContain("src/cart.ts")
    act(() => keys.pressKey("\x07"))
    await terminal.waitForFrame(f => f.includes("▸ changes") && f.includes("src/cart.ts"))

    act(() => keys.pressKey("\x0e")) // Ctrl+N
    const fresh = await terminal.waitForFrame(f => f.includes("Message Cipher") && !f.includes("Allow project"))
    expect(fresh).not.toContain("Allow project")
    expect(fresh).not.toContain("▸ changes")
    act(() => keys.pressKey("\x07"))
    await terminal.waitForFrame(f => f.includes("No local changes"))
    act(() => keys.pressKey("\x07"))
    await keys.typeText("Hello")
    act(() => keys.pressEnter())
    const running = await terminal.waitForFrame(f => f.includes("Model running"))
    expect(running).not.toContain("conversations")
    act(() => keys.pressKey("\x02"))
    const chats = await terminal.waitForFrame(f => f.includes("Running"))
    expect(chats).toMatch(/[▛▜▟▙▣] Hello/)
    await act(async () => { await Bun.sleep(1550) })
    const done = await terminal.waitForFrame(f => f.includes("No model was called."))
    expect(done).not.toContain("Running")
    act(() => keys.pressKey("\x02"))
    await keys.typeText("Check again")
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Model running"))
    await keys.typeText("/cancel")
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Preview cancelled."))

    act(() => terminal.resize(80, 24))
    act(() => keys.pressKey("\x02")) // Ctrl+B
    await terminal.waitForFrame(f => f.includes("▸ conversations"))
    act(() => keys.pressKey("END"))
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Allow project"))
    act(() => keys.pressKey("\x07")) // Ctrl+G
    const restored = await terminal.waitForFrame(f => f.includes("▸ changes") && f.includes("src/cart.ts"))
    expect(restored).toContain("Ctrl+G diff")
    expect(restored).toContain("Allow project")
    act(() => keys.pressCtrlC())
    expect(exited).toBe(true)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the offline preview lets you inspect the sample agents and see the decision take effect", async () => {
  const terminal = await testRender(<Preview onExit={() => {}} />, { width: 108, height: 24, exitOnCtrlC: false })
  const keys = terminal.mockInput
  try {
    const start = await terminal.waitForFrame(f => f.includes("Allow project"))
    expect(start).not.toContain("ACTIVITY")
    act(() => keys.pressKey("\x1bOQ"))
    const panel = await terminal.waitForFrame(f => f.includes("ACTIVITY"))
    expect(panel).toMatch(/Tester +waiting/)
    expect(panel).toMatch(/Editor +done/)
    expect(panel).toContain("RECENT TOOLS")
    expect(panel).toContain("Needs review")
    act(() => keys.pressTab())
    act(() => keys.pressTab())
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("tests/cart.test.ts"))
    act(() => keys.pressArrow("down"))
    await terminal.waitForFrame(f => f.includes("src/cart.ts"))
    act(() => keys.pressKey("\x1bOQ"))
    act(() => keys.pressTab())
    await terminal.waitForFrame(f => f.includes("▸ Deny"))
    act(() => keys.pressEnter())
    await terminal.waitForFrame(f => f.includes("Upload denied"))
    act(() => keys.pressKey("\x1bOQ"))
    const denied = await terminal.waitForFrame(f => f.includes("ACTIVITY"))
    expect(denied).toMatch(/Tester +cancelled/)
    expect(denied).not.toContain("Needs review")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

for (const allow of [false, true]) {
  test(`the preview simulates ${allow ? "allowing" : "denying"} an upload`, async () => {
    const terminal = await testRender(<Preview onExit={() => {}} />, { width: 80, height: 24 })
    const keys = terminal.mockInput
    try {
      const frame = await terminal.waitForFrame(f => f.includes("Tab review"))
      expect(frame).not.toContain("conversations")
      expect(frame).toMatch(/example.*demo/)
      expect(frame).toContain("run the tests?")
      expect(frame).toContain("Files already sent cannot be recalled.")
      act(() => keys.pressTab())
      await terminal.waitForFrame(f => f.includes("▸ Deny"))
      if (allow) act(() => keys.pressArrow("right"))
      act(() => keys.pressEnter())
      const result = await terminal.waitForFrame(f => f.includes("No files were sent."))
      expect(result).toContain(allow ? "Simulated approval" : "Upload denied")
      expect(result).not.toContain("Allow project")
    } finally {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    }
  })
}
