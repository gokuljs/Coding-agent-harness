import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { Sandbox } from "./sandbox"
import type { SandboxRequest, SandboxState } from "./sandbox-request"

const image = "arn:aws:lambda:us-west-2:123456789012:microvm-image:example"
const data = { profile: "work", region: "us-west-2", override: "", pins: { single: { image, version: "1" } } }
const state = { ...data, source: "Saved", preferred: "cipher-python", project: "/repo", allowed: true, destination: image }
const unconfigured = { ...state, pins: {}, source: "Unconfigured", allowed: false, destination: "" }
const found = { ...state, source: "Discovered", account: "123456789012", allowed: false, destination: "" }
const missing = { ...unconfigured, source: "No images", account: "123456789012" }

async function display(initial: SandboxState, busy = false, width = 80,
  discover: () => Promise<SandboxState> = async () => found) {
  const sent: SandboxRequest[] = []
  const done: string[] = []
  const ready = Promise.withResolvers<SandboxState>()
  const terminal = await testRender(
    <Sandbox workspace="/repo" busy={busy} onSaved={mode => done.push(mode)} onClose={() => done.push("close")}
      connect={() => ({
        close() {},
        async request(input) {
          sent.push(input)
          switch (input.action) {
            case "status": return ready.promise
            case "discover": return discover()
            case "local": return { mode: "local" }
            case "revoke": return { ...initial, allowed: false }
            case "plan": return { text: "Account 123456789012\nS3 bucket\n" + "resource\n".repeat(40), token: "plan" }
            case "apply": return { data }
            case "save": return { mode: "microvm" }
            default: return { cancelled: true }
          }
        },
      })}
    />, { width, height: width === 80 ? 24 : 40, exitOnCtrlC: false },
  )
  await act(async () => { ready.resolve(initial); await Bun.sleep(1) })
  const wait = (text: string) => terminal.waitForFrame(frame => frame.includes(text))
  const keys = terminal.mockInput
  return { terminal, done, sent, wait,
    down: () => act(() => keys.pressArrow("down")),
    enter: () => act(async () => { keys.pressEnter(); await Bun.sleep(1) }),
    escape: () => act(async () => { keys.pressEscape(); await Bun.sleep(45) }),
    press: (key: string) => act(() => keys.pressKey(key)),
    paste: (text: string) => act(async () => { await keys.pasteBracketedText(text) }),
    async close() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

test("busy sessions can revoke without changing modes or recalling earlier uploads", async () => {
  const app = await display(state, true)
  try {
    const frame = await app.wait("› Revoke project uploads")
    expect(frame).not.toContain("Use Local")
    expect(frame).toContain("already sent")
    await app.enter()
    await app.wait("Uploads off")
    expect(app.sent.map(item => item.action)).toEqual(["status", "revoke"])
    await app.escape()
    expect(app.done).toEqual(["close"])
  } finally { await app.close() }
})

test("invalid AWS settings keep Local and revocation available", async () => {
  const app = await display({ ...state, source: "Unavailable", destination: "", allowed: false,
    pins: {}, notice: "Check your AWS settings." })
  try {
    const frame = await app.wait("Check your AWS settings.")
    expect(frame).toContain("› Use Local")
    expect(frame).toContain("Revoke project uploads")
    expect(frame).not.toContain("Provision with Terraform")
    expect(frame).not.toContain("Allow project uploads")
    await app.enter()
    expect(app.done).toEqual(["local"])
  } finally { await app.close() }
})

test("changing AWS images keeps project-wide revocation available", async () => {
  const app = await display({ ...state, source: "Shell", allowed: false })
  try {
    await app.wait("› Use Local")
    for (let i = 0; i < 3; i++) app.down()
    await app.wait("› Revoke project uploads")
    await app.enter()
    await app.wait("Uploads off")
    expect(app.sent.map(item => item.action)).toEqual(["status", "revoke"])
  } finally { await app.close() }
})

test("entering an image requires explicit trust and never grants upload access", async () => {
  const app = await display(unconfigured)
  try {
    await app.wait("› Trust and use existing sandbox")
    for (let i = 0; i < 3; i++) app.down()
    await app.enter()
    await app.wait("AWS profile")
    await app.enter()
    await app.enter()
    await app.paste(image)
    await app.enter()
    await app.paste("1")
    await app.enter()
    await app.wait("› Trust and use AWS")
    expect(app.sent).toHaveLength(2)
    await app.enter()
    expect(app.sent[2]).toEqual({ action: "save", data })
    expect(app.done).toEqual(["microvm"])
  } finally { await app.close() }
})

test("Terraform plan has a persistent footer and Escape cancels without provisioning", async () => {
  const app = await display(unconfigured, false, 120, async () => missing)
  try {
    const menu = await app.wait("› Create new sandbox")
    expect(menu).toContain("123456789012")
    expect(menu).toContain("No Cipher images")
    expect(menu).not.toContain("Trust and use")
    await app.enter()
    await app.wait("Operator role")
    for (let i = 0; i < 3; i++) await app.enter()
    await app.wait("› Build and review plan")
    await app.enter()
    const frame = await app.wait("Account 123456789012")
    expect(frame).toContain("a Approve")
    await app.enter()
    expect(app.sent.map(item => item.action)).toEqual(["status", "discover", "plan"])
    await app.escape()
    await app.wait("› Create new sandbox")
    expect(app.sent.map(item => item.action)).toEqual(["status", "discover", "plan", "cancel"])
  } finally { await app.close() }
})

test("a separate confirmation applies the reviewed plan, then shows the output before saving", async () => {
  const app = await display(unconfigured, false, 80, async () => missing)
  try {
    await app.wait("› Create new sandbox")
    await app.enter()
    for (let i = 0; i < 4; i++) await app.enter()
    await app.wait("Account 123456789012")
    app.press("a")
    await app.wait("Enter Apply")
    await app.enter()
    await app.wait("Trust and use AWS")
    expect(app.sent.at(-1)).toEqual({ action: "apply", token: "plan" })
    expect(app.done).toEqual([])
  } finally { await app.close() }
})

test("a single existing image is ready to confirm without typing an ARN or granting uploads", async () => {
  for (const width of [80, 150]) {
    const app = await display(unconfigured, false, width)
    try {
      const frame = await app.wait("› Trust and use existing sandbox")
      expect(frame).toContain(image)
      expect(frame).toContain("example · version 1")
      expect(frame).toContain("work · us-west-2")
      expect(frame).not.toContain("Create new")
      expect(app.sent).toEqual([{ action: "status" }, { action: "discover", profile: "work", region: "us-west-2" }])
      expect(app.done).toEqual([])
      await app.enter()
      expect(app.sent.at(-1)).toEqual({ action: "save", data })
      expect(app.done).toEqual(["microvm"])
    } finally { await app.close() }
  }
})

test("AWS errors offer retry and an alternate profile without suggesting creation", async () => {
  let attempts = 0
  const app = await display(unconfigured, false, 80, async () => ++attempts === 1 ?
    { ...unconfigured, source: "Lookup failed", notice: "Sign in again." } : found)
  try {
    const frame = await app.wait("› Retry AWS lookup")
    expect(frame).toContain("Sign in again.")
    expect(frame).toContain("Change AWS profile or region")
    expect(frame).not.toContain("Create new")
    await app.enter()
    await app.wait("› Trust and use existing sandbox")
    expect(app.sent.map(i => i.action)).toEqual(["status", "discover", "discover"])
    await app.escape()
    expect(app.done).toEqual(["close"])
  } finally { await app.close() }
})

test("a slow lookup can be cancelled without letting a stale reply change the menu", async () => {
  const deferred = Promise.withResolvers<SandboxState>()
  const app = await display(unconfigured, false, 80, () => deferred.promise)
  try {
    await app.wait("Esc cancel lookup")
    await app.escape()
    await app.wait("AWS lookup cancelled")
    await act(async () => { deferred.resolve(found); await Bun.sleep(1) })
    const menu = await app.wait("Retry AWS lookup")
    expect(menu).not.toContain("Trust and use")
    app.down()
    await app.enter()
    expect(app.done).toEqual(["local"])
  } finally { await app.close() }
})

test("blank manual fields return focus to the missing ARN without sending a request", async () => {
  const app = await display({ ...unconfigured, region: "" })
  try {
    await app.wait("Use Local")
    app.down()
    app.down()
    await app.enter()
    for (let i = 0; i < 5; i++) await app.enter()
    const frame = await app.wait("Enter an image ARN")
    expect(frame).toContain("› Image ARN")
    expect(app.sent.map(i => i.action)).toEqual(["status"])
  } finally { await app.close() }
})

test("changing region reruns discovery before offering an image", async () => {
  const app = await display({ ...unconfigured, region: "" })
  try {
    await app.wait("Change AWS profile or region")
    app.down()
    await app.enter()
    await app.wait("› AWS profile")
    await app.enter()
    await app.paste("us-west-2")
    await app.enter()
    await app.enter()
    await app.wait("› Trust and use existing sandbox")
    expect(app.sent).toEqual([{ action: "status" }, { action: "discover", profile: "work", region: "us-west-2" }])
  } finally { await app.close() }
})

test("multiple images show the actual fallback toolchain and let the user change it", async () => {
  const pins = { "cipher-fullstack": data.pins.single, "cipher-go": { image: image + "-go", version: "2" } }
  const app = await display(unconfigured, false, 80, async () => ({ ...found, pins }))
  try {
    await app.wait("› Review existing images")
    await app.enter()
    await app.wait("Auto · cipher-fullstack")
    app.press(" ")
    app.press(" ")
    await app.wait("› Image    cipher-go")
    app.down()
    await app.enter()
    expect(app.sent.at(-1)).toEqual({ action: "save", data: { ...data, override: "cipher-go", pins } })
  } finally { await app.close() }
})
