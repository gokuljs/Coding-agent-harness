import { basename } from "node:path"
import { useEffect, useState } from "react"
import type { ActivityHistory } from "./activity"
import { contextMeter } from "./context"
import { colors, sessionHeading, visibleText } from "./display"
import { SessionMetrics } from "./metrics"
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
  history: ActivityHistory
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

function Spinner({ color }: { color: string }) {
  const frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
  const [frame, setFrame] = useState(0)
  const reduce = process.env.CIPHER_REDUCED_MOTION === "1"
  useEffect(() => {
    if (reduce) return
    const timer = setInterval(() => setFrame((index) => (index + 1) % frames.length), 100)
    return () => clearInterval(timer)
  }, [reduce])
  return <text fg={color} flexShrink={0}>{reduce ? "›" : frames[frame]}</text>
}

function PhaseLine({ status, stage, now, width }: Pick<HeaderProps, "status" | "stage" | "width"> & { now: number }) {
  const [label, color] = phases[status]
  const busy = status === "model" || status === "tool"
  const name = busy && stage ? visibleText(stage.label).replace(/[\n\t]/g, " ") : label
  return (
    <box flexDirection="row" gap={1} flexGrow={1} flexShrink={1} minWidth={0}>
      {busy ? <Spinner color={color} /> : <text fg={color}>{status === "approval" ? "!" : status === "disconnected" ? "×" : "·"}</text>}
      <text fg={color} truncate wrapMode="none">{width < 44 && stage ? name.replace(/^Running /, "") : name}</text>
      {busy && stage && <text fg={colors.text} flexShrink={0}>{duration(now - stage.startedAt, false)}</text>}
    </box>
  )
}

function AgentCounts({ agents, focused }: { agents: Agent[]; focused: boolean }) {
  const labels = [
    ["failed", "×", colors.error], ["blocked", "!", colors.attention],
    ["waiting", "◌", colors.attention], ["queued", "·", colors.muted],
    ["completed", "✓", colors.success], ["cancelled", "–", colors.muted],
  ] as const
  return (
    <box flexDirection="row" gap={2} flexShrink={1} maxWidth="65%">
      {focused && <text fg={colors.accent} flexShrink={0}>▸ Agents</text>}
      {labels.map(([state, symbol, color]) => {
        const count = agents.filter((agent) => agent.status === state).length
        return count ? <text key={state} fg={color} wrapMode="none" truncate>
          {symbol} {count} {state === "completed" ? "done" : state}
        </text> : null
      })}
    </box>
  )
}

export function SessionHeader(props: HeaderProps) {
  const { width, rows, inset, workspace, context, mode, sandbox, grant, transcriptFocused,
    agentsFocused, agents, status, stage, clock, history } = props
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
  const phase = <PhaseLine status={status} stage={stage} now={now} width={width} />

  if (rows === 7) return (
    <box height={rows} flexDirection="column" flexShrink={0}>
      <box height={1} flexDirection="row" gap={2} paddingX={2}>
        <text fg={colors.thinking} flexShrink={0}><b>◈ cipher</b></text>
        {focus}
        <text fg={colors.text} truncate wrapMode="none" flexGrow={1}><b>{folder}</b></text>
        {model && !grant && <text fg={colors.muted} maxWidth="25%" truncate wrapMode="none">{model}</text>}
        {safety}
        {warning}
      </box>
      <SessionMetrics width={width} elapsedMs={elapsedMs} context={context} running={running}
        queued={agents.filter((agent) => agent.status === "queued").length}
        waiting={agents.filter((agent) => agent.status === "waiting").length}
        history={history.snapshot(now)} />
      <box height={1} flexDirection="row" gap={2} paddingX={2}>
        {phase}
        <AgentCounts agents={agents} focused={agentsFocused} />
      </box>
    </box>
  )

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
        {rows === 3 && <text fg={colors.muted} flexGrow={1} truncate wrapMode="none">{meter.length <= available ? meter : percent}</text>}
      </box>
      {rows === 4 && <text height={1} fg={colors.muted} truncate wrapMode="none">{meter}</text>}
      <box height={1} flexDirection="row" gap={1}>
        {rows === 2 && focus}
        {phase}
        {agentsFocused
          ? <text fg={colors.accent} flexShrink={0}>▸ Agents</text>
          : <text fg={running ? colors.success : colors.muted} flexShrink={0}>{running} active</text>}
      </box>
    </box>
  )
}
