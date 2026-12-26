import type { ScrollBoxRenderable } from "@opentui/core"
import { useEffect, useMemo, useState } from "react"
import { AgentList, agentDetails } from "./agents"
import type { ActivityHistory } from "./activity"
import { colors, visibleText } from "./display"
import { ActivityUsage, usageRows } from "./metrics"
import type { Agent, Approval, ContextUsage, SessionUsage, Verification } from "./protocol"
import type { StageEntry } from "./transcript"

export type ActivityMode = "watch" | "list" | "detail"

interface ActivityProps {
  mode: ActivityMode
  chatFocus: "composer" | "transcript" | "review" | "agents"
  width: number
  height: number
  full: boolean
  agents: Agent[]
  index: number
  approval: Approval | null
  background: number
  entries: (StageEntry | { type: "message" | "context" })[]
  history: ActivityHistory
  context: ContextUsage | null
  usage: SessionUsage | null
  verification: Verification | null
  scroll: React.RefObject<ScrollBoxRenderable | null>
}

function singleLine(value: string) {
  return visibleText(value).replace(/[\n\t]+/g, " ")
}

function RecentTool({ tool }: { tool: StageEntry }) {
  const [, tick] = useState(0)
  useEffect(() => {
    if (tool.finished) return
    const timer = setInterval(() => tick(n => n + 1), 1000)
    return () => clearInterval(timer)
  }, [tool.finished])
  const outcome = tool.finished?.outcome
  const ms = tool.finished?.duration_ms ?? performance.now() - tool.startedAt
  const duration = !tool.finished ? Math.floor(ms / 1000) + "s" : ms < 1000 ? ms + "ms" : (ms / 1000).toFixed(1) + "s"
  const [mark, color] = !outcome ? ["›", colors.running] :
    outcome === "completed" || outcome === "approved" ? ["✓", colors.success] :
    outcome === "failed" ? ["×", colors.error] : ["!", colors.attention]
  return <box height={1} flexDirection="row" gap={1}>
    <text fg={color} flexShrink={0}>{mark}</text>
    <text fg={colors.text} flexGrow={1} minWidth={0} wrapMode="none" truncate>{singleLine(tool.label.replace(/^Running /, ""))}</text>
    <text fg={colors.muted} flexShrink={0}>{duration}</text>
  </box>
}

export function ActivityPane({ mode, chatFocus, width, height, full, agents, index, approval, background,
  entries, history, context, usage, verification, scroll }: ActivityProps) {
  const inner = Math.max(1, width - 4)
  const selected = mode === "detail" ? agents[index] : undefined
  const focused = mode !== "watch"
  const expanded = height >= 32 && inner >= 30
  const compact = height < 20
  const gap = compact ? 0 : 1
  const recent = useMemo(() => {
    const tools: StageEntry[] = []
    for (let i = entries.length - 1; i >= 0 && tools.length < 6; i--) {
      const entry = entries[i]
      if (entry.type === "stage" && entry.kind === "tool") tools.push(entry)
    }
    return tools
  }, [entries])
  const showUsage = height >= 16 && (!selected || height >= 22)
  const readings = showUsage ? usageRows(context, usage, expanded) : 0
  // Keep the bottom controls pinned and the selected row in view even in a short terminal.
  const available = height - 2 - (background ? 3 : 2) - (approval ? 1 + gap : 0)
    - (readings ? readings + gap : 0) - (verification && !selected ? 1 : 0)
  const tools = !selected && recent.length ? recent.slice(0, Math.max(0, Math.min(expanded ? 6 : 3, available - (agents.length ? 4 : 1)))) : []
  const space = available - (tools.length ? tools.length + gap + 1 : 0)
  const roomy = expanded && !selected && space >= 2 * agents.length + 2
  const capacity = Math.max(1, Math.floor((space - 1 - (selected ? 6 : 0)) / (roomy ? 2 : 1)))
  const line = "─".repeat(Math.max(0, inner))
  const hint = selected ? "PgUp/PgDn scroll  Esc back" : !agents.length ? "Ctrl+B chats  Ctrl+G changes" :
    focused ? (inner < 32 ? "↑↓ move  Enter view  Esc back" : "↑↓ move  Enter inspect  Esc back") :
    chatFocus === "transcript" ? "Shift+Tab agents" :
    chatFocus === "composer" && approval ? "Tab review, then Tab agents" : "Tab agents  ·  Enter inspect"

  return <box width={width} height="100%" flexShrink={0} flexDirection="column"
    border={full ? [] : ["left"]} borderColor={focused ? colors.accent : colors.edge}
    backgroundColor={colors.panel} paddingLeft={full ? 2 : 1} paddingRight={2}>
    <box height={1} flexDirection="row" justifyContent="space-between">
      <text fg={colors.paper}><b>ACTIVITY</b></text>
      <text fg={colors.muted}>{full ? "F2 chat" : "F2 hide"}</text>
    </box>
    <text height={1} fg={colors.edge}>{line}</text>
    {approval && <text height={1} fg={colors.attention} truncate wrapMode="none" marginBottom={gap}>
      <b>! Needs review</b>  {singleLine(approval.name)}
    </text>}
    {agents.length > 0 && <AgentList agents={agents} capacity={capacity} index={index} focused={focused} roomy={roomy} />}
    {selected ? <box flexGrow={1} minHeight={1} marginTop={gap}>
      <text height={1} fg={colors.paper} truncate wrapMode="none"><b>{singleLine(selected.role)}</b> · @{singleLine(selected.id)}</text>
      <scrollbox ref={scroll} key={selected.id} flexGrow={1} minHeight={1} scrollX={false}
        verticalScrollbarOptions={{ showArrows: false, trackOptions: { backgroundColor: colors.panel, foregroundColor: colors.edge } }}>
        <text fg={colors.text} wrapMode="word">{agentDetails(selected)}</text>
      </scrollbox>
    </box> : <>
      {tools.length > 0 && <box flexShrink={0} marginTop={gap}>
        <text height={1} fg={colors.paper}><b>RECENT TOOLS</b></text>
        {tools.map(tool => <RecentTool key={tool.id} tool={tool} />)}
      </box>}
      {verification && <text height={1} fg={verification.status === "failed" ? colors.error : colors.muted} truncate wrapMode="none">
        Checks · {singleLine(verification.name)} {singleLine(verification.status)}
      </text>}
      {!agents.length && !tools.length && !approval && !verification &&
        <text fg={colors.muted}>No tools or agents yet.</text>}
      <box flexGrow={1} />
    </>}
    {!!readings && <box marginTop={gap} flexShrink={0}>
      <ActivityUsage width={inner} context={context} usage={usage} history={history} expanded={expanded} />
    </box>}
    <text height={1} fg={colors.edge}>{line}</text>
    {!!background && <text height={1} fg={colors.attention} truncate wrapMode="none">
      ! {background} other {background === 1 ? "chat" : "chats"} to review  Ctrl+B
    </text>}
    <text height={1} fg={colors.muted} truncate wrapMode="none">{hint}</text>
  </box>
}
