import type { KeyEvent } from "@opentui/core"
import { useKeyboard, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef, useState } from "react"
import { colors, visibleText } from "./display"
import type { Chat } from "./sessions"
import type { SetupRequest } from "./setup-request"
import { errorText } from "./worker"

export function plainYes(key: KeyEvent) {
  return key.name === "y" && !key.ctrl && !key.meta && !key.shift && !key.option &&
    !key.super && !key.hyper && !key.capsLock && !key.repeated
}

export function ResetDialog({ chats, request, cancel, confirm }: {
  chats: Chat[]; request: SetupRequest; cancel: () => void; confirm: () => void
}) {
  const { height } = useTerminalDimensions()
  const [preview, setPreview] = useState<{ warning?: string; error?: string }>()
  const done = useRef(false)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setPreview(undefined)
    void request({ action: "reset_preview" }, signal).then(state => {
      if (!signal.aborted) setPreview({ warning: state.resetWarning })
    }, error => {
      if (!signal.aborted) setPreview({ error: errorText(error) || "Could not read local data." })
    })
    return () => controller.abort()
  }, [request])

  useKeyboard(key => {
    if (["up", "down", "pageup", "pagedown"].includes(key.name)) return
    key.preventDefault()
    if (done.current) return
    if (plainYes(key) && preview && !preview.error) {
      done.current = true
      confirm()
    } else if (["escape", "f3", "n", "return", "enter"].includes(key.name) || (key.ctrl && key.name === "c")) {
      done.current = true
      cancel()
    }
  })

  const risks = [
    chats.some(c => c.status !== "idle" && c.status !== "disconnected" && !c.approval) && "running tasks",
    chats.some(c => c.approval) && "pending approvals",
    chats.some(c => c.review || c.changes?.pending) && "unapplied patches",
    chats.some(c => c.pending) && "memory suggestions",
    chats.some(c => c.merge && c.merge !== "integrated") && "pending merges",
  ].filter(Boolean).join(" · ")
  const compact = height < 20
  return <box flexGrow={1} flexDirection="column" paddingX={compact ? 1 : 2} paddingY={compact ? 0 : 1} gap={compact ? 0 : 1}>
    <text fg={colors.attention} flexShrink={0}><b>Reset Cipher across all projects?</b></text>
    <scrollbox flexGrow={1} minHeight={0} focused>
      <text fg={colors.text}>Stops all open chats and discards drafts and queued prompts.</text>
      {risks && <text fg={colors.attention}>Open chats · {risks}</text>}
      {!preview && <text fg={colors.muted}>Checking saved work…</text>}
      {preview && !preview.error && <text fg={colors.text}>{preview.warning ? visibleText(preview.warning) :
        "Deletes saved chats, unapplied patches, credentials and settings. Keeps project files, .env and AWS resources."}</text>}
      {preview?.error && <text fg={colors.error}>{visibleText(preview.error)} Cancel and retry /reset.</text>}
    </scrollbox>
    <text fg={colors.accent} flexShrink={0}>Enter or Esc cancel{preview && !preview.error ? "    y reset" : ""}</text>
  </box>
}
