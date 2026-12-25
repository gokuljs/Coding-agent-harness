import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { ActivityLine, transcriptRows } from "./transcript"

const message = (label: string, text: string) => ({ type: "message" as const, label, text })
const vm = "microvm-00000000-1234-5678-90ab-1234567890ab"
const reason = "Command isolation is unavailable."
const disabled = message("Guest commands disabled", reason)
const failure = message("Error", "Tool error: " + reason)
const command = message("Tool requested", "Turn 1 · bash · call_11\npwd && ls\nls -la")

test("compact activity folds only the repeated isolation error from the same turn", () => {
  const stage = { type: "stage" as const, id: "think" }
  const other = message("Error", "Tool error: No such file")
  const next = message("Tool requested", "Turn 2 · glob · call_22")
  const entries = [command, disabled, failure, stage, command, other, failure, next, failure]
  const rows = transcriptRows(entries)
  expect(rows).toMatchObject([
    { label: "bash" }, { label: disabled.label, text: reason, reports: 3 },
    stage, { label: "bash" }, other, { label: "glob" }, failure,
  ])
  expect(transcriptRows([disabled, disabled, command, failure])).toMatchObject([
    { label: disabled.label, reports: 3 }, { label: "bash" },
  ])
  expect(transcriptRows([disabled, message("You", "Try again"), failure]).at(-1)).toBe(failure)
  expect(transcriptRows([disabled, message("Sandbox launched", vm + " · image 2"), failure]).at(-1)).toBe(failure)
})

test("approval outcomes and sandbox shutdown stay visible without the transport IDs", () => {
  const entries = [message("Approval denied", "Turn 1 · write · call_123"),
    message("Sandbox termination requested", vm), message("Sandbox terminated", vm)]
  expect(transcriptRows(entries)).toMatchObject([
    { label: "write", note: "Approval denied" },
    { label: "Sandbox termination requested" }, { label: "Sandbox terminated" },
  ])
})

test("unrecognized headers and user messages remain unchanged", () => {
  const unknown = [message("Tool requested", "Read this first"), message("You", command.text),
    message("Workspace ready", "Other workspace"), message("Runner failed", "Missing command")]
  expect(transcriptRows(unknown)).toEqual(unknown)
})

test.each([68, 34])("activity at %i columns keeps commands, output and failures readable", async width => {
  const rows = transcriptRows([
    command, message("Sandbox launched", vm + " · image 1.0"), disabled,
    message("Workspace ready", vm + " · 526 files"), failure,
    message("Runner failed", "bash · call_11 · " + vm + "\nExit code 1\nstderr\ncall_11 failed\u001b"),
  ])
  const ui = await testRender(<box>{rows.map((entry, index) =>
    entry.type === "activity" && <ActivityLine key={index} entry={entry} />)}</box>, { width, height: 18 })
  try {
    await ui.renderOnce()
    const frame = ui.captureCharFrame()
    expect(frame).toContain("bash  requested")
    expect(frame).toMatch(/pwd && ls\s+ls -la/)
    expect(frame).toContain("Sandbox launched  image 1.0")
    expect(frame).toContain("Workspace ready  526 files")
    expect(frame).toContain("Guest commands disabled  ×2")
    expect(frame.replace(/\s+/g, " ")).toContain(reason)
    expect(frame).toContain("Exit code 1")
    expect(frame).toContain("call_11 failed\\u001b")
    expect(frame.match(/call_11/g)).toHaveLength(1)
    expect(frame).not.toContain("microvm-")
  } finally {
    act(() => ui.renderer.destroy())
    await ui.renderer.closed
  }
})
