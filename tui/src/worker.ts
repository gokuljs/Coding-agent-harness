import { existsSync } from "node:fs"
import { homedir } from "node:os"
import { resolve } from "node:path"
import { parseWorkerEvent, type WorkerEvent, type WorkerRequest } from "./protocol"
import { HISTORY_PAGE, type History, type SavedChat } from "./sessions"
import type { SetupState } from "./setup-request"

export interface WorkerConnection {
  send(request: WorkerRequest): Promise<void>
  close(): Promise<void>
}

export type StartWorker = (
  receive: (event: WorkerEvent) => void,
  disconnected: (reason: string) => void,
) => WorkerConnection

const MAX_EVENT_LENGTH = 1_000_000

export async function readWorkerEvents(
  stream: ReadableStream<Uint8Array>,
  receive: (event: WorkerEvent) => void,
): Promise<void> {
  let pending = ""
  for await (const chunk of decodeText(stream)) {
    pending += chunk
    let end = pending.indexOf("\n")
    while (end !== -1) {
      if (end > MAX_EVENT_LENGTH) throw new Error("Worker event exceeds the size limit.")
      const line = pending.slice(0, end)
      pending = pending.slice(end + 1)
      if (line.trim()) receive(parseWorkerEvent(line))
      end = pending.indexOf("\n")
    }
    if (pending.length > MAX_EVENT_LENGTH) throw new Error("Worker event exceeds the size limit.")
  }
  if (pending.trim()) throw new Error("Worker connection ended during an event.")
}

export function workerLauncher(
  projectRoot: string, workspace: string, devLogPath?: string, execution?: string, resume?: string,
): StartWorker {
  return (receive, disconnected) => {
    const cmd = [
      "uv", "run", "--project", projectRoot, "--locked",
      ...(process.env.CIPHER_BROWSER === "1" ? ["--extra", "browser"] : []),
      "coding-agent-worker", "--workspace", workspace,
    ]
    if (execution !== undefined) cmd.push("--execution", execution)
    if (resume !== undefined) cmd.push("--resume", resume)
    const child = Bun.spawn({
      cmd,
      cwd: projectRoot,
      stdin: "pipe",
      stdout: "pipe",
      stderr: devLogPath ? Bun.file(devLogPath) : "pipe",
    })
    let closing: Promise<void> | undefined
    let pendingSend = Promise.resolve()
    let protocolError = ""
    let remoteExecution = execution === "microvm"
    let receivedStatus = false
    let receivedError = false
    // Show only the selected chat's local tail while the worker restores model context.
    if (resume) {
      void historyQuery(projectRoot, workspace, "--preview", resume).then(({ messages }) => {
        if (closing || receivedStatus || receivedError || child.exitCode !== null) return
        if (Array.isArray(messages) && messages.length && messages.every(m =>
          m && (m.role === "user" || m.role === "assistant") && typeof m.text === "string")) {
          receive({ type: "recent_messages", messages })
        }
      }).catch(() => {}) // A preview failure must never block normal replay.
    }
    const stdoutDone = readWorkerEvents(child.stdout, (event) => {
      if (event.type === "execution_mode") remoteExecution = event.mode === "microvm"
      if (event.type === "status") receivedStatus = true
      if (event.type === "error") receivedError = true
      receive(event)
    }).catch((error: unknown) => {
      protocolError = `Worker protocol error. ${errorText(error)}`
      if (child.exitCode === null) child.kill()
    })
    let stderrTail = ""
    const stderr = child.stderr
    const stderrDone = (async () => {
      if (!stderr || typeof stderr === "number") return
      for await (const chunk of decodeText(stderr)) {
        stderrTail = (stderrTail + chunk).slice(-2048)
      }
    })().catch(() => {})
    void (async () => {
      const code = await child.exited
      await Promise.all([stdoutDone, stderrDone])
      if (closing) return
      const status = code === 0 ? "Worker stopped." : `Worker exited with code ${code}.`
      const startupError = code !== 0 && !receivedStatus && !receivedError ? stderrTail.trim() : ""
      disconnected(protocolError || (startupError ? `${status}\n${startupError}` : status))
    })()

    return {
      send(request) {
        const sent = pendingSend.then(async () => {
          if (closing || child.exitCode !== null) throw new Error("Worker connection is closed.")
          child.stdin.write(JSON.stringify(request) + "\n")
          await child.stdin.flush()
        })
        pendingSend = sent.catch(() => {})
        return sent
      },
      close() {
        closing ??= (async () => {
          if (child.exitCode !== null) return
          try {
            child.stdin.end()
          } catch {
            child.kill()
          }
          // Let the worker finalize the tape and flush pending traces before terminating it.
          const gracePeriod = remoteExecution ? 20000 : 3000
          const terminate = setTimeout(() => child.kill("SIGTERM"), gracePeriod)
          const force = setTimeout(() => child.kill("SIGKILL"), gracePeriod + 500)
          try {
            await child.exited
          } finally {
            clearTimeout(terminate)
            clearTimeout(force)
          }
        })()
        return closing
      },
    }
  }
}

