import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { AgentRail } from "./agents"
import type { Agent } from "./protocol"

function agent(role: string, status: Agent["status"], detail = ""): Agent {
  return {
    type: "agent", prompt_id: "prompt", id: role, parent_id: "", role, status, detail,
    assignment: "Review changes", files: [], checks: [], elapsed_ms: 0, tokens: 0, cost: null,
  }
}

async function rail(agents: Agent[], rows: number, focused = false) {
  const terminal = await testRender(
    <AgentRail agents={agents} focused={focused} rows={rows} />,
    { width: 36, height: rows },
  )
  try {
    await terminal.renderOnce()
    return terminal.captureCharFrame()
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
}

test("the rail keeps problems and active work visible before completed tasks when space runs out", async () => {
  const agents = [
    agent("Planner", "completed"), agent("Reviewer", "queued"), agent("Explorer", "running", "Reading tests"),
    agent("Writer", "blocked"), agent("Tester", "failed", "Tests failed"),
  ]
  const frame = await rail(agents, 8, true)
  expect(frame).toContain("▸ Subagents")
  expect(frame).toContain("/agents")
  expect(frame).toMatch(/×  Tester +failed\s+.*Tests failed/)
  expect(frame).toMatch(/!  Writer +blocked/)
  expect(frame).toMatch(/[▛▜▟▙▣]  Explorer +working\s+.*Reading tests/)
  expect(frame).toContain("+2 more")
  expect(frame).not.toContain("Planner")
  expect(agents[0]?.role).toBe("Planner")
})

test("long and multiline activity cannot displace the next role, status or fallback assignment", async () => {
  const frame = await rail([
    agent("Explorer\n" + "調査".repeat(30), "running", "Read\x1b\n" + "file ".repeat(30)),
    agent("Reviewer", "waiting"),
  ], 6)
  expect(frame).toMatch(/Explorer.* +working/)
  expect(frame).toContain("Read\\u001b")
  expect(frame).toMatch(/◌  Reviewer +waiting/)
  expect(frame).toContain("Review changes")
  expect(frame).not.toContain("more")
})

test("the empty rail describes the current prompt without a focus marker", async () => {
  const frame = await rail([], 10)
  expect(frame).toContain("No agents for this prompt.")
  expect(frame).not.toContain("▸")
})
