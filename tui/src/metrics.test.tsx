import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { expect, spyOn, test } from "bun:test"
import { act, type ComponentProps } from "react"
import { ActivityHistory } from "./activity"
import { ActivityUsage, usageRows } from "./metrics"

const context = {
  type: "context", model: "example", used: 7200, reserved: 4000, input_limit: 12000,
  capacity: 16000, estimated: true, breakdown: {},
} as const
const usage = {
  type: "usage", prompt_id: "prompt", tokens: 24830, model_cost: 0.14, infrastructure_cost: null, elapsed_ms: 0,
} as const

type Readings = Omit<ComponentProps<typeof ActivityUsage>, "width">

async function metrics(props: Partial<Readings> = {}, widths = [32]) {
  const data = { context, usage, expanded: false, history: new ActivityHistory(performance.now()), ...props }
  function Panel() {
    const { width } = useTerminalDimensions()
    return <box width={width}>
      <ActivityUsage width={width} {...data} />
      <text>Footer</text>
    </box>
  }
  const terminal = await testRender(<Panel />, { width: widths[0], height: 10 })
  const frames = []
  try {
    for (const width of widths) {
      act(() => terminal.resize(width, 10))
      await terminal.renderOnce()
      const rows = terminal.captureCharFrame().split("\n").map(row => row.trim())
      const count = usageRows(data.context, data.usage, data.expanded)
      expect(rows[count]).toBe("Footer")
      frames.push(rows.slice(0, count).join("\n"))
    }
    return frames
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
}

test("compact usage aligns live readings without polling history", async () => {
  const history = new ActivityHistory(performance.now())
  const snapshot = spyOn(history, "snapshot")
  for (const frame of await metrics({ history }, [32, 30, 76])) {
    const rows = frame.split("\n")
    expect(rows).toHaveLength(4)
    expect(rows[0]).toContain("USAGE")
    expect(rows[1]).toMatch(/^Context +█+.*░+ +~60%$/)
    expect(rows[2]).toMatch(/^Tokens +24,830$/)
    expect(rows[3]).toMatch(/^Model cost +\$0.14$/)
    expect(rows[1].length).toBe(rows[2].length)
    expect(rows[2].length).toBe(rows[3].length)
  }
  expect(snapshot).not.toHaveBeenCalled()
})

test("absent readings leave no blank rows or invented cost", async () => {
  for (const expanded of [false, true]) {
    expect(await metrics({ usage: null, context: null, expanded })).toEqual([""])
    const [noContext] = await metrics({ context: null, usage: { ...usage, model_cost: null }, expanded })
    expect(noContext).not.toMatch(/Context|cost|\$/)
    expect(noContext).toContain("24,830")
    const [noUsage] = await metrics({ usage: null, expanded })
    expect(noUsage).not.toMatch(/Tokens|cost|\$/)
    expect(noUsage).toContain("~60%")
  }
})

test("cost preserves zero, sub-cent amounts and estimated pricing", async () => {
  const [zero] = await metrics({ usage: { ...usage, tokens: 0, model_cost: 0 } })
  expect(zero).toMatch(/Tokens +0\nModel cost +\$0$/)
  const [tiny] = await metrics({ usage: { ...usage, model_cost: 1e-7 } })
  expect(tiny).toContain("<$0.000001")
  const models = [{ model: "demo", provider: "example", source: "estimate", cost: 0.00142 }] as const
  const [estimate] = await metrics({ usage: { ...usage, model_cost: 0.00142, models: [...models] } })
  expect(estimate).toContain("~$0.00142")
})

test("an unknown input limit has no percentage or meter and large overages stay bounded", async () => {
  for (const expanded of [false, true]) {
    const [unknown] = await metrics({ context: { ...context, input_limit: null }, expanded })
    expect(unknown).toContain("~7,200 / ?")
    expect(unknown).not.toMatch(/[%█░]/)
    const [huge] = await metrics({
      context: { ...context, input_limit: 1, used: Number.MAX_SAFE_INTEGER }, expanded,
    }, [30])
    expect(huge).toMatch(/Context +█+ +~>999%/)
    expect(huge).toMatch(/Model cost +\$0.14/)
  }
})

test("tiny input changes stay visible when the rounded percentage is unchanged", async () => {
  const history = new ActivityHistory(0)
  const previous = { ...context, capacity: 1_048_576, reserved: 2672, input_limit: 1_045_904, used: 11_651 }
  history.observe(previous, 0)
  const next = { ...previous, estimated: false, used: 12_220 }
  history.observe(next, 100)
  for (const frame of await metrics({ history, context: next, expanded: true }, [32, 30, 76])) {
    expect(frame).toMatch(/Context +[▏▎]░+ +1\.1%/)
    expect(frame).toContain("12,220 / 1,045,904")
    expect(frame).toMatch(/Trend +▁█ +~\+569/)
  }
})

test("resizing preserves both endpoints of a falling trend and idle readings show the reserve", async () => {
  const history = new ActivityHistory(0)
  const snapshot = { ...context, used: 1000, estimated: false }
  history.observe({ ...snapshot, used: 1_569 }, 0)
  for (let i = 1; i < 28; i++) history.observe(snapshot, i)
  for (const frame of await metrics({ history, context: snapshot, expanded: true }, [32, 80, 30])) {
    expect(frame).toMatch(/Trend +█▁+ +-569/)
  }
  history.observe(snapshot, performance.now())
  const [idle] = await metrics({ history, context: snapshot, expanded: true })
  expect(idle).toMatch(/Reply reserve +4,000/)
  expect(idle).not.toContain("Trend")
})

test("a minute of activity retains brief peaks and totals across panel sizes", async () => {
  const history = new ActivityHistory(0)
  const agents = Array<number>(30).fill(0)
  const tools = Array<number>(30).fill(0)
  agents[0] = 8
  agents[29] = 1
  tools[13] = 32
  tools[29] = 1
  spyOn(history, "snapshot").mockReturnValue({ agents, tools, context: [context] })
  for (const frame of await metrics({ history, expanded: true }, [32, 76, 30])) {
    expect(frame).toMatch(/Agents 60s +█ +▁ +peak 8/)
    expect(frame).toMatch(/Tools 60s +█ +▁ +33/)
    const rows = frame.split("\n")
    expect(rows).toHaveLength(8)
    expect(rows[6].indexOf("▁")).toBe(rows[7].indexOf("▁"))
  }
})

test("new activity starts at the recent end of the minute on both timelines", async () => {
  const history = new ActivityHistory(0)
  spyOn(history, "snapshot").mockReturnValue({ agents: [1], tools: [1], context: [] })
  const [frame] = await metrics({ history, expanded: true })
  const rows = frame.split("\n")
  expect(rows[6]).toMatch(/Agents 60s {10,}▁ peak 1/)
  expect(rows[6].indexOf("▁")).toBe(rows[7].indexOf("█"))
})
