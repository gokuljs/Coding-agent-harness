import { colors, visibleText } from "./display"
import type { StageStarted, StageFinished } from "./protocol"

export type StageEntry = {
  type: "stage"
  id: string
  kind: StageStarted["kind"]
  label: string
  startedAt: number
  finished?: Pick<StageFinished, "duration_ms" | "outcome">
}

type Message = { type: "message" | "context"; label: string; text: string }
type Activity = {
  type: "activity"
  label: string
  note?: string
  text?: string
  failed?: boolean
  reports?: number
}

// Only replace known worker headers. Everything below the first line belongs
// to the user or the command, including lines that happen to look like IDs.
function summary({ label, text }: Message): Activity | undefined {
  const end = text.indexOf("\n")
  const header = end < 0 ? text : text.slice(0, end)
  const body = end < 0 ? undefined : text.slice(end + 1)
  if (label === "Tool requested" || /^Approval (approved|denied|expired|steered|cancelled)$/.test(label)) {
    const call = /^Turn \d+ · ([\w.-]+) · [\w.:-]+$/.exec(header)
    if (call) return { type: "activity", label: call[1], note: label === "Tool requested" ? "requested" : label, text: body }
  }
  if (label === "Sandbox launched" || label === "Workspace ready") {
    const vm = /^microvm-[\w-]+ · (image \d+(?:\.\d+)?|\d+ files)$/.exec(header)
    if (vm) return { type: "activity", label, note: vm[1], text: body }
  }
  if (label === "Sandbox terminated" || label === "Sandbox termination requested") {
    if (/^microvm-[\w-]+$/.test(header)) return { type: "activity", label, text: body }
  }
  if (["Runner started", "Runner finished", "Runner failed", "Outcome unknown"].includes(label)) {
    const runner = /^([\w.-]+) · [\w.:-]+ · microvm-[\w-]+$/.exec(header)
    if (runner) return {
      type: "activity", label: runner[1], note: label, text: body,
      failed: label === "Runner failed" || label === "Outcome unknown",
    }
  }
}

export function transcriptRows<T extends Message | { type: "stage" }>(entries: T[]): (T | Activity)[] {
  const rows: (T | Activity)[] = []
  let blocked: Activity | undefined
  let turn: string | undefined
  for (const entry of entries) {
    if (entry.type !== "message") {
      rows.push(entry)
      continue
    }
    const { label, text } = entry
    if (label === "You" || label === "Sandbox launched") {
      blocked = undefined
      turn = undefined
    }
    if (label === "Tool requested") {
      const next = /^Turn (\d+) · /.exec(text)?.[1]
      if (turn && next !== turn) blocked = undefined
      turn = next
    }
    // A disabled guest reports its reason once at startup and again for each
    // blocked tool. Keep unrelated failures and later turns independent.
    if (blocked && ((label === blocked.label && text === blocked.text) ||
      (label === "Error" && text === "Tool error: " + blocked.text))) {
      blocked.reports = (blocked.reports ?? 1) + 1
    } else if (label === "Guest commands disabled") {
      blocked = { type: "activity", label, text, failed: true }
      rows.push(blocked)
    } else {
      rows.push(summary(entry) ?? entry)
    }
  }
  return rows
}

export function ActivityLine({ entry }: { entry: Activity }) {
  const { label, note, text, failed, reports } = entry
  return <box flexShrink={0}>
    <text fg={failed ? colors.error : colors.muted} wrapMode="word">
      {failed ? "! " : "› "}<span fg={failed ? colors.error : colors.text}>{visibleText(label)}</span>
      {note && <span fg={colors.muted}>  {visibleText(note)}</span>}
      {reports && reports > 1 && <span fg={colors.muted}>  ×{reports}</span>}
    </text>
    {text && <text paddingLeft={2} wrapMode="word" fg={colors.text}>{visibleText(text)}</text>}
  </box>
}
