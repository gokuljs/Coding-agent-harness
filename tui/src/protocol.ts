export const HISTORY_PAGE = 64

export const commands = ["context", "feedback", "verify", "checks", "diagnostics", "trust", "memory", "skills", "microcompact", "compact", "clear", "exit"] as const

export type WorkerRequest =
  | { type: "bind_model"; provider: string; model: string; endpoint: string; region: string }
  | { type: "merge" }
  | { type: "switch_model"; provider: string; model: string; endpoint: string; region: string; choice: "continue" | "fresh" }
  | { type: "tracing_changed"; enabled: boolean }
  | { type: "changes" }
  | { type: "prepare_workspace_switch" }
  | { type: "command"; name: typeof commands[number]; argument?: string }
  | { type: "prompt"; text: string; request_id?: string; workspace_identity?: [string, string] }
  | { type: "steer"; text: string; task_id?: string }
  | { type: "cancel_prompt" }
  | { type: "approval"; approval_id: string; approved: boolean; all?: true; trust?: true; cancelled?: boolean }
  | { type: "approvals_off" }
  | { type: "keep_service"; name: string }
  | { type: "apply_patch" }
  | { type: "cancel_verification" }

export type ExecutionMode = "local" | "microvm"
export type SandboxStatus = "pending" | "checking" | "verified" | "blocked"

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

const agentStates = ["queued", "running", "waiting", "completed", "failed", "blocked", "cancelled"] as const

export type Agent = {
  type: "agent"
  prompt_id: string
  id: string
  parent_id: string
  role: string
  assignment: string
  status: typeof agentStates[number]
  detail: string
  files: string[]
  checks: string[]
  elapsed_ms: number
  tokens: number
  cost: number | null
  retries?: number
  repairs?: number
}

export type ModelCost = { provider: string; model: string; cost: number | null; source: "usage" | "estimate" | "unknown" }
export type SessionUsage = {
  input_tokens?: number | null
  output_tokens?: number | null
  completed_agents?: number
  partial?: boolean
  models?: ModelCost[]
  type: "usage"
  prompt_id: string
  elapsed_ms: number
  tokens: number
  model_cost: number | null
  infrastructure_cost: number | null
}

const publications = ["review", "unchanged", "denied", "failed", "cancelled", "applied"] as const
const mergeStates = ["waiting", "checking", "blocked", "denied", "integrated"] as const

export type ChangedFile = {
  path: string
  text: string
  owned: boolean
  status?: "A" | "M" | "D"
  additions?: number
  deletions?: number
}

export type WorkerEvent =
  | { type: "recent_messages"; messages: { role: "user" | "assistant"; text: string }[] }
  | { type: "merge_state"; state: typeof mergeStates[number]; message: string }
  | { type: "changes"; branch?: string; pending?: boolean; files: ChangedFile[]; truncated: boolean; error?: boolean }
  | { type: "publication"; turn: number; state: typeof publications[number]; verified: boolean; files: number }
  | { type: "session_opened"; id: string; workspace: string; original_workspace?: string; model: string; title?: string }
  | Agent
  | SessionUsage
  | Verification
  | ContextUsage
  | { type: "cleared" }
  | { type: "memory_pending"; count: number }
  | { type: "workspace_switch_ready" }
  | { type: "workspace_switch_blocked"; message: string }
  | { type: "exit_ready" }
  | { type: "message"; role: "user" | "assistant"; text: string }
  | { type: "status"; phase: Phase }
  | { type: "execution_mode"; mode: ExecutionMode }
  | { type: "sandbox_status"; status: SandboxStatus }
  | StageStarted
  | StageFinished
  | { type: "queued"; kind: "prompt" | "steer"; count: number; text: string }
  | { type: "prompt_accepted"; request_id: string }
  | { type: "prompt_rejected"; request_id: string; message: string }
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

function cost(value: unknown): value is number | null {
  return value === null || (typeof value === "number" && Number.isFinite(value) && value >= 0)
}

function breakdown(data: Record<string, unknown>) {
  if (data.models === undefined) return {}
  if (!Array.isArray(data.models) || (data.input_tokens !== null && !count(data.input_tokens))
      || (data.output_tokens !== null && !count(data.output_tokens))
      || typeof data.partial !== "boolean" || !count(data.completed_agents)) throw new Error("Invalid usage breakdown.")
  const models = data.models.map((item): ModelCost => {
    if (!item || typeof item.provider !== "string" || typeof item.model !== "string" || !cost(item.cost)
        || !["usage", "estimate", "unknown"].includes(item.source)) throw new Error("Invalid model cost.")
    return { provider: item.provider, model: item.model, cost: item.cost, source: item.source }
  })
  return { models, input_tokens: data.input_tokens, output_tokens: data.output_tokens,
    partial: data.partial, completed_agents: data.completed_agents }
}

