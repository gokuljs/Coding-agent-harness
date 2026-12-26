import { statSync } from "node:fs"
import type { TextareaRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { App } from "./app"
import { Brand } from "./brand"
import { colors, visibleText } from "./display"
import { plainYes } from "./reset"
import type { ExecutionMode } from "./protocol"
import { Sandbox } from "./sandbox"
import type { SandboxConnection } from "./sandbox-request"
import type { History, WorkerFactory } from "./sessions"
import { checkSettings, Setup, type SetupRequest, type SetupState } from "./setup"
import type { WorkerConnection } from "./worker"

interface BootstrapProps {
  workspace: string
  workerFor: WorkerFactory
  requestFor: (workspace: string) => SetupRequest
  startup?: ReturnType<typeof checkSettings>
  connectSandbox?: (workspace: string) => SandboxConnection
  history?: History
  resume?: string
  execution?: ExecutionMode
  onExit: () => void
  devLogPath?: string
}

function startDraft(workspace: string) {
  let identity: [string, string] = ["", ""]
  try {
    const { dev, ino } = statSync(workspace, { bigint: true })
    identity = [String(dev), String(ino)]
  } catch { /* Keep typing available, but never send to an unvalidated directory. */ }
  return { text: "", nextText: "", submitted: false, sessions: false, identity }
}

function Startup({ error, retry, exit, resetting, draft }: { draft?: ReturnType<typeof startDraft>; error: string; retry?: () => void; exit: () => void; resetting?: boolean }) {
  const input = useRef<TextareaRenderable>(null)
  const [queued, setQueued] = useState(draft?.submitted)
  const editing = draft && !error && !resetting
  useKeyboard(key => {
    if (editing && key.ctrl && key.name === "b") draft.sessions = !draft.sessions
    else if (editing && key.name !== "escape" && !(key.ctrl && key.name === "c")) return
    key.preventDefault()
    if (resetting && !error) return
    if (key.name === "escape" || key.ctrl && key.name === "c") exit()
    if (error && (resetting ? plainYes(key) : key.name === "return")) retry?.()
  })
  return (
    <box flexGrow={1} flexDirection="column" backgroundColor={colors.background} paddingX={3} paddingY={1}>
      <Brand />
      <box height={1} />
      <text fg={error ? colors.attention : colors.text}>{error ? visibleText(error)
        : resetting ? "Stopping workers and clearing local data…" : "Checking private settings…"}</text>
      <box flexGrow={1} />
      {editing && queued && <text height={1} fg={colors.accent} truncate>Queued · {visibleText(draft.text)}</text>}
      {editing && <box flexDirection="row" backgroundColor={colors.panel} padding={1}>
        <text fg={colors.accent}>■ </text>
        <textarea ref={input} focused flexGrow={1} height={1} textColor={colors.text} cursorColor={colors.accent}
          initialValue={draft.submitted ? draft.nextText : draft.text} placeholder="Message Cipher…"
          onContentChange={() => {
            if (input.current) draft[draft.submitted ? "nextText" : "text"] = input.current.plainText
          }}
          keyBindings={[{ name: "return", action: "submit" }, { name: "enter", action: "submit" },
            { name: "return", shift: true, action: "newline" }]}
          onSubmit={() => {
            const text = input.current?.plainText.trim()
            if (!text || text.startsWith("/") || draft.submitted) return
            draft.text = text
            draft.submitted = true
            input.current?.setText("")
            setQueued(true)
          }} />
      </box>}
      {(!resetting || error) && <text fg={colors.muted}>
        {error && retry && (resetting ? "y retry reset   " : "Enter retry   ")}Esc exit
      </text>}
    </box>
  )
}

export function Bootstrap({ requestFor, workspace, workerFor, execution, connectSandbox, startup, ...props }: BootstrapProps) {
  const request = useMemo(() => requestFor(workspace), [workspace, requestFor])
  const draft = useMemo(() => startDraft(workspace), [workspace])
  const firstCheck = useRef(startup)
  const [attempt, setAttempt] = useState(0)
  const [error, setError] = useState("")
  const [setup, setSetup] = useState<SetupState>()
  const [sandbox, setSandbox] = useState<"configure" | "cancelled">()
  const pending = useRef<AbortController | null>(null)
  const [fresh, setFresh] = useState(false)
  const [chosenMode, setChosenMode] = useState<ExecutionMode>()
  const workers = useRef(new Set<WorkerConnection>())
  const retryReset = useRef<SetupRequest | undefined>(undefined)

  useEffect(() => {
    const { controller, status } = firstCheck.current ?? checkSettings(request)
    firstCheck.current = undefined
    pending.current = controller
    const { signal } = controller
    async function check() {
      let initial: SetupState
      try {
        initial = await status
      } catch (cause) {
        if (!signal.aborted) setError(cause instanceof Error ? cause.message : "Could not read private settings.")
        return
      }
      if (signal.aborted) return
      // A resume has its own saved execution mode, independent of the new-chat default.
      const needsImage = initial.sandboxPending || (execution === "microvm" && initial.sandboxConfigured === false)
      if (initial.complete && needsImage && !props.resume && execution !== "local") {
        setSandbox("configure")
      }
      setSetup(initial)
      if (!initial.complete) return

      // Keep chat interactive even when model discovery is slow or unsupported.
      const refreshed = await request({ action: "refresh" }, signal).catch(() => undefined)
      if (signal.aborted || !refreshed || refreshed.notice || refreshed.provider !== initial.provider ||
          refreshed.region !== initial.region || refreshed.endpoint !== initial.endpoint) return
      setSetup(current => current === initial ? { ...initial, catalogs: refreshed.catalogs } : current)
    }
    void check()
    return () => pending.current?.abort()
  }, [request, attempt, execution, props.resume])

  async function reset(confirmed: SetupRequest) {
    retryReset.current = undefined
    pending.current?.abort()
    const { signal } = pending.current = new AbortController()
    draft.text = draft.nextText = ""
    draft.submitted = draft.sessions = false
    setFresh(true)
    setChosenMode(undefined)
    setSetup(undefined)
    setError("")
    const stopped = await Promise.allSettled([...workers.current].map(worker => worker.close()))
    if (signal.aborted) return
    if (stopped.some(result => result.status === "rejected")) {
      setError("Reset cancelled. A worker could not stop. Exit and restart Cipher before trying /reset again.")
      return
    }
    try {
      const initial = await confirmed({ action: "reset" }, signal)
      if (!signal.aborted) setSetup({ ...initial, complete: false })
    } catch (cause) {
      if (signal.aborted) return
      retryReset.current = confirmed
      setError(cause instanceof Error ? cause.message : "Could not reset Cipher.")
    }
  }

  // Without an explicit override the worker restores a saved chat's own mode
  // or reads the latest preference when a fresh chat sends its first prompt.
  const launch = useCallback<WorkerFactory>((folder, id, mode, eager) => {
    const start = workerFor(folder, id, mode ?? chosenMode ?? execution, eager)
    return (receive, disconnect) => {
      // Include previously closed chats still flushing a checkpoint. Unmount
      // and reset must wait for the same shutdown, with no late UI callbacks.
      let closing: Promise<void> | undefined
      let disconnected = false
      const worker: WorkerConnection = {
        send: input => closing || disconnected ? Promise.reject(new Error("Worker stopped.")) : child.send(input),
        close: () => closing ??= Promise.resolve().then(() => child.close()).then(() => {
          workers.current.delete(worker)
        }),
      }
      const child = start(event => {
        if (!closing && !disconnected) receive(event)
      }, reason => {
        if (closing || disconnected) return
        disconnected = true
        workers.current.delete(worker)
        disconnect(reason)
      })
      if (!disconnected) workers.current.add(worker)
      return worker
    }
  }, [workerFor, chosenMode, execution])

  if (!setup && fresh) return <Startup error={error} exit={props.onExit} resetting
    retry={retryReset.current ? () => retryReset.current && void reset(retryReset.current) : undefined} />
  if (!setup) return <Startup draft={draft} error={error} exit={props.onExit} retry={() => {
    setError("")
    setAttempt(previous => previous + 1)
  }} />

  if (sandbox === "cancelled") return <Startup
    error="Sandbox setup is unfinished. Choose Local or confirm an AWS deployment to continue."
    retry={() => setSandbox("configure")} exit={props.onExit} />

  if (sandbox === "configure") return <Sandbox workspace={workspace} connect={connectSandbox}
    onClose={() => setSandbox("cancelled")}
    onSaved={mode => {
      if (execution) setChosenMode(mode)
      setSetup({ ...setup, execution: mode, sandboxPending: false })
      setSandbox(undefined)
    }} />

  if (!setup.complete) return <Setup mode="first" initial={setup} request={request}
    onDone={result => {
      if (result.execution === "microvm" || execution === "microvm" && !result.sandboxConfigured) setSandbox("configure")
      setSetup(result)
    }}
    onCancel={props.onExit} onSandbox={() => setSandbox("configure")} />

  const options = { ...props, workspace, workerFor: launch, requestFor, setup }
  return <App {...options} initialDraft={!fresh && (draft.text || draft.sessions) ? draft : undefined} resume={fresh ? undefined : props.resume} onReset={reset} />
}
