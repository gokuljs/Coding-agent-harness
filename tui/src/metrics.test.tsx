import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act, type ComponentProps } from "react"
import { SessionMetrics } from "./metrics"

const context = {
  type: "context", model: "example", used: 7200, reserved: 4000, input_limit: 12000,
  capacity: 16000, estimated: true, breakdown: {},
} as const
const history = { context: [60], agents: [6, 2], tools: [1, 3, 0] }

async function renderMetrics(props: Partial<ComponentProps<typeof SessionMetrics>> = {}) {
  function Dashboard() {
    const { width } = useTerminalDimensions()
    return <SessionMetrics width={width} elapsedMs={2_518_000} history={history} context={context} running={2} {...props} />
  }
  const terminal = await testRender(<Dashboard />, { width: 120, height: 5 })
  await terminal.renderOnce()
  return terminal
}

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
  const terminal = await renderMetrics({ history: { ...history, tools } })
  try {
    for (const width of [120, 121, 132, 160, 120]) {
      act(() => terminal.resize(width, 5))
      await terminal.renderOnce()
      const rows = terminal.captureCharFrame().split("\n")
      expect(rows[0]).toMatch(/TOOL CALLS +7/)
      const bars = rows.slice(1, 4).map((row) => row.split("│")[3].slice(0, -2).slice(-tools.length))
      const counts = tools.map((_, i) => bars.filter((row) => row[i] === "█").length)
      expect(counts).toEqual(tools)
    }
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("graphs leave unobserved columns blank and scale by 100 percent, eight slots and peak calls", async () => {
  const terminal = await renderMetrics({ history: { context: [60], agents: [2], tools: [1] } })
  try {
    const rows = terminal.captureCharFrame().split("\n").slice(1, 4)
    expect(rows.map((row) => row.split("│").slice(1).map((s) => s.trim()))).toEqual([
      ["", "", "█"],
      ["▆", "", "█"],
      ["█", "▆", "█"],
    ])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})

test("the clock and each full-height bar step down in brightness on solid black", async () => {
  const terminal = await renderMetrics({ history: { context: [100], agents: [8], tools: [1] } })
  try {
    const { lines } = terminal.captureSpans()
    const backgrounds = lines.flatMap((line) => line.spans.map((span) => span.bg.toInts().join(",")))
    expect(new Set(backgrounds)).toEqual(new Set(["0,0,0,255"]))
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

test("a short peak survives grouping and unknown context never shows an invented percentage", async () => {
  const agents = Array(30).fill(0)
  agents[0] = 8
  const terminal = await renderMetrics({
    history: { context: [null], agents, tools: [0] }, context: { ...context, input_limit: null },
  })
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
