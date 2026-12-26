import { expect, test } from "bun:test"
import { parseSubmission, parseWorkerEvent, type WorkerEvent } from "./protocol"
import { readWorkerEvents } from "./worker"

test("startup prompt replies need a valid request ID and rejection reason", () => {
  const request_id = "e7".repeat(16)
  for (const event of [
    { type: "prompt_accepted", request_id },
    { type: "prompt_rejected", request_id, message: "Workspace changed" },
  ] satisfies WorkerEvent[]) {
    expect(parseWorkerEvent(JSON.stringify({ ...event, extra: true }))).toEqual(event)
    expect(() => parseWorkerEvent(JSON.stringify({ ...event, request_id: "bad" }))).toThrow()
  }
  expect(() => parseWorkerEvent(JSON.stringify({ type: "prompt_rejected", request_id }))).toThrow()
})

test("the worker can allow a workspace change or explain why it must wait", () => {
  for (const event of [
    { type: "workspace_switch_ready" },
    { type: "workspace_switch_blocked", message: "Finish the current run." },
  ] satisfies WorkerEvent[]) {
    expect(parseWorkerEvent(JSON.stringify(event))).toEqual(event)
  }
  expect(() => parseWorkerEvent('{"type":"workspace_switch_blocked"}')).toThrow()
})

test("ordinary text stays a prompt and only /steer redirects a run", () => {
  expect(parseSubmission("Check /steer in the docs")).toEqual({
    type: "prompt", text: "Check /steer in the docs",
  })
  expect(parseSubmission("/steering status")).toEqual({ type: "prompt", text: "/steering status" })
  expect(parseSubmission("/steer Leave the file alone.\nExplain the bug.")).toEqual({
    type: "steer", text: "Leave the file alone.\nExplain the bug.",
  })
  expect(parseSubmission(" ")).toBeUndefined()
  expect(() => parseSubmission("/steer")).toThrow("Provide an instruction")
})

test("targeted steering and prompt cancellation keep their scope", () => {
  expect(parseSubmission("/steer @fix_1-a check\nfixtures")).toEqual({
    type: "steer", task_id: "fix_1-a", text: "check\nfixtures",
  })
  expect(parseSubmission("/steer discuss @fix_1-a")).toEqual({ type: "steer", text: "discuss @fix_1-a" })
  expect(parseSubmission("/cancel")).toEqual({ type: "cancel_prompt" })
  expect(parseSubmission("/verify cancel")).toEqual({ type: "cancel_verification" })
  for (const input of ["/cancel all", "/steer @unknown!", "/steer @task", "/steer @ try"]) {
    expect(() => parseSubmission(input)).toThrow("Use /")
  }
})

test("agent progress accepts known states and strips private fields", () => {
  const agent = {
    type: "agent", prompt_id: "p", id: "build", parent_id: "", role: "Implementer",
    assignment: "Fix the build", status: "running", detail: "Running tests", files: ["build.py"],
    checks: ["pytest passed"], elapsed_ms: 180, tokens: 120, cost: 0.0001,
  } satisfies WorkerEvent
  for (const status of ["queued", "running", "waiting", "completed", "failed", "blocked", "cancelled"] as const) {
    expect(parseWorkerEvent(JSON.stringify({ ...agent, status, stdout: "private" }))).toEqual({ ...agent, status })
  }
  const retried = { ...agent, retries: 1, repairs: 2 }
  expect(parseWorkerEvent(JSON.stringify(retried))).toEqual(retried)
  for (const invalid of [
    { status: "denied" }, { id: "" }, { parent_id: 3 }, { files: [null] }, { checks: {} },
    { elapsed_ms: -1 }, { tokens: 0.3 }, { cost: "0" }, { cost: -1 }, { retries: -1 }, { repairs: 0.5 },
  ]) {
    expect(() => parseWorkerEvent(JSON.stringify({ ...agent, ...invalid }))).toThrow()
  }
})

test("usage reports preserve unknown prices and independent totals", () => {
  const usage = {
    type: "usage", prompt_id: "p", tokens: 120, model_cost: null, infrastructure_cost: 0, elapsed_ms: 678,
  } satisfies WorkerEvent
  expect(parseWorkerEvent(JSON.stringify(usage))).toEqual(usage)
  for (const invalid of [{ tokens: -1 }, { elapsed_ms: 0.5 }, { model_cost: -1 }, { infrastructure_cost: "free" }]) {
    expect(() => parseWorkerEvent(JSON.stringify({ ...usage, ...invalid }))).toThrow()
  }
})

test("fresh workers can report zero or unknown token counts", () => {
  const usage = {
    type: "usage", prompt_id: "", tokens: 0, model_cost: null, infrastructure_cost: 0, elapsed_ms: 0,
    models: [], input_tokens: 0, output_tokens: 0, partial: false, completed_agents: 0,
  } satisfies WorkerEvent
  expect(parseWorkerEvent(JSON.stringify(usage))).toEqual(usage)
  for (const field of ["input_tokens", "output_tokens"]) {
    const unknown = { ...usage, [field]: null }
    expect(parseWorkerEvent(JSON.stringify(unknown))).toEqual(unknown)
    for (const value of [-1, 0.5, "0", undefined]) {
      expect(() => parseWorkerEvent(JSON.stringify({ ...usage, [field]: value }))).toThrow("Invalid usage breakdown")
    }
  }
})

