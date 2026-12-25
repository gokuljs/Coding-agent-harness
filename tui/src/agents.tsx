import type { ScrollBoxRenderable } from "@opentui/core"
import { useKeyboard, useTerminalDimensions } from "@opentui/react"
import { useRef } from "react"
import { colors, visibleText } from "./display"
import { BoxLoader } from "./loader"
import type { Agent, SessionUsage } from "./protocol"

export function updateAgent(agents: Agent[], event: Agent) {
  if (agents[0]?.prompt_id !== event.prompt_id) return [event]
  const index = agents.findIndex((agent) => agent.id === event.id)
  if (index < 0) return [...agents, event]
  return agents.with(index, event)
}

// Keep problems and unfinished work above completed tasks in the limited space.
const railStates: Record<Agent["status"], [string | null, string, string]> = {
  failed: ["×", "failed", colors.error],
  blocked: ["!", "blocked", colors.attention],
  running: [null, "working", colors.running],
  waiting: ["◌", "waiting", colors.attention],
  queued: ["·", "queued", colors.muted],
  completed: ["✓", "done", colors.success],
  cancelled: ["–", "cancelled", colors.muted],
}

function singleLine(value: string) {
  return visibleText(value).replace(/[\n\t]+/g, " ")
}

export function AgentRail({ agents, focused, rows }: { agents: Agent[]; focused: boolean; rows: number }) {
  const ordered = Object.keys(railStates).flatMap((state) => agents.filter((agent) => agent.status === state))
  const shown = ordered.slice(0, Math.max(0, Math.floor((rows - 2) / 2)))
  const hidden = agents.length - shown.length
  return (
    <box width={36} flexShrink={0} flexDirection="column" border={["left"]}
      borderColor={focused ? colors.accent : colors.edge} paddingLeft={1} paddingRight={2} paddingTop={rows % 2}>
      <box height={2} border={["bottom"]} borderColor={colors.edge} flexDirection="row" justifyContent="space-between">
        <text fg={focused ? colors.accent : colors.text}>{focused ? "▸ Subagents" : "Subagents"}</text>
        {hidden > 0 && <text fg={colors.muted}>+{hidden} more</text>}
        <text fg={colors.muted}>/agents</text>
      </box>
      {!agents.length && <text fg={colors.muted}>No agents for this prompt.</text>}
      {shown.map((agent) => {
        const [symbol, label, color] = railStates[agent.status]
        return (
          <box key={agent.id} flexDirection="column" height={2}>
            <box flexDirection="row" gap={2} height={1}>
              {symbol === null ? <BoxLoader color={color} /> : <text fg={color} flexShrink={0}>{symbol}</text>}
              <text fg={colors.text} flexGrow={1} truncate wrapMode="none">{singleLine(agent.role)}</text>
              <text fg={color} flexShrink={0}>{label}</text>
            </box>
            <text paddingLeft={3} fg={colors.muted} truncate wrapMode="none">
              {singleLine(agent.detail.trim() || agent.assignment)}
            </text>
          </box>
        )
      })}
    </box>
  )
}

const priority = ["failed", "blocked", "running", "waiting", "queued", "completed", "cancelled"] as const

export function AgentSummary({ agents, focused, position }: { agents: Agent[]; focused: boolean; position?: number }) {
  const { width } = useTerminalDimensions()
  const counts = priority.map((state) => {
    const count = agents.filter((agent) => agent.status === state).length
    return count ? `${count} ${state}` : ""
  }).filter(Boolean)
  const problem = agents.some((agent) => agent.status === "failed" || agent.status === "blocked")
  let line = focused ? "▸ Agents" : "Agents"
  if (position) line += ` ${position}/${agents.length}`
  for (const [index, label] of counts.entries()) {
    const next = `${line} · ${label}`
    if (next.length + (index < counts.length - 1 ? 2 : 0) > width - 2) {
      line += " …"
      break
    }
    line = next
  }
  return (
    <text paddingX={1} flexShrink={0} height={1} truncate fg={focused ? colors.accent : problem ? colors.error : colors.text}>
      {line}
    </text>
  )
}

function taskTree(agents: Agent[]) {
  const children = new Map<string, Agent[]>()
  for (const agent of agents) {
    const siblings = children.get(agent.parent_id) ?? []
    siblings.push(agent)
    children.set(agent.parent_id, siblings)
  }
  const rows: { agent: Agent; depth: number }[] = []
  const seen = new Set<string>()
  function visit(agent: Agent, depth: number) {
    if (seen.has(agent.id)) return
    seen.add(agent.id)
    rows.push({ agent, depth })
    for (const child of children.get(agent.id) ?? []) visit(child, depth + 1)
  }
  for (const root of children.get("") ?? []) visit(root, 0)
  // A child may report progress before its supervisor's first event.
  for (const agent of agents) visit(agent, 0)
  return rows
}

