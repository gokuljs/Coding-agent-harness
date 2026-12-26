import { useKeyboard } from "@opentui/react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { App } from "./app"
import { Brand } from "./brand"
import { colors, visibleText } from "./display"
import type { ExecutionMode } from "./protocol"
import { Sandbox } from "./sandbox"
import type { SandboxConnection } from "./sandbox-request"
import type { History, WorkerFactory } from "./sessions"
import { checkSettings, Setup, type SetupRequest, type SetupState } from "./setup"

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

function Startup({ error, retry, exit, resetting }: { error: string; retry: () => void; exit: () => void; resetting?: boolean }) {
  useKeyboard(key => {
    key.preventDefault()
    if (key.name === "escape" || key.ctrl && key.name === "c") exit()
    if (error && key.name === "return") retry()
  })
  return (
    <box flexGrow={1} flexDirection="column" backgroundColor={colors.background} paddingX={3} paddingY={1}>
      <Brand />
      <box height={1} />
      <text fg={error ? colors.attention : colors.text}>{error ? visibleText(error)
        : resetting ? "Clearing saved credentials and settings…" : "Checking private settings…"}</text>
      <box flexGrow={1} />
      <text fg={colors.muted}>{error ? "Enter retry   Esc exit" : "Esc exit"}</text>
    </box>
  )
}

export function Bootstrap({ requestFor, workspace, workerFor, execution, connectSandbox, startup, ...props }: BootstrapProps) {
  const request = useMemo(() => requestFor(workspace), [workspace, requestFor])
  const firstCheck = useRef(startup)
  const [attempt, setAttempt] = useState(0)
  const [error, setError] = useState("")
  const [setup, setSetup] = useState<SetupState>()
  const [sandbox, setSandbox] = useState<"configure" | "cancelled">()
  const pending = useRef<AbortController | null>(null)
  const [fresh, setFresh] = useState(false)
  const [chosenMode, setChosenMode] = useState<ExecutionMode>()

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

  async function reset() {
    // Close the live chats and cancel any old model refresh before opening a fresh setup.
    pending.current?.abort()
    const { signal } = pending.current = new AbortController()
    setFresh(true)
    setChosenMode(undefined)
    setSetup(undefined)
    setError("")
    try {
      const initial = await request({ action: "reset" }, signal)
      if (!signal.aborted) setSetup(initial)
    } catch (cause) {
      if (!signal.aborted) setError(cause instanceof Error ? cause.message : "Could not reset Cipher.")
    }
  }

  // Without an explicit override the worker restores a saved chat's own mode
  // or reads the latest preference when a fresh chat sends its first prompt.
  const launch = useCallback<WorkerFactory>((folder, id, mode, eager) =>
    workerFor(folder, id, mode ?? chosenMode ?? execution, eager), [workerFor, chosenMode, execution])

  if (!setup) return <Startup error={error} exit={props.onExit} resetting={fresh} retry={() => {
    if (fresh) return void reset()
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
  return <App {...options} resume={fresh ? undefined : props.resume} onReset={reset} />
}
