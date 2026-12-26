import { basename } from "node:path"
import { useEffect, useState } from "react"
import { contextMeter } from "./context"
import { Brand } from "./brand"
import { colors, sessionHeading, visibleText } from "./display"
import { BoxLoader } from "./loader"
import type { Agent, ContextUsage, ExecutionMode, Phase, SandboxStatus } from "./protocol"

export type WorkerStatus = Phase | "starting" | "disconnected"
export type SessionClock = { start: number; end?: number }

interface HeaderProps {
  width: number
  rows: number
  inset: number
  workspace: string
  context: ContextUsage | null
  mode: ExecutionMode | null
  sandbox: SandboxStatus
  grant: boolean
  transcriptFocused: boolean
  agentsFocused: boolean
  agents: Agent[]
  status: WorkerStatus
  stage?: { label: string; startedAt: number }
  clock: SessionClock
}

const isolation: Record<SandboxStatus, [string, string]> = {
  pending: ["Sandbox pending", colors.muted],
  checking: ["Checking sandbox", colors.muted],
  verified: ["✓ Sandbox verified", colors.success],
  blocked: ["! Commands blocked", colors.error],
}

const phases: Record<WorkerStatus, [string, string]> = {
  starting: ["Starting worker", colors.muted],
  disconnected: ["Disconnected", colors.error],
  idle: ["Ready", colors.muted],
  model: ["Model running", colors.thinking],
  tool: ["Running tool", colors.running],
  approval: ["Approval needed", colors.attention],
}

function duration(ms: number, hours = true) {
  const seconds = Math.max(0, Math.floor(ms / 1000))
  const parts = [Math.floor(seconds / 60) % 60, seconds % 60]
  if (hours || seconds >= 3600) parts.unshift(Math.floor(seconds / 3600))
  return parts.map((part) => String(part).padStart(2, "0")).join(":")
}

function PhaseLine({ status, stage, now, width }: Pick<HeaderProps, "status" | "stage" | "width"> & { now: number }) {
  const [label, color] = phases[status]
  const busy = status === "model" || status === "tool"
  const name = busy && stage ? visibleText(stage.label).replace(/[\n\t]/g, " ") : label
  return (
    <box flexDirection="row" gap={1} flexGrow={1} flexShrink={1} minWidth={0}>
      {busy ? <BoxLoader color={color} /> : <text fg={color}>{status === "approval" ? "!" : status === "disconnected" ? "×" : "·"}</text>}
      <text fg={color} truncate wrapMode="none">{width < 44 && stage ? name.replace(/^Running /, "") : name}</text>
      {busy && stage && <text fg={colors.text} flexShrink={0}>{duration(now - stage.startedAt, false)}</text>}
    </box>
  )
}

function AgentCounts({ agents, focused, width }: { agents: Agent[]; focused: boolean; width: number }) {
  const labels = [
    ["failed", "×", colors.error], ["blocked", "!", colors.attention],
    ["running", "●", colors.running], ["waiting", "◌", colors.attention], ["queued", "·", colors.muted],
    ["completed", "✓", colors.success], ["cancelled", "–", colors.muted],
  ] as const
  const items = []
  let remaining = width - (focused ? 10 : 0)
  for (const [state, symbol, color] of labels) {
    const count = agents.filter(agent => agent.status === state).length
    if (!count) continue
    const label = state === "completed" ? "done" : state === "running" ? "active" : state
    const text = symbol + " " + count + " " + label
    if (text.length > remaining) break
    items.push(<text key={state} fg={color}>{text}</text>)
    remaining -= text.length + 2
  }
  return (
    <box flexDirection="row" gap={2} flexShrink={0}>
      {focused && <text fg={colors.accent}>▸ Agents</text>}
      {items}
    </box>
  )
}

