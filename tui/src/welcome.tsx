import { memo, useEffect, useState } from "react"
import { homedir } from "node:os"
import { cubeArt, landingFrame } from "./cubes"
import { colors, visibleText } from "./display"

// Draw the title in whole character cells so it also works with extra line spacing.
const wordmark = [
  "┏━━━━╸  ━━┳━━  ┏━━━━┓  ╻    ╻  ┏━━━━╸  ┏━━━━┓",
  "┃         ┃    ┃    ┃  ┃    ┃  ┃       ┃    ┃",
  "┃         ┃    ┣━━━━┛  ┣━━━━┫  ┣━━━╸   ┣━━┳━┛",
  "┃         ┃    ┃       ┃    ┃  ┃       ┃  ┗━┓",
  "┗━━━━╸  ━━┻━━  ╹       ╹    ╹  ┗━━━━╸  ╹    ╹",
]

interface ArtProps {
  width: number
  height: number
  chatKey: number
  active: boolean
}

export const WelcomeArt = memo(function WelcomeArt({ width, height, chatKey, active }: ArtProps) {
  const large = width >= wordmark[0].length + 6 && height >= 20
  const [frame, setFrame] = useState(() => process.env.CIPHER_REDUCED_MOTION === "1" ? landingFrame : 0)
  const space = height - (large ? wordmark.length : 1) - 1
  const art = cubeArt(width - 2, space - 1, chatKey, frame)
  const top = art ? Math.min(2, Math.ceil((space - art.height) / 2)) : 0
  const playing = active && !!art && frame < landingFrame
  useEffect(() => {
    if (!playing) return
    const timer = setInterval(() => setFrame(n => n + 1), 80)
    return () => clearInterval(timer)
  }, [playing])
  return <box flexGrow={1} minHeight={0} alignItems="center" justifyContent={art ? "flex-start" : "center"}
    paddingTop={top} overflow="hidden">
    {art && <text {...art} marginBottom={1} selectable={false} wrapMode="none" />}
    {large ? <box flexDirection="row" gap={2} alignItems="flex-end" height={wordmark.length}>
      <text fg={colors.text} selectable={false} wrapMode="none">{wordmark.join("\n")}</text>
      <text fg={colors.accent} selectable={false}>━━</text>
    </box> : <text fg={colors.text}><b>C I P H E R</b><span fg={colors.accent}> _</span></text>}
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
  const maxLabel = Math.floor((width - 2 * padding) * 0.55)
  const label = Bun.stringWidth(full) <= maxLabel ? full : visibleText(model).replace(/[\n\t]/g, " ")
  const space = width - 2 * padding - 2 - Math.min(maxLabel, Bun.stringWidth(label))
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
    <text fg={colors.muted} maxWidth={maxLabel} truncate wrapMode="none">{label}</text>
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
      <text fg={colors.secondary} flexGrow={1}>{mode}</text>}
    <text fg={colors.secondary} flexShrink={0} wrapMode="none">{shortcuts}</text>
  </box>
}