async function* decodeText(stream: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const reader = stream.getReader()
  const decoder = new TextDecoder()
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      yield decoder.decode(value, { stream: true })
    }
    yield decoder.decode()
  } finally {
    reader.releaseLock()
  }
}

export function errorText(error: unknown): string {
  return error instanceof Error ? error.message : "Unexpected error."
}

// Overlap the first local title read with terminal startup. A later refresh,
// workspace switch or return from first-time setup must read current history.
export function preloadHistory(load: History, workspace: string,
  status: Promise<Pick<SetupState, "complete" | "sandboxPending" | "sandboxConfigured">>, execution?: string,
): History {
  const state = process.env.XDG_STATE_HOME || resolve(homedir(), ".local", "state")
  if (!existsSync(resolve(state, "cipher", "store", "history.sqlite3"))) return load
  let first: Promise<SavedChat[]> | undefined = load(workspace)
  const discard = () => { first = undefined }
  void first.catch(discard)
  void status.then(setup => {
    if (!setup.complete || setup.sandboxPending || (execution === "microvm" && !setup.sandboxConfigured)) discard()
  }, discard)
  return (folder, offset, toEnd) => {
    if (offset) return load(folder, offset, toEnd)
    const pending = first
    discard()
    return folder === workspace && pending ? pending : load(folder)
  }
}

export async function savedChats(project: string, workspace: string, offset = 0, toEnd = false): Promise<SavedChat[]> {
  const response = await historyQuery(project, workspace, String(toEnd ? -1 : HISTORY_PAGE), String(offset))
  if (response.type !== "sessions" || !Array.isArray(response.items)) throw new Error("History unavailable")
  return response.items
}

async function historyQuery(project: string, workspace: string, ...args: string[]) {
  const python = resolve(project, process.env.UV_PROJECT_ENVIRONMENT || ".venv", "bin/python")
  const child = Bun.spawn({
    cmd: [python, "-I", "-m", "coding_agent.session_history", workspace, ...args],
    // Keep tracing plugins out of this short-lived local title reader.
    env: { ...process.env, PYDANTIC_DISABLE_PLUGINS: "__all__" },
    cwd: project, stdin: "ignore", stdout: "pipe", stderr: "ignore",
  })
  const [code, text] = await Promise.all([child.exited, new Response(child.stdout).text()])
  const response = JSON.parse(text)
  if (code !== 0) throw new Error("History unavailable")
  return response
}

type Preview = (signal: AbortSignal) => Promise<Extract<WorkerEvent, { type: "changes" }>>

export function checkoutPreview(project: string, workspace: string): Preview {
  const python = resolve(project, process.env.UV_PROJECT_ENVIRONMENT || ".venv", "bin/python")
  return async signal => {
    const child = Bun.spawn({
      cmd: [python, "-I", "-m", "coding_agent.checkout_preview", workspace],
      cwd: project, stdin: "ignore", stdout: "pipe", stderr: "ignore", signal,
    })
    const [code, text] = await Promise.all([child.exited, new Response(child.stdout).text()])
    const event = parseWorkerEvent(text)
    if (code !== 0 || event.type !== "changes") throw new Error("Changes unavailable.")
    return event
  }
}

// Showing a diff on launch must never reserve a checkout ahead of a resume.
export function deferredWorker(launch: StartWorker, preview: Preview): StartWorker {
  return (receive, disconnected) => {
    let child: WorkerConnection | undefined
    let reading: AbortController | undefined
    let closed = false
    receive({ type: "status", phase: "idle" })
    return {
      async send(request) {
        if (closed) throw new Error("This session is closed.")
        if (!child && request.type === "changes") {
          if (reading) return
          const controller = reading = new AbortController()
          try {
            const event = await preview(controller.signal)
            if (!controller.signal.aborted) receive(event)
          } catch {
            if (!controller.signal.aborted) receive({ type: "changes", files: [], truncated: false, error: true })
          } finally {
            reading = undefined
          }
          return
        }
        if (!child && request.type === "prepare_workspace_switch") {
          receive({ type: "workspace_switch_ready" })
          return
        }
        reading?.abort()
        child ??= launch(receive, disconnected)
        await child.send(request)
      },
      async close() { closed = true; reading?.abort(); await child?.close() },
    }
  }
}
