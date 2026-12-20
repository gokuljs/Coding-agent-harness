import { RGBA } from "@opentui/core"
import type { ReactNode } from "react"
import { agentSlots, historyBucketCount, type ActivityHistory } from "./activity"
import { colors, visibleText } from "./display"
import type { ContextUsage } from "./protocol"

interface MetricsProps {
  width: number
  elapsedMs: number
  history: ReturnType<ActivityHistory["snapshot"]>
  context: ContextUsage | null
  running: number
  queued: number
  waiting: number
}

const digits = ["75557", "26227", "71747", "71717", "55711", "74717", "74757", "71111", "75757", "75717"]
const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format
const tokens = new Intl.NumberFormat("en-US").format
const shades = {
  accent: ["#d6f2ff", colors.accent, "#569efa"],
  thinking: [colors.thinking, "#ad8bdf", "#9073bf"],
  success: [colors.success, "#5dc49e", "#49a585"],
  attention: [colors.attention, "#dda962", "#bb8c50"],
}

// Each octal digit encodes three pixels. Pair two rows in one terminal cell.
function clock(value: string) {
  return [0, 2, 4].map((row) => [...value].map((ch) => {
    if (ch === ":") return row === 0 ? "▄" : row === 4 ? "▀" : " "
    const mask = digits[Number(ch)]
    const top = Number(mask[row])
    const bottom = Number(mask[row + 1] ?? 0)
    return [4, 2, 1].map((bit) => " ▄▀█"[(top & bit ? 2 : 0) + (bottom & bit ? 1 : 0)]).join("")
  }).join(" "))
}

function graph(values: (number | null)[], width: number, ceiling: number) {
  const columns = Math.min(width, values.length)
  const rows = Array.from({ length: 3 }, () => Array<number>(width - columns).fill(0))
  for (let i = 0; i < columns; i++) {
    // Group neighboring samples by peak to preserve short bursts when shrinking.
    const start = Math.floor(i * values.length / columns)
    const end = Math.floor((i + 1) * values.length / columns)
    const peak = Math.max(-1, ...values.slice(start, end).filter((v) => v !== null))
    // A font's lower block can float above the bottom of a painted terminal cell.
    // Leave quiet intervals blank so there is no broken baseline between bursts.
    const height = peak > 0 ? Math.max(2, Math.round(24 * peak / ceiling)) : 0
    for (let row = 0; row < 3; row++) {
      const level = Math.max(0, Math.min(8, height - (2 - row) * 8))
      rows[row].push(level)
    }
  }
  return rows
}

function barLine(levels: number[], color: string, bottom: boolean) {
  const { r, g, b } = RGBA.fromHex(color)
  return levels.map((level, i) => {
    const glyph = " ▁▂▃▄▅▆▇█"[level]
    if (!level) return " "
    if (bottom && level < 8) return glyph

    // The font may leave space between rows. Paint stacked cells edge to
    // edge, shading partial caps by coverage. Keep the glyph for text copies.
    const intensity = Math.sqrt(level / 8)
    const fill = level === 8 ? color : RGBA.fromValues(r * intensity, g * intensity, b * intensity)
    return <span key={i} fg={fill} bg={fill}>{glyph}</span>
  })
}

function plot(lines: string[] | number[][], color: keyof typeof shades) {
  return lines.map((line, row) => {
    const shade = shades[color][row]
    return (
      <text key={row} height={1} fg={shade} wrapMode="none">
        {typeof line === "string" ? line : barLine(line, shade, row === 2)}
      </text>
    )
  })
}

function Reading({ label, value }: { label: string; value: string }) {
  return (
    <box height={1} flexDirection="row" justifyContent="space-between" gap={1}>
      <text fg={colors.muted} flexShrink={0}>{label}</text>
      <text fg={colors.text} truncate wrapMode="none">{value}</text>
    </box>
  )
}

