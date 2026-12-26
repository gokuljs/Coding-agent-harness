import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { act } from "react"
import { Setup, type SetupInput, type SetupResult, type SetupState } from "./setup"

const initial: SetupState = {
  complete: false, provider: "openai", model: "", region: "us-west", endpoint: "",
  execution: "local", credentials: [], catalogs: {
    openai: ["first", "second"], anthropic: ["sonnet"], google: ["gemini"], openrouter: ["vendor/model"],
    modal: ["my-model.us-west.modal.direct"], "self-hosted": ["local-model"],
  },
}

async function display(mode: "first" | "model" | "settings" = "first", width = 80, height = 24) {
  const sent: SetupInput[] = []
  const done: SetupResult[] = []
  let cancelled = false
  let sandbox = false
  let refresh: Promise<SetupState> | undefined
  const terminal = await testRender(
    <Setup
      mode={mode}
      initial={mode === "first" ? initial : { ...initial, complete: true, credentials: ["openai"] }}
      request={async (request) => {
        sent.push(request)
        if (request.action === "refresh" && refresh) return refresh
        if (request.action === "verify" && request.key === "invalid") throw new Error("Credential rejected.")
        return { ...initial, complete: true, model: request.model || "first" }
      }}
      onDone={(state) => done.push(state)}
      onCancel={() => { cancelled = true }}
      onSandbox={() => { sandbox = true }}
    />,
    { width, height, exitOnCtrlC: false },
  )
  const wait = (text: string) => terminal.waitForFrame((frame) => frame.includes(text))
  const keys = terminal.mockInput
  return {
    terminal, sent, done, wait, keys,
    cancel: () => cancelled,
    sandbox: () => sandbox,
    delay: (next: Promise<SetupState>) => { refresh = next },
    enter: () => act(async () => { keys.pressEnter(); await Bun.sleep(1) }),
    back: () => act(async () => { keys.pressEscape(); await Bun.sleep(42) }),
    down: () => act(() => keys.pressArrow("down")),
    paste: (value: string) => act(async () => { await keys.pasteBracketedText(value) }),
    async close() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
    },
  }
}

test("setup masks credentials and goes from successful verification directly to execution", async () => {
  const app = await display()
  try {
    await app.wait("OpenAI")
    await app.enter()
    await app.wait("Unverified")
    await app.paste("sec")
    await app.wait("› second")
    await app.enter()
    expect(app.sent).toHaveLength(0)
    await app.wait("API key")
    await app.paste("invalid")
    expect(await app.wait("•••")).not.toContain("invalid")
    await app.enter()
    expect(await app.wait("billable")).toContain("second")
    await app.enter()
    await app.wait("Credential rejected.")
    await app.back()
    await app.wait("API key")
    act(() => app.keys.pressKey("u", { ctrl: true }))
    await app.paste("fixed-private-key")
    await app.enter()
    await app.wait("billable")
    await app.enter()
    expect(await app.wait("› Local")).toContain("Esc back")
    await app.back()
    await app.wait("› second")
    expect(app.sent.at(-1)?.action).toBe("verify")
    await app.enter()
    await app.wait("› Local")
    await app.enter()
    expect(app.sent.at(-1)).toEqual({
      action: "save", provider: "openai", model: "second", key: "fixed-private-key",
      endpoint: "", region: "us-west", execution: "local",
    })
    expect(app.done).toHaveLength(1)
    expect(JSON.stringify(app.done)).not.toContain("fixed-private-key")
  } finally { await app.close() }
})

test("provider switch requires explicit context choice and permits custom IDs", async () => {
  for (const choice of ["continue", "fresh"] as const) {
    const app = await display("model", 120, 40)
    try {
      await app.wait("OpenAI")
      app.down()
      await app.enter()
      await app.wait("Unverified")
      await app.paste("private-alias")
      await app.enter()
      await app.wait("API key")
      await app.paste("personal-token")
      await app.enter()
      await app.wait("billable")
      await app.enter()
      const frame = await app.wait("Start fresh")
      expect(frame).toContain("tool results")
      expect(frame).not.toContain("personal-token")
      expect(app.sent.map(item => item.action)).toEqual(["refresh", "verify"])
      if (choice === "fresh") app.down()
      await app.enter()
      expect(app.done[0].choice).toBe(choice)
      expect(app.sent.at(-1)?.model).toBe("private-alias")
    } finally { await app.close() }
  }
})

test("escaping a pending refresh ignores the stale response and leaves settings unchanged", async () => {
  const app = await display("model")
  try {
    let finish!: (state: SetupState) => void
    app.delay(new Promise(resolve => { finish = resolve }))
    await app.wait("OpenAI")
    await app.enter()
    await app.enter()
    await app.wait("Reuse")
    await app.enter()
    await app.wait("Refreshing")
    await app.back()
    await act(async () => finish(initial))
    expect(await app.wait("API key")).not.toContain("billable")
    expect(app.done).toHaveLength(0)
    expect(app.sent.map(item => item.action)).toEqual(["refresh"])
  } finally { await app.close() }
})

test("settings opens sandbox permissions without changing the model", async () => {
  const app = await display("settings", 48, 16)
  try {
    await app.wait("› Provider and model")
    app.down()
    expect(await app.wait("› Sandbox and upload permissions")).toContain("Enter select")
    await app.enter()
    expect(app.sandbox()).toBe(true)
    expect(app.sent).toEqual([])
    expect(app.done).toEqual([])
  } finally { await app.close() }
})

test("Modal uses the selected region and offers a discovered hostname before any billable request", async () => {
  const app = await display()
  try {
    await app.wait("OpenAI")
    act(() => app.keys.pressArrow("up"))
    act(() => app.keys.pressArrow("up"))
    await app.enter()
    await app.wait("Modal region")
    app.down()
    await app.enter()
    await app.wait("Unverified")
    await app.enter()
    await app.wait("proxy token")
    await app.paste("wk-example.ws-private")
    app.delay(Promise.resolve({ ...initial, catalogs: { modal: ["custom.eu-west.modal.direct"] } }))
    await app.enter()
    const frame = await app.wait("billable")
    expect(frame).toContain("custom.eu-west.modal.direct")
    expect(frame).not.toContain("ws-private")
    expect(app.sent).toHaveLength(1)
    await app.enter()
    await app.wait("› Local")
    expect(app.sent.at(-1)).toMatchObject({ action: "verify", region: "eu-west", model: "custom.eu-west.modal.direct" })
    app.down()
    await app.enter()
    expect(app.sent.at(-1)).toMatchObject({ execution: "microvm" })
    expect(app.sandbox()).toBe(true)
  } finally { await app.close() }
})

test("a bad custom URL stays editable and a manual model remains available after a failed list", async () => {
  const app = await display()
  try {
    await app.wait("OpenAI")
    act(() => app.keys.pressArrow("up"))
    await app.enter()
    await app.wait("API base URL")
    await app.paste("bad-url")
    await app.enter()
    await app.wait("complete HTTP")
    act(() => app.keys.pressKey("u", { ctrl: true }))
    await app.paste("https://server.example/v1")
    await app.enter()
    await app.wait("Unverified")
    await app.paste("custom-model")
    await app.enter()
    await app.wait("Leave blank")
    app.delay(Promise.resolve({ ...initial, notice: "Could not refresh models." }))
    await app.enter()
    expect(await app.wait("Could not refresh models.")).toContain("› custom-model")
    await app.enter()
    expect(app.sent.at(-1)).toMatchObject({ action: "verify", endpoint: "https://server.example/v1", model: "custom-model" })
  } finally { await app.close() }
})
