import { useEffect, useState, type ReactNode } from "react"
import { agentSlots, historyBucketCount, type ActivityHistory } from "./activity"
import { price } from "./agents"
import { colors } from "./display"
import type { ContextUsage, SessionUsage } from "./protocol"

interface MetricsProps {
  width: number
  context: ContextUsage | null
  usage: SessionUsage | null
  history: ActivityHistory
  expanded: boolean
}

const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format
const tokens = new Intl.NumberFormat("en-US").format

export function usageRows(context: ContextUsage | null, usage: SessionUsage | null, expanded: boolean) {
  if (!context && !usage) return 0
  const readings = Number(!!context) + Number(!!usage) + Number(usage?.model_cost != null)
  const charts = expanded ? (context?.input_limit ? 4 : 2) : 0
  return 1 + readings + charts
}

function Reading({ label, value, children }: { label: string; value: string; children?: ReactNode }) {
  return (
    <box height={1} flexDirection="row" gap={1}>
      <text fg={colors.muted} flexShrink={0}>{label}</text>
      <text flexGrow={1} minWidth={0} wrapMode="none">{children}</text>
      <text fg={colors.text} truncate wrapMode="none">{value}</text>
    </box>
  )
}

function ContextMeter({ context, width }: { context: ContextUsage; width: number }) {
  const { input_limit: limit, used, estimated } = context
  const estimate = estimated ? "~" : ""
  if (!limit) return <Reading label="Context" value={estimate + tokens(used) + " / ?"} />

  // Round down, as in the chat header, so we don't announce a threshold early.
  const percent = Math.floor(used * 1000 / limit) / 10
  const value = estimate + (percent > 999 ? ">999" : percent) + "%"
  const cells = Math.max(0, Math.min(16, width - "Context  ".length - value.length))
  const units = Math.min(8 * cells, Math.max(used ? 1 : 0, Math.round(cells * 8 * used / limit)))
  const fill = "█".repeat(Math.floor(units / 8)) + (units % 8 ? " ▏▎▍▌▋▊▉"[units % 8] : "")
  return (
    <Reading label="Context" value={value}>
      <span fg={colors.accent}>{fill}</span><span fg={colors.edge}>{"░".repeat(cells - fill.length)}</span>
    </Reading>
  )
}

function ContextTrend({ width, history, reserved }: {
  width: number; history: ReturnType<ActivityHistory["snapshot"]>["context"]; reserved: number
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
  const cells = Math.max(2, Math.min(values.length, width - "Trend  ".length - change.length))
  const trend = Array.from({ length: cells }, (_, i) => {
    const v = values[Math.round(i * (values.length - 1) / (cells - 1))]
    return "▁▂▃▄▅▆▇█"[Math.round((v - low) * 7 / (high - low))]
  }).join("")
  return <Reading label="Trend" value={change}><span fg={colors.thinking}>{trend}</span></Reading>
}

function sparkline(samples: number[], width: number, ceiling: number) {
  // Both charts cover the same minute, with the latest sample on the right.
  const minute = Array<number>(historyBucketCount - samples.length).fill(0).concat(samples)
  const cells = Math.min(historyBucketCount, width)
  return Array.from({ length: cells }, (_, i) => {
    // Keep brief peaks and quiet intervals distinct as the panel narrows.
    const start = Math.floor(i * minute.length / cells)
    const end = Math.floor((i + 1) * minute.length / cells)
    const peak = Math.max(...minute.slice(start, end))
    return peak ? " ▁▂▃▄▅▆▇█"[Math.max(1, Math.round(8 * peak / ceiling))] : " "
  }).join("")
}

function HistoryRows({ history, context, width }: Pick<MetricsProps, "history" | "context" | "width">) {
  const [, tick] = useState(0)
  useEffect(() => {
    const timer = setInterval(() => tick(t => t + 1), 2_000)
    return () => clearInterval(timer)
  }, [])
  const samples = history.snapshot(performance.now())
  const count = samples.tools.reduce((sum, n) => sum + n, 0)
  const peak = "peak " + Math.max(...samples.agents)
  const total = tokens(count).length <= 8 ? tokens(count) : compact(count)
  const chartWidth = width - "Agents 60s  ".length - Math.max(peak.length, total.length)
  const input = (format: typeof tokens) => context?.input_limit
    ? (context.estimated ? "~" : "") + format(context.used) + " / " + format(context.input_limit) : ""
  const label = input(tokens)
  return <>
    {!!context?.input_limit && <>
      <Reading label="Input" value={label.length + 6 <= width ? label : input(compact)} />
      <ContextTrend width={width} history={samples.context} reserved={context.reserved} />
    </>}
    <Reading label="Agents 60s" value={peak}>
      <span fg={colors.success}>{sparkline(samples.agents, chartWidth, agentSlots)}</span>
    </Reading>
    <Reading label="Tools 60s" value={total}>
      <span fg={colors.attention}> {sparkline(samples.tools, chartWidth, Math.max(...samples.tools))}</span>
    </Reading>
  </>
}

export function ActivityUsage({ width, context, usage, history, expanded }: MetricsProps) {
  const rows = usageRows(context, usage, expanded)
  if (!rows) return null
  const estimated = usage?.models?.some(m => m.source === "estimate")
  return (
    <box width={width} height={rows} flexDirection="column" flexShrink={0}>
      <box height={1} flexDirection="row" justifyContent="space-between">
        <text fg={colors.paper}><b>USAGE</b></text>
        {usage && <text fg={colors.muted}>/usage</text>}
      </box>
      {context && <ContextMeter context={context} width={width} />}
      {usage && <Reading label="Tokens" value={tokens(usage.tokens)} />}
      {usage?.model_cost != null && <Reading label="Model cost" value={(estimated ? "~" : "") + price(usage.model_cost)} />}
      {expanded && <HistoryRows history={history} context={context} width={width} />}
    </box>
  )
}
