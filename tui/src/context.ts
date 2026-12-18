import type { ContextUsage } from "./protocol"

const tokens = new Intl.NumberFormat("en-US").format

export function contextDetails(context: ContextUsage): string {
  const { model, used, reserved, capacity, input_limit: limit, estimated, breakdown } = context
  const row = (label: string, value: number | null) =>
    label.padEnd(22) + (value === null ? "Unknown" : tokens(value)).padStart(10)
  const lines = [
    model,
    row("Context window", capacity),
    row("Reply reserve", reserved),
    row("Input budget", limit),
    "",
    ...Object.entries(breakdown).map(([key, count]) =>
      row(key.charAt(0).toUpperCase() + key.slice(1).replaceAll("_", " "), count),
    ),
    "─".repeat(32),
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
  const used = (context.estimated ? "~" : "") + tokens(context.used)
  const limit = context.input_limit
  if (limit === null) return `Context  ${used} tokens · Limit unknown`

  // Round down so the meter never announces a threshold early.
  const percentage = Math.floor(context.used * 1000 / limit) / 10
  const counts = `${used} / ${tokens(limit)} · ${percentage}%`
  const cells = Math.min(20, width - counts.length - 11)
  if (cells < 8) return `Context  ${counts}`
  const filled = Math.min(cells, Math.floor(percentage * cells / 100))
  return `Context  ${"█".repeat(filled)}${"░".repeat(cells - filled)}  ${counts}`
}
