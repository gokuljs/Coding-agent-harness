import type { ContextUsage } from "./protocol"

const tokens = new Intl.NumberFormat("en-US").format
const shortTokens = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format

export function contextDetails(context: ContextUsage): string {
  const { used, reserved, capacity, input_limit: limit, estimated, breakdown } = context
  const row = (label: string, value: number | null) =>
    label.padEnd(22) + (value === null ? "Unknown" : tokens(value)).padStart(10)
  const category = (key: string) => key === "tools"
    ? "Tool definitions"
    : key.charAt(0).toUpperCase() + key.slice(1).replaceAll("_", " ")
  const lines = [
    row("Context window", capacity),
    row("Reply reserve", reserved),
    row("Input budget", limit),
    "─ Category estimates ".padEnd(32, "─"),
    ...Object.entries(breakdown).map(([key, count]) => row(category(key), count)),
    row(estimated ? "Estimated input" : "Input used", used),
  ]
  if (limit !== null) {
    lines.push(
      row("Remaining", Math.max(0, limit - used)),
      row("Microcompaction 60%", Math.ceil(limit * 0.6)),
      row("Full compaction 80%", Math.ceil(limit * 0.8)),
    )
  } else {
    lines.push("Limit unknown · Use /compact to summarize")
  }
  return lines.join("\n")
}

export function contextMeter(context: ContextUsage, width: number): string {
  const estimate = context.estimated ? "~" : ""
  const used = estimate + tokens(context.used)
  const limit = context.input_limit
  if (limit === null) {
    const label = `${used} tokens · Limit unknown`
    if (label.length + 9 <= width) return `Context  ${label}`
    return label.length <= width ? label : `${used} / ?`
  }

  // Round down so the meter never announces a threshold early.
  const percentage = Math.floor(context.used * 1000 / limit) / 10
  const input = `${used} / ${tokens(limit)}`
  const summary = `${input} · ${percentage}%`
  if (summary.length > width) return `${estimate}${shortTokens(context.used)}/${shortTokens(limit)} ${percentage}%`
  if (summary.length + 9 > width) return summary
  const window = context.capacity === null ? "" : ` · ${tokens(context.capacity)} window`
  const details = `${input} input (${percentage}%)${window}`
  const counts = details.length + 9 <= width ? details : summary
  const cells = Math.min(20, width - counts.length - 11)
  if (cells < 8) return `Context  ${counts}`
  const filled = Math.min(cells, Math.floor(percentage * cells / 100))
  return `Context  ${"█".repeat(filled)}${"░".repeat(cells - filled)}  ${counts}`
}
