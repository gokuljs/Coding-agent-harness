export const commands = ["context", "feedback", "verify", "checks", "diagnostics", "trust", "memory", "skills", "microcompact", "compact", "clear", "exit"] as const

export type WorkerRequest =
  | { type: "command"; name: typeof commands[number]; argument?: string }
  | { type: "prompt" | "steer"; text: string }
  | { type: "approval"; approval_id: string; approved: boolean; all?: true; trust?: true; cancelled?: boolean }
  | { type: "approvals_off" }
  | { type: "keep_service"; name: string }
  | { type: "apply_patch" }
  | { type: "cancel_verification" }

export type ExecutionMode = "local" | "microvm"

export type Phase = "idle" | "model" | "tool" | "approval"

export type StageStarted = {
  type: "stage_started"
  stage_id: string
  kind: "model" | "tool" | "approval"
  name?: string
}

export type StageFinished = {
  type: "stage_finished"
  stage_id: string
  duration_ms: number
  outcome: "completed" | "failed" | "approved" | "denied" | "interrupted"
}

export type Approval = {
  type: "approval_required"
  approval_id: string
  name: string
  details: string
  allow_all?: boolean
}

export type ContextUsage = {
  type: "context"
  model: string
  used: number
  capacity: number | null
  reserved: number
  input_limit: number | null
  estimated: boolean
  breakdown: Record<string, number>
}

export type Verification = {
  type: "verification"
  name: string
  status: string
  duration_ms: number
  existing: number
  repairs: number
}

export type WorkerEvent =
  | Verification
  | ContextUsage
  | { type: "cleared" }
  | { type: "memory_pending"; count: number }
  | { type: "exit_ready" }
  | { type: "message"; role: "user" | "assistant"; text: string }
  | { type: "status"; phase: Phase }
  | { type: "execution_mode"; mode: ExecutionMode }
  | StageStarted
  | StageFinished
  | { type: "queued"; kind: "prompt" | "steer"; count: number; text: string }
  | { type: "steering_applied"; text: string }
  | { type: "tool"; name: string; phase: "started" | "finished"; text: string }
  | Approval
  | { type: "approval_state"; active: boolean }
  | { type: "approval_resolved"; approval_id: string }
  | { type: "sandbox_activity"; label: string; text: string }
  | { type: "error" | "warning"; message: string }

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

function limit(value: unknown): value is number | null {
  return value === null || (count(value) && value > 0)
}

function tokenBreakdown(value: unknown): value is Record<string, number> {
  return value !== null && typeof value === "object" && !Array.isArray(value) && Object.values(value).every(count)
}

