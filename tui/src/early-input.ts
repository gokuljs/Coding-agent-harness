import { statSync } from "node:fs"
import { emitKeypressEvents, type Key } from "node:readline"
import { PassThrough } from "node:stream"

export function startDraft(workspace: string) {
  let identity: [string, string] = ["", ""]
  try {
    const { dev, ino } = statSync(workspace, { bigint: true })
    identity = [String(dev), String(ino)]
  } catch { /* Keep typing available, but never send to an unvalidated directory. */ }
  return { text: "", nextText: "", submitted: false, sessions: false, identity }
}

// Use the standard terminal key decoder until the OpenTUI renderer owns stdin.
// This buffer only ever becomes a composer draft, never a setup or approval key.
export function captureInput(draft: ReturnType<typeof startDraft>, draw: (line: string) => void, exit: () => void) {
  const keys = new PassThrough()
  let paste = false
  let pasted: (() => void) | undefined
  let closed = false
  let at = 0
  emitKeypressEvents(keys)
  keys.on("keypress", (char: string | undefined, key: Key) => {
    if (closed) return
    if (key.name === "paste-start") { paste = true; return }
    if (key.name === "paste-end") { paste = false; pasted?.(); return }
    if (!paste && key.ctrl && key.name === "c") { closed = true; exit(); return }
    if (!paste && key.ctrl && key.name === "b") { draft.sessions = !draft.sessions; return }
    if (draft.sessions) return
    const field = draft.submitted ? "nextText" : "text"
    const line = draft[field]
    const left = line.slice(0, at)
    const right = line.slice(at)
    if (!paste && (key.name === "enter" || key.name === "return")) {
      if (draft.submitted || !line.trim() || line.trimStart().startsWith("/")) return
      draft.submitted = true
      at = 0
      return
    }
    if (!paste && key.name === "left") at -= left.match(/.$/su)?.[0].length ?? 0
    else if (!paste && key.name === "right") at += right.match(/^./su)?.[0].length ?? 0
    else if (!paste && key.name === "backspace") {
      const kept = left.replace(/.$/su, "")
      draft[field] = kept + right
      at = kept.length
    } else if (char && (paste || !(key.ctrl || key.meta)) && line.length < 250_000) {
      const text = char.replace(/\r/g, "\n").replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "")
      draft[field] = left + text + right
      at += text.length
    }
  })
  return {
    write(bytes: Uint8Array) {
      if (closed) return
      keys.write(bytes)
      if (!closed) draw(draft.submitted ? draft.nextText : draft.text)
    },
    finishPaste: () => paste ? new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("Incomplete paste. Restart Cipher and paste again.")), 10000)
      pasted = () => { clearTimeout(timer); resolve() }
    }) : undefined,
    close() {
      closed = true
      keys.removeAllListeners("keypress")
      keys.destroy()
    },
  }
}

export function earlyInput(workspace: string) {
  const draft = startDraft(workspace)
  const { stdin, stdout } = process
  const raw = stdin.isRaw
  let visible = false
  let cancelled = false
  const editor = captureInput(draft, line => {
    const width = Math.max(1, (stdout.columns || 80) - 8)
    let text = line.replace(/[\p{Cc}\p{Cf}]/gu, " ")
    if (!text) text = draft.submitted ? "Queued" : "Message Cipher…"
    text = text.slice(-width)
    while (Bun.stringWidth(text) > width) text = text.slice(1)
    if (!visible) stdout.write("\x1b[?1049h\x1b[2J")
    visible = true
    stdout.write(`\x1b[${Math.max(1, (stdout.rows || 24) - 2)};3H\x1b[2K\x1b[38;5;208m■ \x1b[0m${text}`)
  }, () => { cancelled = true })
  stdin.setRawMode(true)
  stdout.write("\x1b[?2004h")
  stdin.on("data", editor.write)
  return {
    draft,
    finishPaste: editor.finishPaste,
    stop() {
      stdin.off("data", editor.write)
      stdin.pause()
      editor.close()
      stdout.write("\x1b[?2004l" + (visible ? "\x1b[?1049l" : ""))
      stdin.setRawMode(!!raw)
      return cancelled
    },
  }
}
