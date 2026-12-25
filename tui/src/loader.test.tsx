import { testRender } from "@opentui/react/test-utils"
import { expect, spyOn, test } from "bun:test"
import { act } from "react"
import { BoxLoader } from "./loader"

async function renderLoaders(reduced: boolean) {
  const original = process.env.CIPHER_REDUCED_MOTION
  process.env.CIPHER_REDUCED_MOTION = reduced ? "1" : "0"
  const start = spyOn(globalThis, "setInterval")
  const stop = spyOn(globalThis, "clearInterval")
  try {
    const terminal = await testRender(
      <box flexDirection="row"><BoxLoader /><text>X</text><BoxLoader /></box>,
      { width: 3, height: 1 },
    )
    try {
      await terminal.renderOnce()
      const frame = () => terminal.captureCharFrame().trim()
      const clocks = start.mock.calls.filter(([, delay]) => delay === 120)
      if (reduced) {
        expect(frame()).toBe("▣X▣")
        expect(clocks).toHaveLength(0)
        return
      }
      expect(clocks).toHaveLength(1)
      const [advance] = clocks[0]
      expect(frame()).toBe("▛X▛")
      for (const glyph of "▜▟▙▛") {
        act(() => { advance() })
        await terminal.renderOnce()
        expect(frame()).toBe(glyph + "X" + glyph)
      }
    } finally {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    }
    const index = start.mock.calls.findIndex(([, delay]) => delay === 120)
    expect(stop).toHaveBeenCalledWith(start.mock.results[index].value)
  } finally {
    start.mockRestore()
    stop.mockRestore()
    if (original === undefined) delete process.env.CIPHER_REDUCED_MOTION
    else process.env.CIPHER_REDUCED_MOTION = original
  }
}

test("one-cell loaders rotate together and release their shared timer", () => renderLoaders(false))
test("reduced motion draws static boxes without a timer", () => renderLoaders(true))
