import { MouseButton, type MouseEvent } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useEffect, useMemo, useRef, useState } from "react"
import { colors, visibleText } from "./display"
import { BoxLoader } from "./loader"
import type { ExecutionMode, WorkerEvent } from "./protocol"
import type { WorkerStatus } from "./header"
import type { StartWorker, WorkerConnection } from "./worker"

export interface SavedChat {
  id: string
  title?: string
  workspace: string
  original_workspace: string
  model: string
  provider?: string
  execution: ExecutionMode
  updated_at: number
}

export interface Chat {
  key: number
  id?: string
  project: string
  folder: string
  label: string
  model?: string
  updatedAt?: number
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

export type WorkerFactory = (folder: string, resume?: string, execution?: ExecutionMode, eager?: boolean) => StartWorker
export type History = (workspace: string) => Promise<SavedChat[]>

export function updateChat(chat: Chat, event: WorkerEvent): Partial<Chat> | undefined {
  switch (event.type) {
    case "changes": return { changes: event }
    case "merge_state": return { merge: event.state }
    case "session_opened": return {
      id: event.id, folder: event.workspace, project: event.original_workspace || chat.project, model: event.model,
      ...(event.title && { label: event.title }),
      ...(chat.folder !== event.workspace && { changes: undefined }),
    }
    case "cleared": return { label: "" }
    case "context": return { model: event.model }
    case "message":
      return {
        label: chat.label || (event.role === "user" ? event.text.replace(/\s+/g, " ").trim().slice(0, 70) : ""),
        updatedAt: chat.status === "starting" ? chat.updatedAt : Date.now() / 1000,
      }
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

const statusText = { idle: "Ready", starting: "Starting", approval: "Review", model: "Running", tool: "Running", disconnected: "Offline" }
const mergeText = { waiting: "Waiting", checking: "Checking", blocked: "Blocked", denied: "Declined", integrated: "Merged" }

function chatStatus(c: Chat) {
  if (c.approval) return "Review"
  if (c.status !== "idle") return statusText[c.status]
  if (c.review) return "Patch"
  return c.merge ? mergeText[c.merge] : "Ready"
}
export function chatName(chat: Chat | SavedChat) {
  const label = "key" in chat ? chat.label : chat.title
  return singleLine(label?.trim() || "New chat")
}

function age(timestamp: number | undefined, now: number) {
  if (!timestamp) return ""
  const minutes = Math.floor((now - timestamp) / 60)
  if (minutes < 1) return "now"
  if (minutes < 60) return minutes + "m"
  if (minutes < 1440) return Math.floor(minutes / 60) + "h"
  return Math.floor(minutes / 1440) + "d"
}

function singleLine(value: string) {
  return visibleText(value).replace(/[\n\t]/g, " ")
}

// Keep the start of a long task title intact, including wide characters.
const graphemes = new Intl.Segmenter()
function title(line: string, width: number) {
  if (Bun.stringWidth(line) <= width) return line
  let prefix = ""
  for (const { segment } of graphemes.segment(line)) {
    width -= Bun.stringWidth(segment)
    if (width < 1) break
    prefix += segment
  }
  return prefix.trimEnd() + "…"
}

function rowKey(item: Chat | SavedChat) {
  return "key" in item ? `open:${item.key}` : item.id
}

export function SessionList({ chats, active, focused, width, height, history, select, close, cursor, setCursor,
  defaultModel, defaultProvider, disabled }: {
  chats: Chat[]; active: Chat; focused: boolean; width: number; height: number; history?: History
  defaultModel?: string; defaultProvider?: string; disabled?: boolean
  select: (chat?: Chat | SavedChat) => void; close: (chat: Chat) => void
  cursor?: string; setCursor: (value: string | undefined) => void
}) {
  const [saved, setSaved] = useState<SavedChat[]>([])
  const pressed = useRef<string | null>(null)
  const [message, setMessage] = useState("")
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 60_000)
    return () => clearInterval(timer)
  }, [])
  useEffect(() => setSaved([]), [active.project, history])
  useEffect(() => {
    let live = true
    if (!history) { setMessage(""); return }
    setMessage("Loading history…")
    history(active.project).then(items => {
      if (live) { setSaved(items); setMessage("") }
    }, () => { if (live) setMessage("History unavailable") })
    return () => { live = false }
  }, [active.project, history, chats.length])

  const summaries = useMemo(() => {
    const byId = new Map<string, SavedChat>()
    for (const item of saved) {
      const previous = byId.get(item.id)
      if (!previous || item.updated_at > previous.updated_at) byId.set(item.id, item)
    }
    return byId
  }, [saved])
  const openIds = new Set(chats.map(c => c.id))
  const rows = [...chats, ...Array.from(summaries.values()).filter(item => !openIds.has(item.id))]
  const summaryFor = (item: Chat | SavedChat) => item.id ? summaries.get(item.id) : undefined
  const updatedAt = (item: Chat | SavedChat) =>
    "key" in item ? item.updatedAt ?? summaryFor(item)?.updated_at ?? 0 : item.updated_at
  rows.sort((a, b) => updatedAt(b) - updatedAt(a))