function price(amount: number | null) {
  if (amount === null) return "unknown"
  if (amount > 0 && amount < 0.000001) return "<$0.000001"
  return `$${Number(amount.toFixed(6))}`
}

export function usageDetails(usage: SessionUsage) {
  const estimated = usage.models?.some((m) => m.source === "estimate")
  return [
    usage.partial ? "Older session · partial breakdown" : `${usage.input_tokens ?? "?"} in · ${usage.output_tokens ?? "?"} out`,
    `${usage.tokens} tokens · ${usage.completed_agents ?? "?"} subagents completed`,
    `API ${price(usage.model_cost)}${estimated ? " estimated" : ""} · Infrastructure ${price(usage.infrastructure_cost)}${usage.infrastructure_cost ? " estimated" : ""}`,
    ...(usage.models ?? []).map((m) => `${m.provider}/${m.model} · ${price(m.cost)}${m.source === "estimate" ? " estimated" : ""}`),
  ].join("\n")
}

function usageLine({ elapsed_ms, tokens }: Agent | SessionUsage) {
  const duration = elapsed_ms < 1000 ? `${elapsed_ms}ms` : `${(elapsed_ms / 1000).toFixed(1)}s`
  return `${duration} · ${tokens.toLocaleString("en-US")} tokens`
}

function details(agent: Agent) {
  const active = ["queued", "running", "waiting"].includes(agent.status)
  return visibleText([
    agent.assignment,
    agent.detail,
    `${usageLine(agent)} · Model ${price(agent.cost)}`,
    [
      agent.retries && `${agent.retries} ${agent.retries === 1 ? "retry" : "retries"}`,
      agent.repairs && `${agent.repairs} ${agent.repairs === 1 ? "repair" : "repairs"}`,
    ].filter(Boolean).join(" · "),
    active && `/steer @${agent.id} <instruction>`,
    agent.parent_id && `Assigned by @${agent.parent_id}`,
    agent.checks.length > 0 && `Checks\n${agent.checks.join("\n")}`,
    agent.files.length > 0 && `Files\n${agent.files.join("\n")}`,
  ].filter(Boolean).join("\n"))
}

interface InspectorProps {
  agents: Agent[]
  usage: SessionUsage | null
  selected: string | null
  select: (id: string) => void
}

export function AgentInspector({ agents, usage, selected, select }: InspectorProps) {
  const { height } = useTerminalDimensions()
  const detail = useRef<ScrollBoxRenderable>(null)
  const rows = taskTree(agents)
  const index = Math.max(0, rows.findIndex(({ agent }) => agent.id === (selected ?? agents[0]?.id)))
  const current = rows[index]?.agent
  const count = Math.max(1, Math.floor((height - 9) / 2))
  const first = Math.max(0, Math.min(index - Math.floor(count / 2), rows.length - count))

  useKeyboard((key) => {
    if (key.name === "pageup" || key.name === "pagedown") {
      key.preventDefault()
      detail.current?.scrollBy(key.name === "pageup" ? -1 : 1, "viewport")
    }
    if (key.name === "up" || key.name === "down") {
      key.preventDefault()
      const next = rows[index + (key.name === "up" ? -1 : 1)]
      if (next) select(next.agent.id)
    }
  })

  return (
    <box flexDirection="column" flexGrow={1} minHeight={1}>
      <AgentSummary agents={agents} focused position={rows.length > count ? index + 1 : undefined} />
      {usage && (
        <box flexDirection="column" paddingX={1} flexShrink={0}>
          <text fg={colors.muted} truncate>Session · {usageLine(usage)}</text>
          <text fg={colors.muted} truncate>Model {price(usage.model_cost)} · Infrastructure {price(usage.infrastructure_cost)}</text>
        </box>
      )}
      {!current && <text paddingX={1} fg={colors.text}>No agents for this prompt.</text>}
      {rows.slice(first, first + count).map(({ agent, depth }) => (
        <text key={agent.id} paddingX={1} height={1} flexShrink={0} truncate
          fg={agent === current ? colors.accent : colors.text}
        >
          {agent === current ? "▸ " : "  "}{depth ? "  ".repeat(depth - 1) + "↳ " : ""}
          {visibleText(agent.role)} · {agent.status} · @{visibleText(agent.id)}
        </text>
      ))}
      {current && (
        <scrollbox key={current.id} ref={detail} flexGrow={1} minHeight={1} paddingX={1}>
          <text fg={colors.text} wrapMode="word">{details(current)}</text>
        </scrollbox>
      )}
    </box>
  )
}
