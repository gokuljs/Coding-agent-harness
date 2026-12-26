import { MouseButton } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useEffect, useMemo, useRef, useState } from "react"
import { colors, sessionHeading, visibleText } from "./display"
import type { Chat } from "./sessions"
import type { ChangedFile } from "./protocol"

const ink = {
  body: "#bcbcbc", green: colors.success, red: colors.error, hunk: colors.thinking,
  added: "#a4d5bd", removed: "#f4a89d", addBg: "#0a1911", removeBg: "#1e0e0c",
}

function diffLines(text: string) {
  const lines = visibleText(text).split("\n")
  const section = /^(?:Staged|Working tree|Merged)$/
  const multiple = lines.filter(line => section.test(line)).length > 1
  let next: number | undefined
  return lines.flatMap(line => {
    if (!line || line.startsWith("diff --git ")) return []
    if (section.test(line)) {
      next = undefined
      if (!multiple && line === "Working tree") return []
    }
    if (next === undefined && (line.startsWith("--- ") || line.startsWith("+++ "))) return []
    const hunk = /^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line)
    if (hunk) next = Number(hunk[1])
    const mark = line[0]
    const source = mark === "+" || mark === "-" || mark === " "
    const number = source && mark !== "-" && next !== undefined ? String(next++) : ""
    return [{ number, sign: source ? mark : " ", text: source ? line.slice(1) : line, hunk: !!hunk }]
  })
}

const graphemes = new Intl.Segmenter()

// Split in terminal cells. Preserve indentation and keep wide glyphs together.
function wrapCode(source: string, width: number) {
  const text = source.replaceAll("\t", "    ")
  if (Bun.stringWidth(text) <= width) return [text]
  const parts: string[] = []
  let part = "", cells = 0
  for (const { segment } of graphemes.segment(text)) {
    const size = Bun.stringWidth(segment)
    if (cells + size > width && part) {
      const space = part.lastIndexOf(" ") + 1
      const cut = space > part.length * 0.65 ? space : part.length
      parts.push(part.slice(0, cut))
      part = part.slice(cut)
      cells = Bun.stringWidth(part)
    }
    part += segment
    cells += size
  }
  parts.push(part)
  return parts
}

// Keep only visible rows mounted, even for a patch with thousands of lines.
function Diff({ file, focused, width, height }: { file: ChangedFile; focused: boolean; width: number; height: number }) {
  const rows = useMemo(() => diffLines(file.text).flatMap(line => {
    const gutter = line.number.padStart(width >= 60 ? 5 : 3)
    // Reserve the sign, two spaces and a scrollbar cell to avoid reflow.
    return wrapCode(line.text, Math.max(2, width - gutter.length - 4)).map((text, i) => ({
      ...line, text, gutter: i ? " ".repeat(gutter.length) : gutter, continued: i > 0,
    }))
  }), [file.text, width])
  const [offset, setOffset] = useState(0)
  const last = Math.max(0, rows.length - height)
  const first = Math.min(offset, last)
  const thumb = last ? Math.round(first * (height - 1) / last) : -1
  const move = (delta: number) => setOffset(value => Math.max(0, Math.min(last, Math.min(value, last) + delta)))
  useKeyboard(key => {
    if (!focused) return
    if (key.name === "pageup") move(-Math.max(1, height - 2))
    else if (key.name === "pagedown") move(Math.max(1, height - 2))
    else if (key.name === "home") setOffset(0)
    else if (key.name === "end") setOffset(last)
    else return
    key.preventDefault()
  })

  return <box flexGrow={1} flexShrink={1} minHeight={1} overflow="hidden"
    onMouseScroll={event => {
      if (event.scroll?.direction === "up") move(-3)
      if (event.scroll?.direction === "down") move(3)
    }}>
    {rows.slice(first, first + height).map(({ gutter, sign, text, hunk, continued }, i) => {
      const plus = sign === "+"
      const minus = sign === "-"
      const background = plus ? ink.addBg : minus ? ink.removeBg : colors.panel
      const foreground = plus ? ink.added : minus ? ink.removed : hunk ? ink.hunk : ink.body
      return <box key={i} height={1} flexDirection="row" flexShrink={0} backgroundColor={background}>
        <text height={1} flexGrow={1} minWidth={0} wrapMode="none" truncate fg={foreground}>
          <span fg={colors.secondary}>{gutter} </span>
          <span fg={plus ? ink.green : minus ? ink.red : ink.body}>{continued ? "↳" : sign} </span>{text}
        </text>
        {last > 0 && <text flexShrink={0} fg={colors.secondary}>{i === thumb ? "▕" : " "}</text>}
      </box>
    })}
  </box>
}