export function SessionHeader(props: HeaderProps) {
  const { width, rows, inset, workspace, context, mode, sandbox, grant, transcriptFocused,
    agentsFocused, agents, status, stage, clock } = props
  const [, tick] = useState(0)
  useEffect(() => {
    if (clock.end !== undefined) return
    const timer = setInterval(() => tick((value) => value + 1), 1000)
    return () => clearInterval(timer)
  }, [clock.end])
  const now = clock.end ?? performance.now()
  const elapsedMs = now - clock.start
  const running = agents.filter((agent) => agent.status === "running").length
  const folder = sessionHeading(visibleText(basename(workspace) || workspace)).replace(/[\n\t]/g, " ")
  const model = context && (visibleText(context.model).replace(/[\n\t]/g, " ").trim() || "Unknown model")
  const backend = mode === "microvm" ? "MicroVM" : mode === "local" ? "Local" : ""
  const [label, color] = isolation[sandbox]
  const tightGrant = rows === 2 && grant && width < 46
  const protection = tightGrant ? `SBX ${sandbox}`
    : rows === 3 && width < 36 ? label.replace(/^[✓!] /, "") : label
  const safety = <>
    {!!backend && !tightGrant && <text fg={colors.text} flexShrink={0}>{backend}</text>}
    {status !== "disconnected" && <text fg={color} flexShrink={0}>{protection}</text>}
  </>
  const focus = transcriptFocused && <text fg={colors.accent} flexShrink={0}>▸ Transcript</text>
  const warning = grant && <text fg={colors.attention} flexShrink={0}>Approve all active</text>
  const blocked = sandbox === "blocked" && status === "idle"
  const phase = !blocked && <PhaseLine status={status} stage={stage} now={now} width={width} />

  if (width >= 68 && rows === 3) {
    // Leave the transcript the full width. Give safety and the active task
    // priority over the model name and the detailed context meter.
    const available = width - inset * 2
    const meter = context ? contextMeter(context, available - (agents.length ? 49 : 24)) : ""
    const phaseWidth = stage ? 24 : phases[status][0].length + 4
    const countWidth = available - phaseWidth - (meter ? meter.length + 2 : 0)
    return (
      <box height={rows} flexShrink={0} paddingX={inset}>
        <box height={1} flexDirection="row" gap={2}>
          <Brand />
          {focus}
          <text fg={colors.text} truncate wrapMode="none" flexGrow={1} minWidth={0}><b>{folder}</b></text>
          {model && !grant && !transcriptFocused && <text fg={colors.muted} maxWidth="25%" truncate wrapMode="none">{model}</text>}
          {safety}
          {warning}
          {(!grant || width >= 88) && <text fg={colors.muted} flexShrink={0}>◷ {duration(elapsedMs)}</text>}
        </box>
        <box height={1} flexDirection="row" gap={2}>
          {phase}
          {(agentsFocused || agents.length > 0) && <AgentCounts agents={agents} focused={agentsFocused} width={countWidth} />}
          {meter && <text fg={colors.muted} flexShrink={0}>{meter}</text>}
        </box>
        <text height={1} fg={colors.edge}>{"─".repeat(width - inset * 2)}</text>
      </box>
    )
  }

  const available = width - 2 * inset - 2 - backend.length - protection.length
  const meter = context ? contextMeter(context, rows === 4 ? width - 2 * inset : available) : "Context —"
  const percent = context?.input_limit
    ? `${context.estimated ? "~" : ""}${Math.floor(context.used * 1000 / context.input_limit) / 10}%`
    : context ? "?" : "—"
  return (
    <box height={rows} flexDirection="column" flexShrink={0} paddingX={inset}>
      {rows > 2 && <box height={1} flexDirection="row" gap={1}>
        {focus}
        <text fg={colors.text} flexGrow={1} minWidth={0} truncate wrapMode="none"><b>{folder}</b></text>
        {warning}
        {width >= 48 && model && !grant && <text fg={colors.muted} flexShrink={0} maxWidth="30%" truncate wrapMode="none">{model}</text>}
        {(!grant || !transcriptFocused || width >= 48) && <text fg={colors.muted} flexShrink={0}>◷ {duration(elapsedMs)}</text>}
      </box>}
      <box height={1} flexDirection="row" gap={1}>
        {safety}
        {rows === 2 && warning}
        {rows === 3 && !blocked && <text fg={colors.muted} flexGrow={1} truncate wrapMode="none"
          textAlign={width >= 56 ? "right" : "left"}>{meter.length <= available ? meter : percent}</text>}
      </box>
      {rows === 4 && <text height={1} fg={colors.muted} truncate wrapMode="none">{meter}</text>}
      <box height={1} flexDirection="row" gap={1}>
        {rows === 2 && focus}
        {rows === 3 && blocked && <text fg={colors.muted} flexGrow={1} truncate wrapMode="none">{meter}</text>}
        {phase}
        {agentsFocused
          ? <text fg={colors.accent} flexShrink={0}>▸ Agents</text>
          : agents.length > 0 && <text fg={running ? colors.success : colors.muted} flexShrink={0}>{running} active</text>}
      </box>
    </box>
  )
}
