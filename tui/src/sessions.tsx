import { MouseButton, type MouseEvent } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useEffect, useMemo, useRef, useState } from "react"
import { colors, visibleText } from "./display"
import { BoxLoader } from "./loader"
import { HISTORY_PAGE, type ExecutionMode, type WorkerEvent } from "./protocol"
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
  activityVisible?: boolean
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
export { HISTORY_PAGE }
export type History = (workspace: string, offset?: number, toEnd?: boolean) => Promise<SavedChat[]>

export function updateChat(chat: Chat, event: WorkerEvent): Partial<Chat> | undefined {
  switch (event.type) {
    case "changes": return { changes: event }
    case "merge_state": return { merge: event.state }
    case "session_opened": return {
      id: event.id, folder: event.workspace, project: event.original_workspace || chat.project, model: event.model,
      ...(event.title && { label: event.title }),
      ...(chat.folder !== event.workspace && { changes: undefined }),
    }
    case "cleared": return { label: "", activityVisible: undefined }
    case "context": return { model: event.model }
    case "message":
      return {
        activityVisible: chat.activityVisible ?? true,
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

const statusText = { starting: "Starting", approval: "Review", model: "Running", tool: "Running", disconnected: "Offline" }
const mergeText = { waiting: "Waiting", checking: "Checking", blocked: "Blocked", denied: "Declined", integrated: "Merged" }

function chatStatus(c: Chat) {
  if (c.approval) return "Review"
  if (c.status !== "idle") return statusText[c.status]
  if (c.review) return "Patch"
  return c.merge && mergeText[c.merge]
}

export function chatName(chat: Chat | SavedChat) {
  const label = "key" in chat ? chat.label : chat.title
  return singleLine(label?.trim() || "New chat")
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

export function SessionList({ chats, active, focused, width, height, history, historyVersion, select, close, cursor, setCursor, disabled }: {
  chats: Chat[]; active: Chat; focused: boolean; width: number; height: number; history?: History
  historyVersion?: number
  disabled?: boolean
  select: (chat?: Chat | SavedChat) => void; close: (chat: Chat) => void
  cursor?: string; setCursor: (value: string | undefined) => void
}) {
  const [page, setPage] = useState<{ project: string; items: SavedChat[]; more: boolean }>()
  const saved = page?.project === active.project && history ? page.items : undefined
  const more = saved && page?.more
  const nextPage = useRef<((toEnd: boolean) => void) | undefined>(undefined)
  const [seekEnd, setSeekEnd] = useState(false)
  const pressed = useRef<string | null>(null)
  const [failed, setFailed] = useState(false)
  const message = !history ? "" : failed ? "History unavailable" : saved ? "" : "Loading history…"
  useEffect(() => {
    setSeekEnd(false)
    if (!history) return
    const project = active.project
    let live = true
    setFailed(false)
    // Keep the last page visible during a refresh. Only one read per offset
    // may be in flight, even if several navigation keys arrive together.
    function read(offset: number, toEnd = false) {
      nextPage.current = undefined
      const pending = offset ? history!(project, offset, toEnd) : history!(project)
      pending.then(items => {
        if (!live) return
        const more = !toEnd && items.length === HISTORY_PAGE
        if (more) nextPage.current = end => read(offset + HISTORY_PAGE, end)
        setPage(previous => ({ project, more, items: offset ? [...(previous?.items ?? []), ...items] : items }))
      }, () => {
        if (!live) return
        if (!offset) setPage(undefined)
        setFailed(true)
        setSeekEnd(false)
      })
    }
    read(0)
    return () => { live = false; nextPage.current = undefined }
  }, [active.project, history, historyVersion])

  const summaries = useMemo(() => {
    const byId = new Map<string, SavedChat>()
    for (const item of saved ?? []) {
      const previous = byId.get(item.id)
      if (!previous || item.updated_at > previous.updated_at) byId.set(item.id, item)
    }
    return byId
  }, [saved])
  const summaryFor = (item: Chat | SavedChat) => item.id ? summaries.get(item.id) : undefined
  const visible = width > 0
  const rows = useMemo(() => {
    // Worker events and cursor movement should not repeatedly sort hidden history.
    if (!visible) return []
    const openIds = new Set(chats.map(c => c.id))
    const items = [...chats, ...Array.from(summaries.values()).filter(item => !openIds.has(item.id))]
    const updatedAt = (item: Chat | SavedChat) =>
      "key" in item ? item.updatedAt ?? summaryFor(item)?.updated_at ?? 0 : item.updated_at
    return items.sort((a, b) => updatedAt(b) - updatedAt(a))
  }, [chats, summaries, visible])

  // Track the selected chat even if new history or a worker message moves it.
  // Position zero is always the new-conversation action.
  const current = rows.findIndex(item => rowKey(item) === cursor) + 1
  const compact = height < 12
  const padding = width >= 32 ? 2 : 1
  const textWidth = width - 2 * padding - 2 // reserve a marker and space for every title
  const footer = focused && height >= 7
  const capacity = Math.max(1, height - (compact ? 2 : 5) - (footer ? 2 : 0) - (message ? 1 : 0))
  const anchor = focused ? current - 1 : rows.indexOf(active)
  const first = Math.max(0, Math.min(rows.length - capacity, anchor - Math.floor(capacity / 2)))
  const currentRow = rows[current - 1]

  useEffect(() => {
    if (!visible || !focused || disabled || failed) {
      setSeekEnd(false)
      return
    }
    if (more && (seekEnd || first + capacity >= rows.length)) nextPage.current?.(seekEnd)
    if (seekEnd && !more && (saved || !history)) {
      setCursor(rows.length ? rowKey(rows[rows.length - 1]) : undefined)
      setSeekEnd(false)
    }
  }, [visible, focused, disabled, failed, more, seekEnd, first, capacity, rows, saved, history, setCursor])

  function move(position: number) {
    setSeekEnd(false)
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
    else if (key.name === "end") {
      move(rows.length)
      if (history && (!saved || more)) setSeekEnd(true)
    }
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

  // Keep the current project's history ready while the sidebar is hidden.
  if (!visible) return null
  const newSelected = focused && current === 0
  return <box width={width} height="100%" flexShrink={0} paddingX={padding} paddingTop={compact ? 0 : 1}
    backgroundColor={colors.panel} flexDirection="column" onMouseScroll={event => {
      if (!focused || disabled) return
      if (event.scroll?.direction === "up") move(Math.max(0, current - 3))
      if (event.scroll?.direction === "down") move(Math.min(rows.length, current + 3))
    }}>
    <box height={compact ? 1 : 2} flexDirection="row" justifyContent="space-between">
      <text fg={colors.text}><span fg={colors.accent}>{focused ? "▸" : "■"}</span> <b>conversations</b></text>
      <text fg={colors.secondary}>{rows.length}{more ? "+" : ""}</text>
    </box>
    <text height={1} marginBottom={compact ? 0 : 1} selectable={false} fg={colors.text}
      bg={newSelected ? colors.focused : colors.panel} {...mouse(0)}>
      <span fg={colors.accent}>{newSelected ? "▸" : "+"}</span> new conversation
    </text>
    {rows.slice(first, first + capacity).map((item, i) => {
      const index = first + i, mark = focused && index + 1 === current
      const state = "key" in item ? chatStatus(item) : undefined
      const label = chatName(item)
      const loading = state === "Running" || state === "Starting"
      const indicator = mark ? "▸" : item === active ? "▏" : " "
      // The spinner can carry startup status while a saved title is being restored.
      const badge = state === "Starting" && !mark && Bun.stringWidth(label) + state.length + 1 > textWidth
        ? undefined : state
      const name = title(label, textWidth - (badge ? badge.length + 1 : 0))
      const background = index % 2 ? colors.alternateRow : colors.panel
      return <box key={rowKey(item)} flexDirection="row" gap={1} flexShrink={0} height={1}
        backgroundColor={mark ? colors.focused : item === active ? colors.selected : background}
        {...mouse(index + 1)}>
        {loading && !mark ? <BoxLoader /> :
          <text selectable={false} fg={colors.accent} width={1}>{indicator}</text>}
        <text selectable={false} truncate wrapMode="none" flexGrow={1} flexShrink={1} minWidth={0} fg={colors.text}>
          <b>{name}</b>
        </text>
        {badge && <text selectable={false} flexShrink={0}
          fg={loading || state === "Review" || state === "Patch" ? colors.accent : colors.secondary}>{badge}</text>}
      </box>
    })}
    {message && <text fg={colors.secondary} truncate>{message}</text>}
    <box flexGrow={1} />
    {footer && <text fg={colors.secondary} height={2}>↑↓ move  Enter open{"\n"}x close  Esc chat</text>}
  </box>
}
