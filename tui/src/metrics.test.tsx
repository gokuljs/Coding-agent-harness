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
  const terminal = await renderMetrics({ history: { ...history, tools, context: Array(28).fill(60) } })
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

test("graph bars paint full cells through font line spacing and keep the surrounding canvas black", async () => {
  const terminal = await renderMetrics({ history: { context: [100], agents: [8], tools: [1] } })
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
