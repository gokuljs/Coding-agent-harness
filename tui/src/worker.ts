import { parseWorkerEvent, type WorkerEvent, type WorkerRequest } from "./protocol"

export interface WorkerConnection {
  send(request: WorkerRequest): Promise<void>
  close(): Promise<void>
}

export type StartWorker = (
  receive: (event: WorkerEvent) => void,
  disconnected: (reason: string) => void,
  receiveLog: (line: string) => void,
) => WorkerConnection

const MAX_EVENT_LENGTH = 1_000_000
const MAX_LOG_LINE_LENGTH = 512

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

export async function readWorkerLogs(
  stream: ReadableStream<Uint8Array>,
  receive: (line: string) => void,
): Promise<void> {
  let pending = ""
  let truncated = false
  function flush() {
    const line = pending.trimEnd()
    if (line || truncated) receive(truncated ? `${line}…` : line)
    pending = ""
    truncated = false
  }

  for await (const chunk of decodeText(stream)) {
    const parts = chunk.split("\n")
    for (const [index, part] of parts.entries()) {
      const room = MAX_LOG_LINE_LENGTH - pending.length
      pending += part.slice(0, room)
      if (part.length > room) truncated = true
      if (index < parts.length - 1) flush()
    }
  }
  flush()
}

export function workerLauncher(projectRoot: string, workspace: string, demo: boolean): StartWorker {
  return (receive, disconnected, receiveLog) => {
    const cmd = [
      "uv", "run", "--project", projectRoot, "--locked", "coding-agent-worker", "--workspace", workspace,
    ]
    if (demo) cmd.push("--demo")
    const child = Bun.spawn({
      cmd,
      cwd: projectRoot,
      stdin: "pipe",
      stdout: "pipe",
      stderr: "pipe",
    })
    let closing: Promise<void> | undefined
    let pendingSend = Promise.resolve()
    let protocolError = ""
    const stdoutDone = readWorkerEvents(child.stdout, receive).catch((error: unknown) => {
      protocolError = `Worker protocol error. ${errorText(error)}`
      if (child.exitCode === null) child.kill()
    })
    const stderrDone = readWorkerLogs(child.stderr, receiveLog).catch(() => {})
    void (async () => {
      const code = await child.exited
      await Promise.all([stdoutDone, stderrDone])
      if (closing) return
      const status = code === 0 ? "Worker stopped." : `Worker exited with code ${code}.`
      disconnected(protocolError || status)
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
          for (const signal of ["SIGTERM", "SIGKILL"] as const) {
            if (await Promise.race([child.exited.then(() => true), Bun.sleep(500).then(() => false)])) return
            child.kill(signal)
          }
          await child.exited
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