export function Changes({ chat, width, height, focused, onFocus }: {
  chat: Chat; width: number; height: number; focused: boolean; onFocus?: () => void
}) {
  const [selected, select] = useState<string>()
  const [failed, setFailed] = useState(false)
  const files = chat.changes?.files ?? []
  const pending = chat.changes?.pending
  const current = Math.max(0, files.findIndex(row => row.path === selected))
  const file = files[current]
  const count = Math.max(1, Math.min(8, Math.floor(height / 4), files.length))
  const first = Math.max(0, Math.min(current - Math.floor(count / 2), files.length - count))
  const branch = visibleText(chat.changes?.branch ?? "").replace(/[\t\n]/g, " ")
  const additions = files.reduce((n, row) => n + (row.additions ?? 0), 0)
  const deletions = files.reduce((n, row) => n + (row.deletions ?? 0), 0)
  const unavailable = failed || chat.status === "disconnected" || chat.changes?.error
  const compact = height < 18
  const inset = width >= 44 ? 2 : 1
  const footerRows = focused ? (width >= 53 ? 1 : 2) : 0
  const previewHeight = Math.max(1, height - count - footerRows - (compact ? 2 : 6) - (unavailable ? 1 : 0))

  function refresh() {
    setFailed(false)
    void chat.worker?.send({ type: "changes" }).catch(() => setFailed(true))
  }

  // The first command can bind an idle preview to a different worktree
  // without replacing the connection or changing the worker status.
  useEffect(refresh, [chat.worker, chat.id, chat.folder, chat.status, chat.merged])
  const wasFocused = useRef(focused)
  useEffect(() => {
    if (focused && !wasFocused.current) refresh()
    wasFocused.current = focused
  }, [focused])
  useKeyboard(key => {
    if (!focused) return
    if (key.name === "up" || key.name === "down") {
      const row = files[current + (key.name === "up" ? -1 : 1)]
      if (row) select(row.path)
    } else if (key.name === "r") refresh()
    else return
    key.preventDefault()
  })

  return <box width={width} flexShrink={0} height="100%" backgroundColor={colors.panel}
    paddingTop={compact ? 0 : 1} overflow="hidden"
    onMouseDown={event => { if (event.button === MouseButton.LEFT) onFocus?.() }}>
    <box height={compact ? 1 : 2} flexDirection="row" paddingX={inset} gap={1}>
      <text fg={colors.text} flexShrink={0}><span fg={colors.accent}>{focused ? "▸" : "■"}</span> <b>{pending ? "pending changes" : "changes"}</b></text>
      <text fg={colors.secondary} flexGrow={1} minWidth={0} textAlign="right" wrapMode="none" truncate>{focused ? branch : sessionHeading(branch)}</text>
      <text fg={colors.secondary} flexShrink={0}>{branch && "· "}{files.length} {files.length === 1 ? "file" : "files"}</text>
    </box>
    {file && !compact && <text height={1} paddingX={inset} truncate wrapMode="none" fg={colors.secondary}>
      <span fg={ink.green}>+{additions}</span>  <span fg={ink.red}>-{deletions}</span>  {chat.changes?.truncated
        ? "Preview limited" : pending ? "saved for review"
        : files.some(f => f.text.startsWith("Merged\n")) ? "including merged edits" : "since the last commit"}
    </text>}
    {files.slice(first, first + count).map((row, i) => {
      const active = i + first === current
      const path = visibleText(row.path).replace(/[\t\n]/g, " ")
      const color = row.status === "A" ? ink.green : row.status === "D" ? ink.red : colors.accent
      return <box key={row.path} height={1} flexDirection="row" paddingX={inset} gap={1}
        backgroundColor={active ? (focused ? colors.focused : colors.selected) : colors.panel}
        onMouseDown={event => { if (event.button === MouseButton.LEFT) select(row.path) }}>
        <text flexShrink={0} fg={color}>{active ? (focused ? "▸" : "▪") : " "} {row.status ?? "?"}</text>
        <text flexGrow={1} minWidth={0} truncate wrapMode="none" fg={active ? colors.text : ink.body}>
          {active ? <b>{path}</b> : path}
        </text>
        {row.additions !== undefined && <text flexShrink={0} fg={ink.body}>+{row.additions} -{row.deletions}</text>}
      </box>
    })}
    {unavailable ? <text paddingX={inset} fg={colors.accent}>Changes unavailable</text> :
      !file && <text paddingX={inset} fg={colors.muted}>{pending ? "No preview available" : chat.changes ? "No local changes" : "Reading changes…"}</text>}
    {file && <>
      {!compact && <text height={1} paddingX={inset} fg={colors.edge}>{"─".repeat(width - inset * 2)}</text>}
      <box height={1} flexDirection="row" paddingX={inset} gap={1}>
        <text flexGrow={1} minWidth={0} fg={colors.text} truncate wrapMode="none">
          {visibleText(file.path).replace(/[\t\n]/g, " ")}
        </text>
        <text fg={file.owned ? ink.green : colors.secondary} flexShrink={0}>
          {pending ? "Not applied" : file.owned ? "Verified session edit" : "Checkout · unverified"}
        </text>
      </box>
      <Diff key={file.path} file={file} focused={focused} width={width} height={previewHeight} />
    </>}
    {!file && <box flexGrow={1} />}
    {focused && <text paddingX={inset} fg={ink.body} flexShrink={0} height={footerRows}>
      {width >= 53 ? "↑↓ file · PgUp/PgDn diff · r refresh · Esc chat" : "↑↓ file · PgUp/PgDn diff\nr refresh · Esc chat"}
    </text>}
  </box>
}
