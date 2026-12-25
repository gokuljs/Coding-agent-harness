import type { ScrollBoxRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useEffect, useRef, useState } from "react"
import { colors, visibleText } from "./display"
import type { Chat } from "./sessions"

export function Changes({ chat, width, height, focused }: {
  chat: Chat; width: number; height: number; focused: boolean
}) {
  const [selected, select] = useState(0)
  const [failed, setFailed] = useState(false)
  const preview = useRef<ScrollBoxRenderable>(null)
  const files = chat.changes?.files ?? []
  const current = Math.min(selected, Math.max(0, files.length - 1))
  const file = files[current]
  const count = Math.max(1, Math.min(8, Math.floor(height / 4)))
  const first = Math.max(0, Math.min(current - Math.floor(count / 2), files.length - count))

  function refresh() {
    setFailed(false)
    void chat.worker?.send({ type: "changes" }).catch(() => setFailed(true))
  }

  useEffect(refresh, [chat.worker, chat.status, chat.merged])
  useKeyboard(key => {
    if (!focused) return
    if (key.name === "up" || key.name === "down") {
      select(Math.max(0, Math.min(current + (key.name === "up" ? -1 : 1), files.length - 1)))
    } else if (key.name === "pageup" || key.name === "pagedown") {
      preview.current?.scrollBy(key.name === "pageup" ? -0.75 : 0.75, "viewport")
    } else if (key.name === "r") refresh()
    else return
    key.preventDefault()
  })

  return <box width={width} flexShrink={0} height="100%" flexDirection="column" paddingX={1}
    border={["left"]} borderColor={focused ? colors.accent : colors.edge}>
    <text height={2} fg={focused ? colors.accent : colors.text}>
      <b>{focused ? "▸ Changes" : "Changes"}</b>{files.length ? `  ${current + 1}/${files.length}` : ""}
    </text>
    {files.slice(first, first + count).map((row, i) => <text key={row.path} height={1} truncate wrapMode="none"
      fg={i + first === current ? colors.accent : colors.muted}>
      {i + first === current ? "› " : "  "}{visibleText(row.path)}
    </text>)}
    {chat.changes?.truncated && <text fg={colors.attention}>Preview limited</text>}
    {failed || chat.status === "disconnected" || chat.changes?.error
      ? <text fg={colors.attention}>Changes unavailable</text>
      : !file && <text fg={colors.muted}>{chat.changes ? "No local changes" : "Reading changes…"}</text>}
    {file && <text marginTop={1} fg={file.owned ? colors.success : colors.muted}>
      {file.owned ? "Verified session edit" : "Checkout · unverified"}
    </text>}
    <scrollbox key={file?.path ?? ""} ref={preview} minHeight={1} flexGrow={1} verticalScrollbarOptions={{ visible: false }}>
      {file && <text wrapMode="char" fg={colors.text}>{visibleText(file.text).split("\n").map((line, i) =>
        <span key={i} fg={line.startsWith("+") ? colors.success : line.startsWith("-") ? colors.error
          : line.startsWith("@@") ? colors.thinking : colors.text}>{line}{"\n"}</span>)}</text>}
    </scrollbox>
    {focused && <text fg={colors.muted}>↑↓ file · PgUp/PgDn diff{"\n"}r refresh · Esc chat</text>}
  </box>
}
