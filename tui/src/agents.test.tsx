import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { AgentList, byPriority } from "./agents"
import type { Agent } from "./protocol"

function agent(role: string, status: Agent["status"], detail = ""): Agent {
  return {
    type: "agent", prompt_id: "prompt", id: role, parent_id: "", role, status, detail,
    assignment: "Review changes", files: [], checks: [], elapsed_ms: 0, tokens: 0, cost: null,
  }
}

async function rail(agents: Agent[], rows: number, index = -1) {
  const terminal = await testRender(
    <AgentList agents={byPriority(agents)} focused={index >= 0} index={index} capacity={Math.floor((rows - 1) / 2)} roomy />,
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
  const frame = await rail(agents, 8)
  expect(frame).toContain("AGENTS")
  expect(frame).toMatch(/× Tester +failed\s+.*Tests failed/)
  expect(frame).toMatch(/! Writer +blocked/)
  expect(frame).toMatch(/● Explorer +running\s+.*Reading tests/)
  expect(frame).toContain("+2 more")
  expect(frame).not.toContain("Planner")
  expect(agents[0]?.role).toBe("Planner")
})

test("long and multiline activity cannot displace the next role, status or fallback assignment", async () => {
  const frame = await rail([
    agent("Explorer\n" + "調査".repeat(30), "running", "Read\x1b\n" + "file ".repeat(30)),
    agent("Reviewer", "waiting"),
  ], 6)
  expect(frame).toMatch(/Explorer.* +running/)
  expect(frame).toContain("Read\\u001b")
  expect(frame).toMatch(/◌ Reviewer +waiting/)
  expect(frame).toContain("Review changes")
  expect(frame).not.toContain("more")
})

test("the selected agent stays visible when the list exceeds the pane", async () => {
  const agents = Array.from({ length: 6 }, (_, i) => agent("Worker " + i, "running"))
  const frame = await rail(agents, 6, 5)
  expect(frame).toContain("6/6")
  expect(frame).toContain("▸ Worker 5")
  expect(frame).not.toContain("Worker 0")
})
