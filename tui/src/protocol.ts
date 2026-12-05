export type WorkerRequest =
  | { type: "prompt" | "steer"; text: string }
  | { type: "approval"; approval_id: string; approved: boolean }

export type Phase = "idle" | "model" | "tool" | "approval"

export type Approval = {
  type: "approval_required"
  approval_id: string
  name: string
  details: string
}

export type WorkerEvent =
  | { type: "message"; role: "user" | "assistant"; text: string }
  | { type: "status"; phase: Phase }
  | { type: "queued"; kind: "prompt" | "steer"; count: number; text: string }
  | { type: "steering_applied"; text: string }
  | { type: "tool"; name: string; phase: "started" | "finished"; text: string }
  | Approval
  | { type: "approval_resolved"; approval_id: string }
  | { type: "error"; message: string }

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
      return { type: data.type, approval_id: string("approval_id"), name: string("name"), details: string("details") }
    case "approval_resolved":
      return { type: data.type, approval_id: string("approval_id") }
    case "error":
      return { type: data.type, message: string("message") }
  }
  throw new Error("Unrecognized or invalid worker event.")
}

export function parseSubmission(text: string): WorkerRequest | undefined {
  const draft = text.trim()
  if (!draft) return
  const steering = /^\/steer(?:\s+|$)/u.exec(draft)
  if (!steering) return { type: "prompt", text: draft }
  const instruction = draft.slice(steering[0].length)
  if (!instruction) throw new Error("Provide an instruction after /steer.")
  return { type: "steer", text: instruction }
}