function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string")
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
    case "merge_state": {
      const state = mergeStates.find(s => s === data.state)
      if (state) return { type: data.type, state, message: string("message") }
      break
    }
    case "changes":
      if (!Array.isArray(data.files) || data.files.length > 100 || typeof data.truncated !== "boolean") break
      if (data.pending !== undefined && typeof data.pending !== "boolean") break
      return {
        type: data.type, truncated: data.truncated, error: data.error === true,
        ...(data.pending !== undefined && { pending: data.pending }),
        ...(data.branch !== undefined && { branch: string("branch") }),
        files: data.files.map((file): ChangedFile => {
          if (!file || typeof file.path !== "string" || typeof file.text !== "string" || typeof file.owned !== "boolean")
            throw new Error("Invalid file preview.")
          const preview = { path: file.path, text: file.text, owned: file.owned }
          if (file.status === undefined && file.additions === undefined && file.deletions === undefined) return preview
          if (!["A", "M", "D"].includes(file.status) || !count(file.additions) || !count(file.deletions))
            throw new Error("Invalid change totals.")
          return { ...preview, status: file.status, additions: file.additions, deletions: file.deletions }
        }),
      }
    case "publication": {
      const state = publications.find((s) => s === data.state)
      if (state && count(data.turn) && count(data.files) && typeof data.verified === "boolean") {
        return { type: data.type, turn: data.turn, state, files: data.files, verified: data.verified }
      }
      break
    }
    case "session_opened":
      if (/^[0-9a-f]{32}$/.test(string("id")) && string("workspace")) {
        return { type: data.type, id: string("id"), workspace: string("workspace"), model: string("model"),
          ...(data.title !== undefined && { title: string("title") }),
          ...(data.original_workspace !== undefined && { original_workspace: string("original_workspace") }) }
      }
      break
    case "agent": {
      const status = agentStates.find((state) => state === data.status)
      if (status && string("id") && strings(data.files) && strings(data.checks) &&
          (data.retries === undefined || count(data.retries)) && (data.repairs === undefined || count(data.repairs)) &&
          count(data.elapsed_ms) && count(data.tokens) && cost(data.cost)) {
        return {
          type: data.type, prompt_id: string("prompt_id"), id: string("id"), parent_id: string("parent_id"),
          role: string("role"), assignment: string("assignment"), status, detail: string("detail"),
          files: data.files, checks: data.checks, elapsed_ms: data.elapsed_ms, tokens: data.tokens, cost: data.cost,
          ...(data.retries !== undefined && { retries: data.retries }),
          ...(data.repairs !== undefined && { repairs: data.repairs }),
        }
      }
      break
    }
    case "usage":
      if (count(data.elapsed_ms) && count(data.tokens) && cost(data.model_cost) && cost(data.infrastructure_cost)) {
        return {
          type: data.type, prompt_id: string("prompt_id"), elapsed_ms: data.elapsed_ms, tokens: data.tokens,
          model_cost: data.model_cost, infrastructure_cost: data.infrastructure_cost, ...breakdown(data),
        }
      }
      break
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
    case "workspace_switch_ready":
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
    case "sandbox_status":
      if (data.status === "pending" || data.status === "checking" || data.status === "verified" || data.status === "blocked") {
        return { type: data.type, status: data.status }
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
    case "prompt_accepted":
    case "prompt_rejected": {
      const request_id = string("request_id")
      if (!/^[0-9a-f]{32}$/.test(request_id)) break
      return data.type === "prompt_accepted" ? { type: data.type, request_id }
        : { type: data.type, request_id, message: string("message") }
    }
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
    case "workspace_switch_blocked":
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
  if (draft === "/merge") return { type: "merge" }
  if (/^\/merge\s/u.test(draft)) throw new Error("Use /merge without arguments.")
  if (draft === "/verify cancel") return { type: "cancel_verification" }
  if (draft === "/cancel") return { type: "cancel_prompt" }
  if (draft === "/apply") return { type: "apply_patch" }
  if (draft.startsWith("/")) {
    const [verb, argument, extra] = draft.slice(1).split(/\s+/u, 3)
    if (verb === "cancel") throw new Error("Use /cancel without arguments.")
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
  if (instruction.startsWith("@")) {
    const target = /^@([a-zA-Z0-9_-]{1,64})\s+(.+)$/su.exec(instruction)
    if (!target) throw new Error("Use /steer @task-id followed by an instruction.")
    return { type: "steer", task_id: target[1], text: target[2] }
  }
  return { type: "steer", text: instruction }
}
