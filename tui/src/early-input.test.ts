import { expect, test } from "bun:test"
import { statSync } from "node:fs"
import { captureInput, startDraft } from "./early-input"

function capture() {
  const draft = startDraft(process.cwd())
  const frames: string[] = []
  let exits = 0
  const input = captureInput(draft, line => frames.push(line), () => { exits++ })
  return {
    draft, frames, exits: () => exits, close: () => input.close(),
    type: (text: string) => input.write(Buffer.from(text)),
    write: (bytes: Uint8Array) => input.write(bytes),
  }
}

test("the first keystroke is visible immediately and Backspace edits the launch draft", () => {
  const ui = capture()
  try {
    const { dev, ino } = statSync(process.cwd(), { bigint: true })
    expect(ui.draft.identity).toEqual([String(dev), String(ino)])
    ui.type("z")
    expect(ui.frames.at(-1)).toContain("z")
    ui.type("ebrx")
    ui.type("\x7f")
    ui.type("a")
    expect(ui.draft.text).toBe("zebra")
    expect(ui.frames.at(-1)).toContain("zebra")
    expect(ui.draft.submitted).toBe(false)
  } finally { ui.close() }
})

test("Enter queues one prompt and later typing stays in a separate draft", () => {
  const ui = capture()
  try {
    ui.type("\r")
    expect(ui.draft.submitted).toBe(false)
    ui.type("first\rsecond")
    expect(ui.draft).toMatchObject({ submitted: true, text: "first", nextText: "second" })
    ui.type("\x7f")
    ui.type("d\r")
    expect(ui.draft).toMatchObject({ submitted: true, text: "first", nextText: "second" })
  } finally { ui.close() }
})

test("Ctrl+B toggles the chat list without modifying input and Ctrl+C exits", () => {
  const ui = capture()
  try {
    ui.type("draft\x02")
    expect(ui.draft.sessions).toBe(true)
    ui.type("x\r")
    expect(ui.draft).toMatchObject({ text: "draft", submitted: false })
    ui.type("\x02")
    expect(ui.draft.sessions).toBe(false)
    expect(ui.exits()).toBe(0)
    ui.type("\x03ignored\r")
    expect(ui.exits()).toBe(1)
    expect(ui.draft).toMatchObject({ text: "draft", submitted: false })
  } finally { ui.close() }
})

test("handoff to the full TUI stops early input from capturing any more keys", () => {
  const ui = capture()
  ui.type("draft")
  ui.close()
  ui.type("late\r\x03")
  expect(ui.frames).toEqual(["draft"])
  expect(ui.draft).toMatchObject({ text: "draft", submitted: false })
  expect(ui.exits()).toBe(0)
})

test("bracketed multiline paste stays editable until a separate Enter", () => {
  const ui = capture()
  try {
    ui.type("\x1b[200~first line\n")
    expect(ui.draft.submitted).toBe(false)
    ui.type("second line\x1b[201~")
    expect(ui.draft).toMatchObject({ text: "first line\nsecond line", submitted: false })
    ui.type("\r")
    expect(ui.draft).toMatchObject({ text: "first line\nsecond line", submitted: true })
  } finally { ui.close() }
})

test("split UTF-8 input keeps whole characters across byte boundaries", () => {
  const ui = capture()
  try {
    const text = "café 界 🐍"
    for (const byte of Buffer.from(text)) ui.write(Uint8Array.of(byte))
    expect(ui.draft.text).toBe(text)
    ui.type("\x7f")
    expect(ui.draft.text).toBe("café 界 ")
  } finally { ui.close() }
})

test("slash commands are held for the full application and never queued as prompts", () => {
  const ui = capture()
  try {
    ui.type("/reset\r")
    expect(ui.draft).toMatchObject({ text: "/reset", submitted: false, nextText: "" })
    expect(ui.exits()).toBe(0)
  } finally { ui.close() }
})
