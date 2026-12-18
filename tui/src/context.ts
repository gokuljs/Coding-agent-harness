import type { ContextUsage } from "./protocol"

const tokens = new Intl.NumberFormat("en-US").format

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
