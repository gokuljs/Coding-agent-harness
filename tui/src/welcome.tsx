import { memo } from "react"
import { homedir } from "node:os"
import { colors, visibleText } from "./display"

// Draw the title in whole character cells so it also works with extra line spacing.
const wordmark = [
  "╭────╴  ──┬──  ╭────╮  ╷    ╷  ╭────╴  ╭────╮",
  "│         │    │    │  │    │  │       │    │",
  "│         │    ├────╯  ├────┤  ├───╴   ├──┬─╯",
  "│         │    │       │    │  │       │  ╰─╮",
  "╰────╴  ──┴──  ╵       ╵    ╵  ╰────╴  ╵    ╵",
]

export const WelcomeArt = memo(function WelcomeArt({ width, height }: { width: number; height: number }) {
  const large = width >= wordmark[0].length + 6 && height >= 9
  return <box flexGrow={1} minHeight={0} alignItems="center" justifyContent="center" overflow="hidden">
    {large ? <box flexDirection="row" gap={2} alignItems="flex-end" height={wordmark.length}>
      <text fg={colors.text} selectable={false} wrapMode="none">{wordmark.join("\n")}</text>
      <text fg={colors.accent} selectable={false}>━━</text>
    </box> : <text fg={colors.text}><b>C I P H E R</b><span fg={colors.accent}> _</span></text>}
  </box>
})

export function Identity({ workspace, provider, width }: {
  workspace: string; provider: string; width: number
}) {
  const home = homedir()
  const path = visibleText(workspace.startsWith(home + "/") ? "~" + workspace.slice(home.length) : workspace)
    .replace(/[\n\t]/g, " ")
  const space = Math.max(1, width - 16 - provider.length)
  return <box flexDirection="row" flexShrink={0} height={1} paddingX={width > 48 ? 3 : 1} gap={2}>
    <text fg={colors.accent} flexShrink={0}><b>CIPHER</b></text>
    <text fg={colors.muted} flexShrink={0}>{visibleText(provider)}</text>
    <text fg={colors.secondary} textAlign="right" flexGrow={1} truncate wrapMode="none">
      {path.length > space ? "…" + path.slice(path.length - space + 1) : path}
    </text>
  </box>
}

export function WelcomeFooter({ width, model, mode, hint }: {
  width: number; model: string; mode: string; hint?: string
}) {
  const padding = width > 48 ? 3 : 1
  const shortcuts = hint ?? (width >= 58 ? "ctrl+n new  ctrl+b chats  ctrl+g changes" :
    width >= 42 ? "^N new  ^B chats  ^G changes" : "^N new  ^B chats  ^G diff")
  const available = width - 2 * padding - shortcuts.length - 2
  return <box height={1} flexShrink={0} paddingX={padding} flexDirection="row" gap={2}>
    {available >= 5 && <text fg={colors.muted} flexGrow={1} minWidth={0} truncate wrapMode="none">
      {visibleText(model)}{available >= model.length + mode.length + 2 && <span fg={colors.secondary}>  {mode}</span>}
    </text>}
    <text fg={colors.secondary} flexShrink={0} wrapMode="none">{shortcuts}</text>
  </box>
}