function ContextTrend({ width, history, reserved }: {
  width: number; history: MetricsProps["history"]["context"]; reserved: number
}) {
  const values = history.map((entry) => entry.used)
  const low = Math.min(...values)
  const high = Math.max(...values)
  if (low >= high) {
    const reserve = tokens(reserved)
    return <Reading label="Reply reserve" value={reserve.length + 14 <= width ? reserve : compact(reserved)} />
  }
  const delta = values[values.length - 1] - values[0]
  const estimate = history[0].estimated || history[history.length - 1].estimated
  const change = (estimate ? "~" : "") + (delta > 0 ? "+" : "") + compact(delta)
  // Keep both endpoints and the same signed change when the terminal resizes.
  const cells = Math.min(values.length, width - "Trend  ".length - change.length)
  const trend = Array.from({ length: cells }, (_, i) => {
    const v = values[Math.round(i * (values.length - 1) / (cells - 1))]
    return "▁▂▃▄▅▆▇█"[Math.round((v - low) * 7 / (high - low))]
  }).join("")
  return (
    <box height={1} flexDirection="row" gap={1}>
      <text fg={colors.muted}>Trend</text>
      <text fg={colors.thinking} flexGrow={1} wrapMode="none" truncate>{trend}</text>
      <text fg={colors.text} flexShrink={0}>{change}</text>
    </box>
  )
}

function contextChart(context: ContextUsage | null, history: MetricsProps["history"]["context"], width: number) {
  const limit = context?.input_limit
  if (!context || !limit) {
    return <box height={3} justifyContent="center">
      <text fg={colors.muted}>{context ? "Input limit unknown" : "Waiting for usage"}</text>
    </box>
  }
  const readings = history.map(({ used, input_limit }) => input_limit ? Math.min(100, 100 * used / input_limit) : null)
  // Below one chart row, show capacity horizontally and changes on a local scale.
  if (readings.some((value) => value !== null && value >= 100 / 3)) return plot(graph(readings, width, 100), "thinking")
  const units = Math.min(8 * width, Math.max(context.used ? 1 : 0, Math.round(width * 8 * context.used / limit)))
  const fill = "█".repeat(Math.floor(units / 8)) + (units % 8 ? " ▏▎▍▌▋▊▉"[units % 8] : "")
  const free = Math.max(0, limit - context.used)
  const remaining = (context.estimated ? "~" : "") + (tokens(free).length + 11 <= width ? tokens(free) : compact(free))
  return (
    <box height={3} flexDirection="column">
      <text height={1} fg={colors.thinking}>{fill}<span fg={colors.edge}>{"░".repeat(width - fill.length)}</span></text>
      <Reading label="Remaining" value={remaining} />
      <ContextTrend width={width} history={history} reserved={context.reserved} />
    </box>
  )
}

interface Metric {
  width: number
  color: keyof typeof shades
  title: string
  value: string
  chart: ReactNode
  label: string
  detail?: string
  detailColor?: string
}

function Column({ width, color, title, value, chart, label, detail, detailColor }: Metric) {
  return (
    <box width={width} flexDirection="column">
      <box height={1} flexDirection="row" justifyContent="space-between">
        <text fg={colors[color]}><b>{title}</b></text>
        <text fg={colors.text}><b>{value}</b></text>
      </box>
      {chart}
      <box height={1} flexDirection="row" justifyContent="space-between">
        <text fg={colors.text} truncate>{label}</text>
        {detail && label.length + detail.length < width && <text fg={detailColor ?? colors.muted}>{detail}</text>}
      </box>
    </box>
  )
}

function AgentChart({ running, queued, waiting, width, history }: Omit<MetricsProps, "context" | "elapsedMs">) {
  const rows = graph(history.agents, width, agentSlots)
  // Use the two spare rows when the entire minute fits on the bottom row.
  if (rows[1].some(Boolean)) return plot(rows, "success")
  return (
    <box height={3} flexDirection="column">
      <box height={1} flexDirection="row" justifyContent="space-between">
        {Array.from({ length: agentSlots }, (_, i) => (
          <text key={i} fg={i < running ? colors.success : shades.success[2]}>{i < running ? "◆" : "◇"}</text>
        ))}
      </box>
      {rows[2].some(Boolean) ? <>
        <box height={1} flexDirection="row" justifyContent="space-between">
          <text fg={colors.muted}>Queued {queued}</text>
          <text fg={colors.muted}>Waiting {waiting}</text>
        </box>
        <text height={1} fg={colors.success}>{barLine(rows[2], colors.success, true)}</text>
      </> : <>
        <Reading label="Queued" value={String(queued)} />
        <Reading label="Waiting" value={String(waiting)} />
      </>}
    </box>
  )
}

