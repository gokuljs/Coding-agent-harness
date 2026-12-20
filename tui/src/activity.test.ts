import { expect, test } from "bun:test"
import { ActivityHistory } from "./activity"
import type { Agent, ContextUsage, StageStarted } from "./protocol"

function context(used: number, input_limit: number | null = 100): ContextUsage {
  return {
    type: "context", model: "model", used, capacity: 200, reserved: 100, input_limit,
    estimated: true, breakdown: {},
  }
}

test("context tracks input budget readings, including unknown limits and overflows", () => {
  const history = new ActivityHistory(0)
  history.observe(context(1, 3), 1)
  history.observe(context(7, null), 2)
  history.observe(context(135), 3)
  history.observe(context(0), 4)
  expect(history.snapshot(100_000).context).toEqual([
    { used: 1, input_limit: 3, estimated: true },
    { used: 7, input_limit: null, estimated: true },
    { used: 135, input_limit: 100, estimated: true },
    { used: 0, input_limit: 100, estimated: true },
  ])
})

test("context keeps the last 28 readings across prompts and clears", () => {
  const history = new ActivityHistory(0)
  for (let i = 1; i <= 30; i++) history.observe(context(i), i)
  history.observe({ type: "message", role: "user", text: "next" }, 31)
  history.observe({ type: "cleared" }, 32)
  const readings = history.snapshot(33).context
  expect(readings).toHaveLength(28)
  expect(readings[0].used).toBe(3)
  expect(readings.at(-1)?.used).toBe(30)
})

function agent(id: string, status: Agent["status"], prompt_id = "first"): Agent {
  return {
    type: "agent", id, status, prompt_id, parent_id: "", role: "reviewer", assignment: "Review changes",
    detail: "", files: [], checks: [], elapsed_ms: 0, tokens: 0, cost: null,
  }
}

test("agent peaks include short overlaps and ignore repeat updates and nonrunning agents", () => {
  const history = new ActivityHistory(500)
  history.observe(agent("a", "running"), 600)
  history.observe(agent("a", "running"), 700)
  history.observe(agent("b", "queued"), 800)
  history.observe(agent("b", "running"), 900)
  history.observe(agent("b", "waiting"), 950)
  history.observe(agent("c", "running"), 960)
  history.observe(agent("c", "completed"), 990)
  expect(history.snapshot(2499).agents).toEqual([2])
  expect(history.snapshot(2500).agents).toEqual([2, 1])
  history.observe(agent("a", "failed"), 4600)
  expect(history.snapshot(6500).agents).toEqual([2, 1, 1, 0])
})

test("agent peaks stay within the scheduler's eight slots", () => {
  const history = new ActivityHistory(0)
  for (let i = 0; i < 9; i++) history.observe(agent(String(i), "running"), i)
  expect(history.snapshot(100).agents).toEqual([8])
})

test("new prompts and clear reset live agents without erasing prior peaks", () => {
  const history = new ActivityHistory(0)
  history.observe(agent("a", "running"), 100)
  history.observe({ type: "queued", kind: "prompt", count: 1, text: "next" }, 200)
  history.observe({ type: "message", role: "user", text: "next" }, 2300)
  history.observe(agent("b", "running", "second"), 6100)
  history.observe(agent("c", "running", "third"), 6200)
  history.observe({ type: "cleared" }, 6300)
  expect(history.snapshot(8000).agents).toEqual([1, 1, 0, 1, 0])
})

function tool(stage_id: string): StageStarted {
  return { type: "stage_started", kind: "tool", stage_id, name: "read" }
}

test("tool counts use distinct stage starts even when events repeat across buckets", () => {
  const history = new ActivityHistory(0)
  history.observe({ type: "stage_started", kind: "model", stage_id: "m" }, 10)
  history.observe({ type: "stage_started", kind: "approval", stage_id: "p", name: "read" }, 20)
  history.observe({ type: "tool", name: "read", phase: "started", text: "" }, 30)
  history.observe(tool("a"), 100)
  history.observe(tool("a"), 110)
  history.observe({ type: "stage_finished", stage_id: "a", duration_ms: 40, outcome: "completed" }, 140)
  history.observe(tool("b"), 1999)
  history.observe(tool("c"), 2000)
  history.observe(tool("a"), 2200)
  expect(history.snapshot(4000).tools).toEqual([2, 1, 0])
})

test("the minute window rolls off old peaks and carries live agents across a long gap", () => {
  const history = new ActivityHistory(0)
  history.observe(agent("a", "running"), 10)
  history.observe(agent("b", "running"), 20)
  history.observe(agent("b", "cancelled"), 30)
  history.observe(tool("a"), 50)
  expect(history.snapshot(59_999).tools[0]).toBe(1)
  expect(history.snapshot(60_000).tools).toEqual(Array(30).fill(0))
  history.observe(tool("b"), 86_400_000)
  const snapshot = history.snapshot(86_400_000)
  expect(snapshot.agents).toEqual(Array(30).fill(1))
  expect(snapshot.tools).toEqual([...Array(29).fill(0), 1])
})