export function parseWorkerEvent(line: string): WorkerEvent {
  const value: unknown = JSON.parse(line)
  if (!value || typeof value !== "object") {
    throw new Error("Expected a worker event object.")
  }
  const data = value as Record<string, unknown>
  const string = (key: string): string => {
    const field = data[key]
    if (typeof field !== "string") throw new Error(`Invalid worker event field: ${key}.`)
    return field
  }
  switch (data.type) {
    case "verification":
      if (count(data.duration_ms) && count(data.existing) && count(data.repairs)) {
        return {
          type: data.type, name: string("name").slice(0, 32), status: string("status").slice(0, 16),
          duration_ms: data.duration_ms, existing: data.existing, repairs: data.repairs,
        }
      }
      break
    case "memory_pending":
      if (count(data.count)) return { type: data.type, count: data.count }
      break
    case "exit_ready":
    case "cleared":
      return { type: data.type }
    case "context":
      if (count(data.used) && count(data.reserved) && limit(data.capacity) && limit(data.input_limit) &&
        typeof data.estimated === "boolean" && tokenBreakdown(data.breakdown)) {
        return {
          type: data.type, model: string("model"), used: data.used, reserved: data.reserved,
          capacity: data.capacity, input_limit: data.input_limit, estimated: data.estimated, breakdown: data.breakdown,
        }
      }
      break
    case "message":
      if (data.role === "user" || data.role === "assistant") {
        return { type: data.type, role: data.role, text: string("text") }
      }
      break
    case "status":
      if (data.phase === "idle" || data.phase === "model" || data.phase === "tool" || data.phase === "approval") {
        return { type: data.type, phase: data.phase }
      }
      break
    case "execution_mode":
      if (data.mode === "local" || data.mode === "microvm") {
        return { type: data.type, mode: data.mode }
      }
      break
    case "stage_started":
      if (data.kind === "model") {
        return { type: data.type, stage_id: string("stage_id"), kind: data.kind }
      }
      if (data.kind === "tool" || data.kind === "approval") {
        return { type: data.type, stage_id: string("stage_id"), kind: data.kind, name: string("name") }
      }
      break
    case "stage_finished":
      if (typeof data.duration_ms === "number" && Number.isSafeInteger(data.duration_ms) && data.duration_ms >= 0 &&
        (data.outcome === "completed" || data.outcome === "failed" || data.outcome === "approved" ||
          data.outcome === "denied" || data.outcome === "interrupted")) {
        return { type: data.type, stage_id: string("stage_id"), duration_ms: data.duration_ms, outcome: data.outcome }
      }
      break
    case "queued":
      if ((data.kind === "prompt" || data.kind === "steer") && typeof data.count === "number" &&
        Number.isSafeInteger(data.count) && data.count > 0) {
        return { type: data.type, kind: data.kind, count: data.count, text: string("text") }
      }
      break
    case "steering_applied":
      return { type: data.type, text: string("text") }
    case "tool":
      if (data.phase === "started" || data.phase === "finished") {
        return { type: data.type, name: string("name"), phase: data.phase, text: string("text") }
      }
      break
    case "approval_required":
      if (data.allow_all !== undefined && typeof data.allow_all !== "boolean") break
      return {
        type: data.type, approval_id: string("approval_id"), name: string("name"), details: string("details"),
        ...(data.allow_all !== undefined && { allow_all: data.allow_all }),
      }
    case "approval_state":
      if (typeof data.active === "boolean") return { type: data.type, active: data.active }
      break
    case "approval_resolved":
      return { type: data.type, approval_id: string("approval_id") }
    case "sandbox_activity":
      return {
        type: data.type,
        label: boundText(string("label").replace(/[\t\r\n]/g, " "), 128, "…"),
        text: boundText(string("text"), 16_384, "\n… (truncated)"),
      }
    case "error":
    case "warning":
      return { type: data.type, message: string("message") }
  }
  throw new Error("Unrecognized or invalid worker event.")
}

function boundText(text: string, limit: number, suffix: string): string {
  if (text.length <= limit) return text
  return text.slice(0, limit - suffix.length).replace(/[\uD800-\uDBFF]$/u, "") + suffix
}

export function parseSubmission(text: string): WorkerRequest | undefined {
  const draft = text.trim()
  if (!draft) return
  if (draft === "/verify cancel") return { type: "cancel_verification" }
  if (draft === "/apply") return { type: "apply_patch" }
  if (draft.startsWith("/")) {
    const [verb, argument, extra] = draft.slice(1).split(/\s+/u, 3)
    if (verb === "approvals") {
      if (argument === "off" && !extra) return { type: "approvals_off" }
      throw new Error("Use /approvals off.")
    }
    if (verb === "keep") {
      if (argument && /^[a-zA-Z0-9_-]{1,64}$/u.test(argument) && !extra) {
        return { type: "keep_service", name: argument }
      }
      throw new Error("Use /keep <service-name>.")
    }
    const name = commands.find((command) => command === verb)
    if (name) {
      if (!argument) return { type: "command", name }
      if (name === "trust") {
        if (!/^\/trust\s+revoke\s+[0-9a-f]{12}$/u.test(draft)) {
          throw new Error("Use /trust or /trust revoke <id>.")
        }
        return { type: "command", name, argument: `revoke ${extra}` }
      }
      if (name === "skills" && !extra) return { type: "command", name, argument }
      if (name === "memory" && argument === "review" && !extra) return { type: "command", name, argument }
      if (name === "skills") throw new Error("Use /skills or /skills followed by one skill name.")
      if (name === "memory") throw new Error("Use /memory or /memory review.")
      throw new Error(`Use /${name} without arguments.`)
    }
  }
  const steering = /^\/steer(?:\s+|$)/u.exec(draft)
  if (!steering) return { type: "prompt", text: draft }
  const instruction = draft.slice(steering[0].length)
  if (!instruction) throw new Error("Provide an instruction after /steer.")
  return { type: "steer", text: instruction }
}