test("worker events survive fragmented lines and UTF-8 across chunks", async () => {
  const events: WorkerEvent[] = []
  const bytes = new TextEncoder().encode(
    '{"type":"status","phase":"model"}\n{"type":"message","role":"assistant","text":"café"}\n',
  )
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte))
      controller.close()
    },
  })
  await readWorkerEvents(stream, (event) => events.push(event))
  expect(events).toEqual([
    { type: "status", phase: "model" },
    { type: "message", role: "assistant", text: "café" },
  ])
})

test("an incomplete approval event fails the transport", async () => {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('{"type":"approval_required","details":'))
      controller.close()
    },
  })
  await expect(readWorkerEvents(stream, () => {})).rejects.toThrow("ended during an event")
})

test("only a boolean from the worker can offer or activate task approval", () => {
  const request = { type: "approval_required", approval_id: "a", name: "edit", details: "diff" } satisfies WorkerEvent
  const events: WorkerEvent[] = [
    request, { ...request, allow_all: true }, { ...request, allow_all: false },
    { type: "approval_state", active: true }, { type: "approval_state", active: false },
  ]
  for (const event of events) {
    expect(parseWorkerEvent(JSON.stringify(event))).toEqual(event)
  }
  expect(() => parseWorkerEvent(JSON.stringify({ ...request, allow_all: "yes" }))).toThrow()
  expect(() => parseWorkerEvent('{"type":"approval_state","active":1}')).toThrow()
  expect(() => parseWorkerEvent('{"type":"approval_state"}')).toThrow()
})

test("task controls never turn into model prompts", () => {
  expect(parseSubmission(" /approvals off ")).toEqual({ type: "approvals_off" })
  expect(parseSubmission("/keep web-1")).toEqual({ type: "keep_service", name: "web-1" })
  for (const input of ["/approvals", "/approvals on", "/approvals off now", "/keep", "/keep a b", "/keep *"]) {
    expect(() => parseSubmission(input)).toThrow("Use /")
  }
})

test("the worker protocol accepts paired stage events and validates duration", () => {
  const start = { type: "stage_started", stage_id: "1", kind: "approval", name: "edit" } satisfies WorkerEvent
  const finish = { type: "stage_finished", stage_id: "1", duration_ms: 1234, outcome: "approved" } satisfies WorkerEvent
  expect(parseWorkerEvent(JSON.stringify(start))).toEqual(start)
  expect(parseWorkerEvent(JSON.stringify(finish))).toEqual(finish)
  expect(() => parseWorkerEvent(JSON.stringify({ ...finish, duration_ms: -1 }))).toThrow("invalid worker event")
})

test("the worker protocol reports only supported execution modes", () => {
  for (const mode of ["local", "microvm"] as const) {
    const event = { type: "execution_mode", mode } satisfies WorkerEvent
    expect(parseWorkerEvent(JSON.stringify(event))).toEqual(event)
  }
  expect(() => parseWorkerEvent('{"type":"execution_mode","mode":"invalid"}')).toThrow("invalid worker event")
})

test("context snapshots allow unknown limits and reject malformed usage", () => {
  const snapshot = {
    type: "context", model: "local", used: 7200, capacity: 16000, reserved: 4000, input_limit: 12000,
    estimated: false, breakdown: { instructions: 200, conversation: 7000 },
  } satisfies WorkerEvent
  const unknown = { ...snapshot, capacity: null, input_limit: null, estimated: true }
  expect(parseWorkerEvent(JSON.stringify(snapshot))).toEqual(snapshot)
  expect(parseWorkerEvent(JSON.stringify(unknown))).toEqual(unknown)
  for (const invalid of [
    { used: -1 }, { capacity: 0 }, { input_limit: 0 }, { reserved: 1.5 },
    { estimated: 1 }, { breakdown: [] }, { breakdown: { memory: -2 } },
  ]) {
    expect(() => parseWorkerEvent(JSON.stringify({ ...snapshot, ...invalid }))).toThrow()
  }
})

test("clearing history requires an explicit worker confirmation", () => {
  expect(parseWorkerEvent('{"type":"cleared"}')).toEqual({ type: "cleared" })
  expect(() => parseWorkerEvent('{"type":"clear"}')).toThrow()
})

test("the worker reports pending memory counts and completed exit reviews", () => {
  expect(parseWorkerEvent('{"type":"memory_pending","count":0}')).toEqual({ type: "memory_pending", count: 0 })
  expect(parseWorkerEvent('{"type":"exit_ready"}')).toEqual({ type: "exit_ready" })
  expect(() => parseWorkerEvent('{"type":"memory_pending","count":-1}')).toThrow()
})

