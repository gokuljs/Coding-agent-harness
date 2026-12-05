import { KeyCodes } from "@opentui/core/testing"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { App } from "./app"
import { type WorkerEvent, type WorkerRequest } from "./protocol"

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

test("backend logs start visible, follow live output, and toggle without losing the draft", async () => {
  const { terminal, emit, emitLog, sent } = await renderApp()
  try {
    act(() => emit({ type: "status", phase: "idle" }))
    await terminal.waitForFrame((frame) => frame.includes("Backend logs"))
    act(() => emitLog("Backend is running"))
    await terminal.waitForFrame((frame) => frame.includes("Backend is running"))
    await terminal.mockInput.typeText("composer draft")

    act(() => terminal.mockInput.pressTab({ shift: true }))
    await terminal.waitForFrame((frame) => frame.includes("▸ Backend logs"))
    act(() => terminal.mockInput.pressKey("l", { ctrl: true }))
    const hidden = await terminal.waitForFrame((frame) => !frame.includes("Backend logs"))
    expect(hidden).toContain("composer draft")
    expect(hidden).toContain("Ctrl+L logs")

    act(() => emitLog("Received while hidden"))
    act(() => terminal.mockInput.pressKey("l", { ctrl: true }))
    await terminal.waitForFrame((frame) => frame.includes("Received while hidden"))
    await terminal.mockInput.typeText(" preserved")
    act(() => terminal.mockInput.pressEnter())
    expect(sent).toEqual([{ type: "prompt", text: "composer draft preserved" }])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

async function renderApp(width = 88, height = 24, useMouse = false) {
  const sent: WorkerRequest[] = []
  let receive: ((event: WorkerEvent) => void) | undefined
  let receiveLog: ((line: string) => void) | undefined
  const terminal = await testRender(
    <App
      workspace="/test/workspace"
      startWorker={(handle, _disconnected, handleLog) => {
        receive = handle
        receiveLog = handleLog
        return {
          async send(request) {
            sent.push(request)
          },
          async close() {},
        }
      }}
      onExit={() => {}}
    />,
    { width, height, useMouse },
  )
  await terminal.waitForFrame((frame) => frame.includes("Starting worker"))
  return {
    terminal,
    sent,
    emitLog(line: string) {
      if (!receiveLog) throw new Error("Worker log handler is missing.")
      receiveLog(line)
    },
    emit(event: WorkerEvent) {
      if (!receive) throw new Error("Worker event handler is missing.")
      receive(event)
    },
  }
}
