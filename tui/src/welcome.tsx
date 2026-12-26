import { memo, useEffect, useState } from "react"
import { homedir } from "node:os"
import { landingFrame, sunset } from "./sunset"
import { Brand, brandWidth } from "./brand"
import { colors, visibleText } from "./display"

interface ArtProps {
  width: number
  height: number
  chatKey: number
  active: boolean
}

export const WelcomeArt = memo(function WelcomeArt({ width, height, chatKey, active }: ArtProps) {
  const [frame, setFrame] = useState(() => process.env.CIPHER_REDUCED_MOTION === "1" ? landingFrame : 0)
  const art = sunset(width, height, chatKey, frame)
  const playing = active && !!art && frame < landingFrame
  useEffect(() => {
    if (!playing) return
    const timer = setInterval(() => setFrame(n => n + 1), 80)
    return () => clearInterval(timer)
  }, [playing])
  return <box flexGrow={1} minHeight={0} alignItems="center" justifyContent={art ? "flex-start" : "center"} overflow="hidden">
    {art && <text {...art} selectable={false} wrapMode="none" />}
    {(!art || art.height < height) && <text fg={colors.thinking} height={1} wrapMode="none">
      <b>{width >= 20 ? "*  C I P H E R  *" : "CIPHER"}</b>
    </text>}
  </box>
})

export function Identity({ workspace, provider, model, width }: {
  workspace: string; provider: string; model: string; width: number
}) {
  const home = homedir()
  const path = visibleText(workspace.startsWith(home + "/") ? "~" + workspace.slice(home.length) : workspace)
    .replace(/[\n\t]/g, " ")
  const padding = width > 48 ? 3 : 1
  const full = visibleText(provider + " · " + model).replace(/[\n\t]/g, " ")
  const branded = width >= 68
  const available = width - 2 * padding - (branded ? brandWidth + 2 : 0)
  const maxLabel = Math.floor(available * 0.55)
  const label = Bun.stringWidth(full) <= maxLabel ? full : visibleText(model).replace(/[\n\t]/g, " ")
  const space = available - 2 - Math.min(maxLabel, Bun.stringWidth(label))
  let tail = path
  if (Bun.stringWidth(path) > space) {
    tail = ""
    for (const char of Array.from(path).reverse()) {
      if (Bun.stringWidth(char + tail) >= space) break
      tail = char + tail
    }
    tail = "…" + tail
  }
  return <box flexDirection="row" flexShrink={0} height={1} paddingX={padding} gap={2}>
    {branded && <Brand />}
    <text fg={colors.text} maxWidth={maxLabel} truncate wrapMode="none">{label}</text>
    <text fg={colors.secondary} textAlign="right" flexGrow={1} truncate wrapMode="none">
      {tail}
    </text>
  </box>
}

export function WelcomeFooter({ width, mode, hint }: {
  width: number; mode: string; hint?: string
}) {
  const padding = width > 48 ? 3 : 1
  const shortcuts = hint ?? (width >= 58 ? "Ctrl+N new  Ctrl+B chats  Ctrl+G changes" :
    width >= 42 ? "^N new  ^B chats  ^G changes" : "^N new  ^B chats  ^G diff")
  return <box height={1} flexShrink={0} paddingX={padding} flexDirection="row" gap={2}>
    {width - 2 * padding >= shortcuts.length + mode.length + 2 &&
      <text fg={colors.muted} flexGrow={1}><b>{mode}</b></text>}
    <text fg={colors.muted} flexShrink={0} wrapMode="none">
      {hint ?? shortcuts.split("  ").map((item, index) => {
        const [key, action] = item.split(" ")
        return <span key={key}>{index ? "  " : ""}<span fg={colors.paper}><b>{key}</b></span> {action}</span>
      })}
    </text>
  </box>
}