test("command isolation is reported separately from execution mode and approvals", () => {
  for (const status of ["pending", "checking", "verified", "blocked"] as const) {
    const event = { type: "sandbox_status", status } satisfies WorkerEvent
    expect(parseWorkerEvent(JSON.stringify(event))).toEqual(event)
  }
  for (const status of ["local", "microvm", true, "approved", undefined]) {
    expect(() => parseWorkerEvent(JSON.stringify({ type: "sandbox_status", status }))).toThrow("invalid worker event")
  }
})

test("sandbox activity is parsed and bounded without discarding the event", () => {
  const event = { type: "sandbox_activity", label: "VM ready", text: "Workspace seeded" } satisfies WorkerEvent
  expect(parseWorkerEvent(JSON.stringify(event))).toEqual(event)

  const oversized = parseWorkerEvent(JSON.stringify({ ...event, label: "x".repeat(200), text: "x".repeat(20_000) }))
  if (oversized.type !== "sandbox_activity") throw new Error("Expected sandbox activity.")
  expect(oversized.label.length).toBeLessThan(200)
  expect(oversized.text.length).toBeLessThan(20_000)
  expect(oversized.text).toEndWith("(truncated)")
  expect(() => parseWorkerEvent(JSON.stringify({ ...event, text: 123 }))).toThrow("Invalid worker event field: text.")
})

test("/apply opens patch review without sending a model prompt", () => {
  expect(parseSubmission(" /apply ")).toEqual({ type: "apply_patch" })
  expect(parseSubmission("/apply extra")).toEqual({ type: "prompt", text: "/apply extra" })
})

test("context, memory, skills and compaction commands stay out of model prompts", () => {
  for (const name of ["context", "feedback", "checks", "diagnostics", "memory", "skills", "clear", "microcompact", "compact", "exit"] as const) {
    expect(parseSubmission(` /${name} `)).toEqual({ type: "command", name })
  }
  expect(parseSubmission("/memory review")).toEqual({ type: "command", name: "memory", argument: "review" })
  expect(parseSubmission("/skills code-review")).toEqual({ type: "command", name: "skills", argument: "code-review" })
  expect(parseSubmission("$code-review this patch")).toEqual({ type: "prompt", text: "$code-review this patch" })
  expect(parseSubmission("/skills.txt")).toEqual({ type: "prompt", text: "/skills.txt" })
  expect(() => parseSubmission("/skills one two")).toThrow("/skills")
  expect(() => parseSubmission("/clear\nplease wait")).toThrow("/clear")
  expect(() => parseSubmission("/memory delete")).toThrow("/memory")
})

test("trust controls stay local and reject ambiguous revocations", () => {
  expect(parseSubmission("/trust")).toEqual({ type: "command", name: "trust" })
  expect(parseSubmission("/trust revoke abcdef123456")).toEqual({
    type: "command", name: "trust", argument: "revoke abcdef123456",
  })
  expect(() => parseSubmission("/trust revoke all")).toThrow("Use /trust")
})

test("verification events carry bounded counts and no raw output", () => {
  const event: WorkerEvent = { type: "verification", name: "tests", status: "passed", duration_ms: 1, existing: 0, repairs: 0 }
  expect(parseWorkerEvent(JSON.stringify({ ...event, stdout: "private" }))).toEqual(event)
  expect(() => parseWorkerEvent(JSON.stringify({ ...event, existing: -1 }))).toThrow()
})

test("session identity precedes transcript replay and stays separate from chat text", () => {
  const event = { type: "session_opened", id: "a".repeat(32), workspace: "/tmp/repo", model: "example" } as const
  expect(parseWorkerEvent(JSON.stringify({ ...event, secret: "hidden" }))).toEqual(event)
  const titled = { ...event, title: "Fix the login page" }
  expect(parseWorkerEvent(JSON.stringify(titled))).toEqual(titled)
  expect(() => parseWorkerEvent(JSON.stringify({ ...event, title: 7 }))).toThrow()
  expect(() => parseWorkerEvent(JSON.stringify({ ...event, id: "../bad" }))).toThrow()
})

test("a resumed worktree keeps its original project for future siblings", () => {
  const opened = { type: "session_opened", id: "a".repeat(32), model: "example",
    workspace: "/tmp/child", original_workspace: "/tmp/project" } as const
  expect(parseWorkerEvent(JSON.stringify(opened))).toEqual(opened)
  expect(() => parseWorkerEvent(JSON.stringify({ ...opened, original_workspace: 4 }))).toThrow()
})

test("merge retries and worker status stay separate from chat", () => {
  expect(parseSubmission("/merge")).toEqual({ type: "merge" })
  expect(() => parseSubmission("/merge anything")).toThrow()
  const state = { type: "merge_state", state: "waiting", message: "Parent is busy." } as const
  expect(parseWorkerEvent(JSON.stringify(state))).toEqual(state)
  expect(() => parseWorkerEvent(JSON.stringify({ ...state, state: "unknown" }))).toThrow()
})
