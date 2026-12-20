import type { ContextUsage, WorkerEvent } from "./protocol"

const intervalMs = 2_000
export const historyBucketCount = 30
export const agentSlots = 8

export class ActivityHistory {
  private readonly context: Pick<ContextUsage, "used" | "input_limit" | "estimated">[] = []
  private readonly running = new Set<string>()
  private promptId?: string
  private interval = 0
  private readonly buckets = [{ peak: 0, tools: new Set<string>() }]
  private lastTool?: { name: string; started: number; total: number }

  constructor(private readonly startMs: number) {}

  private advance(nowMs: number) {
    const next = Math.floor((nowMs - this.startMs) / intervalMs)
    // Skip expired intervals after a pause. Running agents carry over, tool starts do not.
    const elapsed = Math.min(next - this.interval, historyBucketCount)
    if (elapsed > 0) {
      this.buckets.splice(0, Math.max(0, this.buckets.length + elapsed - historyBucketCount))
      for (let i = 0; i < elapsed; i++) {
        this.buckets.push({ peak: this.running.size, tools: new Set() })
      }
      this.interval = next
    }
    return this.buckets[this.buckets.length - 1]
  }

  observe(event: WorkerEvent, nowMs: number) {
    const bucket = this.advance(nowMs)
    if (event.type === "context") {
      // Rounding a large budget to tenths of a percent can hide hundreds of tokens.
      const { used, input_limit, estimated } = event
      this.context.push({ used, input_limit, estimated })
      if (this.context.length > 28) this.context.shift()
    } else if (event.type === "cleared" || (event.type === "message" && event.role === "user")) {
      this.running.clear()
    } else if (event.type === "agent") {
      if (event.prompt_id !== this.promptId) {
        this.promptId = event.prompt_id
        this.running.clear()
      }
      if (event.status !== "running") this.running.delete(event.id)
      else if (this.running.size < agentSlots) this.running.add(event.id)
      bucket.peak = Math.max(bucket.peak, this.running.size)
    } else if (event.type === "stage_started" && event.kind === "tool") {
      if (this.buckets.some((entry) => entry.tools.has(event.stage_id))) return
      bucket.tools.add(event.stage_id)
      this.lastTool = { name: event.name || "tool", started: nowMs, total: (this.lastTool?.total ?? 0) + 1 }
    }
  }

  snapshot(nowMs: number) {
    this.advance(nowMs)
    return {
      context: [...this.context],
      agents: this.buckets.map((bucket) => bucket.peak),
      tools: this.buckets.map((bucket) => bucket.tools.size),
      ...(this.lastTool && {
        lastTool: { name: this.lastTool.name, ageMs: nowMs - this.lastTool.started, total: this.lastTool.total },
      }),
    }
  }
}