  // Track the selected chat even if new history or a worker message moves it.
  // Position zero is always the new-conversation action.
  const current = rows.findIndex(item => rowKey(item) === cursor) + 1
  const compact = height < 12
  const padding = width >= 30 ? 2 : 1
  const textWidth = width - 2 * padding - 2 // reserve a marker and space for every title
  const gap = height >= 24 ? 1 : 0
  const footer = focused && height >= 7
  const available = height - (compact ? 2 : 4) - (footer ? 2 : 0) - (message ? 1 : 0)
  const rowHeight = compact ? 1 : 2
  const capacity = Math.max(1, Math.floor(available / (rowHeight + gap)))
  const anchor = focused ? current - 1 : rows.indexOf(active)
  const first = Math.max(0, Math.min(rows.length - capacity, anchor - Math.floor(capacity / 2)))
  const currentRow = rows[current - 1]

  function move(position: number) {
    setCursor(position ? rowKey(rows[position - 1]) : undefined)
  }

  function choose(item?: Chat | SavedChat) {
    select(item && "key" in item && item.status === "disconnected" ? summaryFor(item) ?? item : item)
  }

  useKeyboard(key => {
    if (!focused || disabled) return
    const step = key.name === "down" ? 1 : key.name === "up" ? -1 :
      key.name === "pageup" ? -capacity : key.name === "pagedown" ? capacity : 0
    if (step) move(Math.max(0, Math.min(current + step, rows.length)))
    else if (key.name === "home") move(0)
    else if (key.name === "end") move(rows.length)
    else if (key.name === "return" || key.name === "enter") choose(currentRow)
    else if (key.name === "x") {
      if (currentRow && "key" in currentRow) close(currentRow)
    } else return
    key.preventDefault()
  })

  function mouse(position: number) {
    const item = rows[position - 1]
    const identity = item ? rowKey(item) : "new"
    return {
      onMouseDown(event: MouseEvent) {
        if (!disabled && event.button === MouseButton.LEFT) pressed.current = identity
      },
      onMouseOut() { pressed.current = null },
      onMouseDragEnd() { pressed.current = null },
      onMouseUp(event: MouseEvent) {
        const start = pressed.current
        pressed.current = null
        if (disabled || event.button !== MouseButton.LEFT || event.isDragging || start !== identity) return
        move(position)
        choose(item)
      },
    }
  }

  const newSelected = focused && current === 0
  return <box width={width} height="100%" flexShrink={0} paddingX={padding} paddingTop={compact ? 0 : 1}
    backgroundColor={colors.panel} flexDirection="column">
    <box height={compact ? 1 : 2} flexDirection="row" justifyContent="space-between">
      <text fg={colors.text}><span fg={colors.accent}>{focused ? "▸" : "■"}</span> <b>conversations</b></text>
      <text fg={colors.secondary}>{rows.length}</text>
    </box>
    <text height={1} selectable={false} fg={colors.text} bg={newSelected ? colors.focused : colors.panel} {...mouse(0)}>
      <span fg={colors.accent}>{newSelected ? "▸" : "+"}</span> new conversation
    </text>
    {rows.slice(first, first + capacity).map((item, i) => {
      const index = first + i, mark = focused && index + 1 === current
      const open = "key" in item
      const summary = summaryFor(item)
      const model = item.model || summary?.model || defaultModel
      const provider = summary?.model === model ? summary?.provider : model === defaultModel ? defaultProvider : ""
      const state = open ? chatStatus(item) : "Ready"
      const stamp = open && !item.id && !item.label ? "" : age(updatedAt(item), now)
      const badge = state === "Ready" ? stamp : state
      const metaWidth = textWidth - (badge ? badge.length + 1 : 0)
      // Leave the title its own line. Only add the provider when it distinguishes
      // this model from the default and fits beside the status.
      const full = provider && provider !== defaultProvider && model ? singleLine(provider + " · " + model) : ""
      const meta = full && Bun.stringWidth(full) <= metaWidth ? full : singleLine(model ?? provider ?? "")
      const label = chatName(item)
      const loading = state === "Running" || state === "Starting"
      const indicator = mark ? "▸" : item === active ? "▏" : " "
      const name = title(label, compact ? metaWidth : textWidth)
      const status = badge && <text selectable={false} flexShrink={0}
        fg={loading || state === "Review" || state === "Patch" ? colors.accent : colors.secondary}>{badge}</text>
      return <box key={rowKey(item)} flexDirection="column" marginTop={gap} flexShrink={0} height={rowHeight}
        backgroundColor={mark ? colors.focused : item === active ? colors.selected : colors.panel}
        {...mouse(index + 1)}>
        <box flexDirection="row" height={1} gap={1}>
          {loading && !mark ? <BoxLoader /> :
            <text selectable={false} fg={colors.accent} width={1}>{indicator}</text>}
          <text selectable={false} truncate wrapMode="none" flexGrow={1} flexShrink={1} minWidth={0}
            fg={mark || item === active ? colors.text : colors.title}>
            <b>{name}</b>
          </text>
          {compact && status}
        </box>
        {!compact && <box flexDirection="row" height={1} paddingLeft={2} gap={1}>
          <text selectable={false} fg={colors.secondary} flexGrow={1} truncate wrapMode="none">{meta}</text>
          {status}
        </box>}
      </box>
    })}
    {message && <text fg={colors.secondary} truncate>{message}</text>}
    <box flexGrow={1} />
    {footer && <text fg={colors.secondary} height={2}>↑↓ move  Enter open{"\n"}x close  Esc chat</text>}
  </box>
}
