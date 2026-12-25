import { useKeyboard } from "@opentui/react"
import { useEffect, useState } from "react"
import { colors, visibleText } from "./display"
import type { ExecutionMode, WorkerEvent } from "./protocol"
import type { WorkerStatus } from "./header"
import type { StartWorker, WorkerConnection } from "./worker"

export interface SavedChat {
  id: string
  workspace: string
  original_workspace: string
  model: string
  execution: ExecutionMode
  updated_at: number
}

export interface Chat {
  key: number
  id?: string
  project: string
  folder: string
  label: string
  status: WorkerStatus
  pending?: number
  approval?: string
  mode?: ExecutionMode
  review?: boolean
  merge?: Extract<WorkerEvent, { type: "merge_state" }>["state"]
  merged?: number
  changes?: Extract<WorkerEvent, { type: "changes" }>
  start: StartWorker
  worker?: WorkerConnection
}

export type WorkerFactory = (folder: string, resume?: string, execution?: ExecutionMode) => StartWorker
export type History = (workspace: string) => Promise<SavedChat[]>

export function updateChat(chat: Chat, event: WorkerEvent): Partial<Chat> | undefined {
  switch (event.type) {
    case "changes": return { changes: event }
    case "merge_state": return { merge: event.state }
    case "session_opened": return { id: event.id, folder: event.workspace, project: event.original_workspace || chat.project }
    case "message":
      if (event.role === "user" && !chat.label) return { label: event.text.replace(/\s+/g, " ").trim().slice(0, 70) }
      return
    case "status": return { status: event.phase }
    case "execution_mode": return { mode: event.mode }
    case "memory_pending": return { pending: event.count }
    case "approval_required": return { approval: event.approval_id }
    case "approval_resolved": if (chat.approval === event.approval_id) return { approval: undefined }
      return
    case "publication":
      if (event.state === "review" || event.state === "denied") return { review: true }
      if (event.state === "applied") return { review: false }
  }
}

const statusText = { idle: "Ready", starting: "Starting", approval: "Review", model: "Busy", tool: "Busy", disconnected: "Offline" }
const mergeText = { waiting: "Waiting", checking: "Checking", blocked: "Blocked", denied: "Declined", integrated: "Merged" }

function chatStatus(c: Chat) {
  if (c.approval) return "Review"
  if (c.status !== "idle") return statusText[c.status]
  if (c.review) return "Patch"
  return c.merge ? mergeText[c.merge] : "Ready"
}
export function chatName(chat: Chat) {
  return chat.label || (chat.id ? chat.id.slice(0, 8) : "New chat")
}

export function SessionList({ chats, active, focused, width, height, history, select, close, cursor, setCursor }: {
  chats: Chat[]; active: Chat; focused: boolean; width: number; height: number; history?: History
  select: (chat?: Chat | SavedChat) => void; close: (chat: Chat) => void
  cursor: number; setCursor: (value: number) => void
}) {
  const [saved, setSaved] = useState<SavedChat[]>([])
  const [message, setMessage] = useState("")
  useEffect(() => {
    let live = true
    setSaved([])
    if (!history) return
    setMessage("Loading history…")
    history(active.project).then(items => {
      if (live) { setSaved(items); setMessage("") }
    }, () => { if (live) setMessage("History unavailable") })
    return () => { live = false }
  }, [active.project, history, chats.length])
  const rows = [
    { title: "+ New session", state: "", item: undefined },
    ...chats.map(c => ({
      title: chatName(c), state: chatStatus(c), item: c,
    })),
    ...saved.filter(s => !chats.some(c => c.id === s.id && c.status !== "disconnected"))
      .map(s => ({ title: s.id.slice(0, 8) + " " + s.model, state: "Saved", item: s })),
  ]
  const current = Math.min(cursor, rows.length - 1)
  const capacity = Math.max(1, height - 6)
  const first = Math.max(0, Math.min(rows.length - capacity, current - Math.floor(capacity / 2)))
  useKeyboard(key => {
    if (!focused) return
    const step = key.name === "down" ? 1 : key.name === "up" ? -1 :
      key.name === "pageup" ? -capacity : key.name === "pagedown" ? capacity : 0
    if (step) setCursor(Math.max(0, Math.min(current + step, rows.length - 1)))
    else if (key.name === "return" || key.name === "enter") select(rows[current].item)
    else if (key.name === "x") {
      const item = rows[current].item
      if (item && "key" in item) close(item)
    } else return
    key.preventDefault()
  })
  return <box width={width} height="100%" flexShrink={0} border={["right"]} paddingX={1}
    borderColor={focused ? colors.accent : colors.edge} flexDirection="column">
    <text height={2} fg={focused ? colors.accent : colors.text}><b>{focused ? "▸ Sessions" : "Sessions"}</b></text>
    {rows.slice(first, first + capacity).map(({ title, state, item }, i) => {
      const mark = focused && i + first === current
      return <box key={i + first} flexDirection="row" height={1} gap={1}>
        <text truncate wrapMode="none" flexGrow={1} fg={mark ? colors.accent : item === active ? colors.text : colors.muted}>
          {mark ? "▸" : item === active ? "●" : " "} {visibleText(title).replace(/[\n\t]/g, " ")}
        </text>
        <text flexShrink={0} fg={state === "Review" || state === "Patch" ? colors.attention : colors.muted}>{state}</text>
      </box>
    })}
    <text fg={colors.muted} truncate>{message || (rows.length > capacity ? `${current + 1}/${rows.length}` : "")}</text>
    <box flexGrow={1} />
    {focused && <text fg={colors.muted}>↑↓ move · Enter open{"\n"}x close · Esc chat</text>}
  </box>
}