function IdleTools({ last }: { last: MetricsProps["history"]["lastTool"] }) {
  if (!last) return (
    <box height={3} justifyContent="center" alignItems="center">
      <text fg={colors.muted}><span fg={colors.attention}>○</span> No calls yet</text>
    </box>
  )
  const seconds = Math.floor(last.ageMs / 1000)
  const age = seconds < 60 ? seconds + "s" : seconds < 3600 ? Math.floor(seconds / 60) + "m" : Math.floor(seconds / 3600) + "h"
  return (
    <box height={3} flexDirection="column">
      <Reading label="Session total" value={tokens(last.total)} />
      <Reading label="Last tool" value={visibleText(last.name).replace(/[\n\t]/g, " ")} />
      <Reading label="Last call" value={age + " ago"} />
    </box>
  )
}

function Divider() {
  return <text width={1} fg={colors.edge}>{"│\n│\n│\n│\n│"}</text>
}

export function SessionMetrics({ width, elapsedMs, history, context, running, queued, waiting }: MetricsProps) {
  const wide = width >= 120
  const clockWidth = wide ? 29 : 27
  const available = width - 4 - clockWidth - (wide ? 9 : 6)
  // Unlike peak usage, each call belongs to a single two-second bucket.
  // Keep the full minute visible, even at the narrowest dashboard width.
  const toolWidth = wide ? Math.max(historyBucketCount, Math.floor(available / 3)) : 0
  const contextWidth = Math.ceil(available / (wide ? 3 : 2))
  const agentWidth = available - toolWidth - contextWidth

  const seconds = Math.max(0, Math.floor(elapsedMs / 1000))
  const days = seconds >= 360000 ? Math.floor(seconds / 86400) : 0
  const time = [Math.floor(seconds / 3600) - days * 24, Math.floor(seconds / 60) % 60, seconds % 60]
    .map((n) => String(n).padStart(2, "0")).join(":")
  const started = new Date(Date.now() - elapsedMs).toTimeString().slice(0, 8)
  const calls = history.tools.reduce<number>((sum, n) => sum + (n ?? 0), 0)
  const peak = Math.max(running, ...history.agents)
  const total = tokens(calls).length <= 10 ? tokens(calls) : compact(calls)
  const estimate = context?.estimated ? "~" : ""
  const usage = context?.input_limit ? Math.floor(context.used * 1000 / context.input_limit) / 10 : null
  const percent = usage === null ? "—" : estimate + (usage > 999 ? ">999" : usage) + "%"
  const counts = (format: typeof tokens) => context
    ? estimate + format(context.used) + " / " + (context.input_limit ? format(context.input_limit) : "?")
    : "—"
  const label = counts(tokens)
  const samples = history.context.length

  return (
    <box width={width} height={5} flexShrink={0} backgroundColor={colors.background} flexDirection="row" paddingX={2} gap={1}>
      <Column width={clockWidth} title="◷ SESSION" color="accent"
        value={days ? days + "d " + time : time} chart={plot(clock(time), "accent")}
        label={wide ? "Started " + started : "Tool calls · 60s"} detail={wide ? undefined : total} detailColor={colors.attention} />
      <Divider />
      <Column width={contextWidth} title="◐ CONTEXT" color="thinking" value={percent}
        chart={contextChart(context, history.context, contextWidth)} label={label.length <= contextWidth ? label : counts(compact)}
        detail={wide ? samples + (samples === 1 ? " sample" : " samples") : "input"} />
      <Divider />
      <Column width={agentWidth} title="◆ SUBAGENTS" color="success" value={running + " active"}
        chart={<AgentChart width={agentWidth} history={history} running={running} queued={queued} waiting={waiting} />}
        label={peak ? "Peak " + peak : "Inspect"} detail={peak ? "Last 60s" : "/agents"} />
      {wide && <>
        <Divider />
        <Column width={toolWidth} title="▥ TOOL CALLS" color="attention" value={total}
          chart={calls ? plot(graph(history.tools, toolWidth, Math.max(...history.tools)), "attention")
            : <IdleTools last={history.lastTool} />}
          label="Main agent" detail="Last 60s" />
      </>}
    </box>
  )
}
