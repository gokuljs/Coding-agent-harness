import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act, type ComponentProps } from "react"
import { ActivityHistory } from "./activity"
import { SessionMetrics } from "./metrics"

const context = {
  type: "context", model: "example", used: 7200, reserved: 4000, input_limit: 12000,
  capacity: 16000, estimated: true, breakdown: {},
} as const
const history = { context: [context], agents: [6, 2], tools: [1, 3, 0] }

async function renderMetrics(props: Partial<ComponentProps<typeof SessionMetrics>> = {}) {
  function Dashboard() {
    const { width } = useTerminalDimensions()
    return <SessionMetrics width={width} elapsedMs={2_518_000} history={history} context={context}
      running={2} queued={0} waiting={0} {...props} />
  }
  const terminal = await testRender(<Dashboard />, { width: 120, height: 5 })
  await terminal.renderOnce()
  return terminal
}

test("a small change in a million-token budget stays visible even at the same rounded percentage", async () => {
  const history = new ActivityHistory(0)
  const snapshot = { ...context, capacity: 1_048_576, reserved: 2672, input_limit: 1_045_904, used: 11_651 }
  history.observe(snapshot, 0)
  const next = { ...snapshot, estimated: false, used: 12_220 }
  history.observe(next, 100)
  const terminal = await renderMetrics({ history: history.snapshot(100), context: next, running: 0 })
  try {
    for (const width of [120, 80]) {
      act(() => terminal.resize(width, 5))
      await terminal.renderOnce()
      const rows = terminal.captureCharFrame().split("\n").map((row) => row.split("│")[1]?.trim())
      expect(rows[0]).toMatch(/CONTEXT +1\.1%/)
      expect(rows[1]).toMatch(/^▎░+$/)
      expect(rows[2]).toMatch(/Remaining +1,033,684/)
      expect(rows[3]).toMatch(/Trend +▁█ +~\+569/)
      expect(rows[4]).toContain("12,220 / 1,045,904")
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("resizing keeps the start and end of a falling token trend", async () => {
  const snapshot = { ...context, used: 1_000, estimated: false }
  const history = new ActivityHistory(0)
  history.observe({ ...snapshot, used: 1_569 }, 0)
  for (let i = 1; i < 28; i++) history.observe(snapshot, i)
  const terminal = await renderMetrics({ history: history.snapshot(30), context: snapshot, running: 0 })
  try {
    for (const width of [120, 80, 160]) {
      act(() => terminal.resize(width, 5))
      await terminal.renderOnce()
      expect(terminal.captureCharFrame()).toMatch(/Trend +█▁+ +-569/)
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a steady small budget shows the real reply reserve without inventing a trend", async () => {
  const history = new ActivityHistory(0)
  const snapshot = { ...context, capacity: 1_048_576, reserved: 2672, input_limit: 1_045_904, used: 11_651 }
  for (let i = 0; i < 28; i++) history.observe(snapshot, i)
  const terminal = await renderMetrics({ history: history.snapshot(30), context: snapshot, running: 0 })
  try {
    const frame = terminal.captureCharFrame()
    expect(frame).toMatch(/CONTEXT +~1\.1%/)
    expect(frame).toMatch(/Remaining +~1,034,253/)
    expect(frame).toMatch(/Reply reserve +2,672/)
    expect(frame).toContain("~11,651 / 1,045,904")
    expect(frame).not.toContain("Trend")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("an idle minute shows available slots and pending agents", async () => {
  const activity = new ActivityHistory(0)
  const terminal = await renderMetrics({ history: activity.snapshot(122_000), running: 0, queued: 2, waiting: 1 })
  try {
    const frame = terminal.captureCharFrame()
    expect(frame).toMatch(/SUBAGENTS +0 active.*TOOL CALLS +0/)
    expect(frame.match(/◇/g)).toHaveLength(8)
    expect(frame).toMatch(/Queued +2/)
    expect(frame).toMatch(/Waiting +1/)
    expect(frame).toContain("/agents")
    expect(frame).not.toContain("Peak 0")
    act(() => terminal.resize(80, 5))
    await terminal.renderOnce()
    expect(terminal.captureCharFrame()).toMatch(/Waiting +1/)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the first tool replaces the empty state and its details outlive the minute chart", async () => {
  const activity = new ActivityHistory(0)
  const tool = { type: "stage_started", kind: "tool", name: "read", stage_id: "a" } as const
  async function renderAt(now: number) {
    const terminal = await renderMetrics({ history: activity.snapshot(now), running: 0 })
    try {
      return terminal.captureCharFrame()
    } finally {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    }
  }
  expect(await renderAt(0)).toContain("No calls yet")
  activity.observe(tool, 0)
  activity.observe(tool, 500)
  const busy = await renderAt(1000)
  expect(busy).toMatch(/TOOL CALLS +1/)
  expect(busy).not.toContain("No calls yet")
  activity.observe({ ...tool, stage_id: "b", name: "grep" }, 2000)
  const idle = await renderAt(122_000)
  expect(idle).toMatch(/TOOL CALLS +0/)
  expect(idle).toMatch(/Session total +2/)
  expect(idle).toMatch(/Last tool +grep/)
  expect(idle).toMatch(/Last call +2m ago/)
})

test("resizing keeps the clock and readings visible and moves tool totals into the clock footer", async () => {
  const terminal = await renderMetrics()
  try {
    const wide = terminal.captureCharFrame().split("\n")
    expect(wide[0]).toMatch(/SESSION.*00:41:58.*CONTEXT.*~60%.*SUBAGENTS.*2 active.*TOOL CALLS +4/)
    expect(wide[1]).toContain("█▀█ █▀█ ▄")
    expect(wide[3]).toContain("▀▀▀ ▀▀▀ ▀")
    expect(wide[4]).toMatch(/Started.*~7,200 \/ 12,000.*1 sample\b.*Peak 6.*Last 60s.*Main agent/)
    act(() => terminal.resize(80, 5))
    await terminal.renderOnce()
    const normal = terminal.captureCharFrame().split("\n")
    expect(normal[0]).toMatch(/SESSION.*00:41:58.*CONTEXT.*~60%.*SUBAGENTS.*2 active/)
    expect(normal[4]).toMatch(/Tool calls · 60s +4.*~7,200 \/ 12,000.*Peak 6.*Last 60s/)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("seven calls keep their two-second positions when resizing a full minute of history", async () => {
  const tools = Array<number>(30).fill(0)
  tools[13] = 3
  for (const i of [24, 25, 28, 29]) tools[i] = 1
  const terminal = await renderMetrics({ history: { ...history, tools, context: Array(28).fill(context) } })
  try {
    for (const width of [120, 121, 132, 160, 120]) {
      act(() => terminal.resize(width, 5))
      await terminal.renderOnce()
      const rows = terminal.captureCharFrame().split("\n")
      expect(rows[0]).toMatch(/TOOL CALLS +7/)
      expect(rows[4]).toMatch(/~7,200 \/ 12,000 +28 samples.*Peak 6 +Last 60s/)
      const bars = rows.slice(1, 4).map((row) => row.split("│")[3].slice(0, -2).slice(-tools.length))
      const counts = tools.map((_, i) => bars.filter((row) => row[i] === "█").length)
      expect(counts).toEqual(tools)
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("one running agent keeps the slot display, pending counts and history at both widths", async () => {
  const terminal = await renderMetrics({ history: { ...history, agents: [0, 1] }, running: 1, queued: 2, waiting: 3 })
  try {
    for (const width of [120, 80]) {
      act(() => terminal.resize(width, 5))
      await terminal.renderOnce()
      const rows = terminal.captureCharFrame().split("\n").map((line) => line.split("│")[2]?.trim())
      expect(rows[1].replaceAll(" ", "")).toBe("◆◇◇◇◇◇◇◇")
      expect(rows[2]).toMatch(/Queued 2 +Waiting 3/)
      expect(rows[3]).toBe("▃")
      expect(rows[4]).toMatch(/Peak 1 +Last 60s/)
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("graphs leave unobserved columns blank and scale by 100 percent, eight slots and peak calls", async () => {
  const terminal = await renderMetrics({ history: { context: [context], agents: [2], tools: [1] } })
  try {
    const rows = terminal.captureCharFrame().split("\n").slice(1, 4)
    expect(rows.map((row) => row.split("│").slice(1).map((s) => s.replaceAll(" ", "")))).toEqual([
      ["", "◆◆◇◇◇◇◇◇", "█"],
      ["▆", "Queued0Waiting0", "█"],
      ["█", "▆", "█"],
    ])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("graph bars paint full cells through font line spacing and keep the surrounding canvas black", async () => {
  const full = { ...context, used: context.input_limit }
  const terminal = await renderMetrics({ history: { context: [full], agents: [8], tools: [1] }, context: full })
  try {
    const { lines } = terminal.captureSpans()
    for (const [row, line] of lines.entries()) {
      const bars = line.spans.filter((span) => /^█+$/.test(span.text))
      expect(bars).toHaveLength(row >= 1 && row <= 3 ? 3 : 0)
      for (const span of line.spans) {
        if (bars.includes(span)) expect(span.bg.toInts()).toEqual(span.fg.toInts())
        else expect(span.bg.toInts()).toEqual([0, 0, 0, 255])
      }
    }
    const rows = lines.slice(1, 4).map((line) => line.spans
      .filter((span) => /[▀▄█]/.test(span.text))
      .map((span) => {
        const [r, g, b] = span.fg.toInts()
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
      }))
    for (const row of rows) expect(row).toHaveLength(4)
    for (let column = 0; column < 4; column++) {
      expect(rows[0][column]).toBeGreaterThan(rows[1][column])
      expect(rows[1][column]).toBeGreaterThan(rows[2][column])
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("partial caps stay joined to the bar below when the peak is uneven", async () => {
  const terminal = await renderMetrics({ history: { context: [], agents: [], tools: [3, 5, 7, 8] } })
  try {
    const caps = terminal.captureSpans().lines.slice(1, 3).flatMap((line) =>
      line.spans.filter((span) => /^[▁-▇]+$/.test(span.text)))
    expect(caps.map((span) => span.text).sort()).toEqual(["▁", "▅", "▇"])
    for (const cap of caps) {
      expect(cap.bg.toInts()).toEqual(cap.fg.toInts())
      expect(cap.bg.toInts()[0]).toBeGreaterThan(0)
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("quiet intervals leave a clean gap between bars even with extra font line spacing", async () => {
  const terminal = await renderMetrics({ history: { ...history, tools: [32, 0, 1] } })
  try {
    const bottom = terminal.captureCharFrame().split("\n")[3].trimEnd()
    expect(bottom.slice(-3)).toBe("█ ▂")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("a short peak survives grouping and unknown context never shows an invented percentage", async () => {
  const agents = Array(30).fill(0)
  agents[0] = 8
  const unknown = { ...context, input_limit: null }
  const terminal = await renderMetrics({ history: { context: [unknown], agents, tools: [0] }, context: unknown })
  try {
    const rows = terminal.captureCharFrame().split("\n")
    expect(rows[0]).toMatch(/CONTEXT +—.*SUBAGENTS/)
    expect(rows[1]?.split("│")[2]?.trim()).toBe("█")
    expect(rows[4]).toContain("~7,200 / ?")
    expect(rows.join("")).not.toContain("%")
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("long sessions and large numbers preserve the neighboring metrics", async () => {
  const terminal = await renderMetrics({
    elapsedMs: 100 * 3600_000, context: { ...context, used: 72_000_000, input_limit: 120_000_000 },
    history: { ...history, tools: [123_000_000_000] },
  })
  try {
    act(() => terminal.resize(80, 5))
    await terminal.renderOnce()
    const rows = terminal.captureCharFrame().split("\n")
    expect(rows[0]).toMatch(/4d 04:00:00.*CONTEXT.*~60%.*2 active/)
    expect(rows[4]).toMatch(/Tool calls · 60s +123B.*~72M \/ 120M.*Peak 6.*Last 60s/)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("an extreme overage cannot push the context title or percentage sign off-screen", async () => {
  const terminal = await renderMetrics({ context: { ...context, used: Number.MAX_SAFE_INTEGER, input_limit: 1 } })
  try {
    expect(terminal.captureCharFrame()).toMatch(/CONTEXT +~>999%.*SUBAGENTS/)
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})
