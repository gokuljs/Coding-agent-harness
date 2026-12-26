import { MouseButton, type ScrollBoxRenderable, type TextareaRenderable } from "@opentui/core"
import { useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useEffect, useMemo, useReducer, useRef, useState } from "react"
import { AgentInspector, AgentRail, AgentSummary, updateAgent, usageDetails } from "./agents"
import { ActivityHistory } from "./activity"
import { contextDetails } from "./context"
import { SessionHeader, type SessionClock, type WorkerStatus } from "./header"
import { colors, visibleText } from "./display"
import { commands, parseSubmission, type Agent, type Approval, type ContextUsage, type ExecutionMode, type SandboxStatus, type SessionUsage, type StageStarted, type Verification, type WorkerEvent } from "./protocol"
import { errorText, type StartWorker, type WorkerConnection } from "./worker"
import { Changes } from "./changes"
import { ActivityLine, transcriptRows } from "./transcript"
import { SessionList, chatName, updateChat, type Chat, type History, type SavedChat, type WorkerFactory } from "./sessions"
import { resolveWorkspace } from "./workspace"
import { Setup, type SetupRequest, type SetupResult, type SetupState } from "./setup"
import { Sandbox } from "./sandbox"
import { WelcomeArt, Identity, WelcomeFooter } from "./welcome"
import { Mentions, useMentions } from "./mentions"

type Preferences = "settings" | "model" | "sandbox" | "reset"

function resetBlocker(chats: Chat[]) {
  for (const chat of chats) {
    if (chat.approval) return "Resolve pending approvals before resetting. Use Ctrl+B to switch chats."
    if (chat.status !== "idle" && chat.status !== "disconnected") return "Finish or cancel running tasks before resetting. Check Ctrl+B for busy chats."
    if (chat.pending) return "Review pending suggestions with /memory before resetting. Use Ctrl+B to switch chats."
    if (chat.review) return "Review pending patches with /apply or close the affected chat before resetting."
    if (chat.merge && chat.merge !== "integrated") return "Finish pending merges or close the affected chat before resetting."
  }
}

const composerHint = "Message cipher · " + commands.map((command) => "/" + command).join(" ") + " /keep <name> /agents /cancel /workspace"
const exitChoices = ["Review memories", "Discard and exit", "Cancel"]

function memoryReview(name?: string) {
  switch (name) {
    case "save_memory": return { title: "Save project memory", no: "Reject", yes: "Save locally" }
    case "discard_memory": return { title: "Discard suggestions", no: "Keep pending", yes: "Discard" }
    case "retry_extraction": return { title: "Memory extraction failed", no: "Skip", yes: "Retry" }
    case "retry_save": return { title: "Memory save failed", no: "Discard unsaved", yes: "Retry" }
  }
}

type StageFinish = Pick<Extract<WorkerEvent, { type: "stage_finished" }>, "duration_ms" | "outcome">
type StageEntry = {
  type: "stage"
  id: string
  kind: StageStarted["kind"]
  label: string
  startedAt: number
  finished?: StageFinish
}
type Entry = { type: "message" | "context"; label: string; text: string; color: string } | StageEntry
type Focus = "composer" | "review" | "transcript" | "agents"
type ReviewChoice = "deny" | "once" | "all" | "back" | "confirmTrust"
type ReviewAction = ReviewChoice | "trust"

interface AppProps {
  previewBanner?: string
  initialPanels?: boolean
  setup?: SetupState
  requestFor?: (folder: string) => SetupRequest
  workspace: string
  workerFor: WorkerFactory
  history?: History
  resume?: string
  onExit: () => void
  onReset?: () => void
  devLogPath?: string
}

export function App({ previewBanner, workspace, resume, workerFor, history, devLogPath, onExit, onReset, setup, requestFor, initialPanels = true }: AppProps) {
  const { width, height } = useTerminalDimensions()
  const sequence = useRef(0)
  const [sessions, showSessions] = useState(initialPanels)
  const [historyVersion, refreshHistory] = useReducer(value => value + 1, 0)
  const [diff, showDiff] = useState(initialPanels)
  const [panel, focus] = useState<"sessions" | "changes" | "chat">("chat")
  const [lastSide, last] = useState<"sessions" | "changes">("sessions")
  const [cursor, setCursor] = useState<string>()
  const [confirm, setConfirm] = useState<{ chat?: Chat; text: string } | null>(null)
  const [execution, setExecution] = useState<ExecutionMode>()
  const [chats, setChats] = useState<Chat[]>(() => [open(workspace, resume)])
  const [selected, setSelected] = useState(chats[0].key)
  const active = chats.find(c => c.key === selected) ?? chats[0]
  const [edited, setEdited] = useState<SetupState>()
  const [modal, configure] = useState<Preferences>()
  const resetBlocked = modal === "reset" && resetBlocker(chats)
  const [notice, setNotice] = useState("")
  const preferences = edited ?? setup
  const request = useMemo(() => requestFor?.(active.folder), [requestFor, active.folder])
  const busy = !!active.approval || (active.status !== "idle" && active.status !== "disconnected")
  const background = chats.filter(c => c !== active && c.approval).length
  const two = width >= 110
  const side = panel === "chat" ? lastSide : panel
  const left = sessions && (!diff || two || side === "sessions")
  const right = diff && (!sessions || two || side === "changes")
  const full = width < 68 && panel !== "chat"
  const listWidth = !left ? 0 : full ? width : width < 68 ? 0 :
    Math.min(36, width - 44, Math.max(30, Math.round(width * 0.22)))
  const changesWidth = !right ? 0 : full ? width : width < 68 ? 0 :
    Math.min(86, width - listWidth - 44, Math.max(36, Math.round(width * (left ? 0.31 : 0.38))))
  const bodyHeight = height - Number(!!previewBanner) - Number(!!notice) - Number(!!confirm || !!background)
  const latestExit = useRef<(ready?: number) => void>(() => {})
  latestExit.current = exit

  function update(key: number, get: (chat: Chat) => Partial<Chat> | undefined) {
    setChats(rows => rows.map(row => {
      if (row.key !== key) return row
      const next = get(row)
      return next ? { ...row, ...next } : row
    }))
  }

  function open(project: string, id?: string, folder = project, mode?: ExecutionMode, reviewed?: SetupState, eager = false): Chat {
    const key = ++sequence.current
    const launch = workerFor(folder, id, mode ?? (id ? undefined : execution), eager)
    return {
      key, project, folder, id, label: "", status: "starting", mode,
      updatedAt: id ? undefined : Date.now() / 1000,
      start(receive, disconnect) {
        const connection = launch(event => {
          update(key, c => updateChat(c, event))
          if (event.type === "merge_state" && event.state === "integrated") {
            setChats(rows => {
              const child = rows.find(row => row.key === key)
              return rows.map(row => row !== child && row.folder === child?.project
                ? { ...row, changes: undefined, merged: (row.merged ?? 0) + 1 } : row)
            })
          }
          receive(event)
        }, reason => {
          update(key, () => ({ status: "disconnected", approval: undefined, worker: undefined }))
          disconnect(reason)
        })
        update(key, () => ({ worker: connection }))
        if (reviewed) {
          const { provider, model, endpoint, region } = reviewed
          void connection.send({ type: "bind_model", provider, model, endpoint, region })
            .catch(() => setNotice("Could not start the new chat. Check /model."))
        }
        return connection
      },
    }
  }

  function select(item?: Chat | SavedChat) {
    let target = item && "key" in item ? item :
      item && chats.find(c => c.id === item.id && c.status !== "disconnected")
    if (!target) {
      const next = item && !("key" in item)
        ? { ...open(item.original_workspace, item.id, item.workspace), label: item.title ?? "", updatedAt: item.updated_at }
        : open(active.project, undefined, active.project, execution, undefined, true)
      setChats(prev => [
        ...prev.filter(chat => !next.id || chat.id !== next.id || chat.status !== "disconnected"),
        next,
      ])
      target = next
    }
    setSelected(target.key)
    focus("chat")
  }

  function saved({ choice, ...state }: SetupResult) {
    setEdited(state)
    configure(undefined)
    const failed = () => setNotice("Worker unavailable. Saved preferences apply to new chats.")
    if (!choice) {
      for (const chat of chats) {
        if (chat.id) void chat.worker?.send({ type: "tracing_changed", enabled: state.tracing }).catch(failed)
      }
      setNotice(state.tracing ? "Logfire starts in new chats." : "Tracing off. Usage stays local.")
      return
    }
    const { provider, model, endpoint, region } = state
    if (active.id) void active.worker?.send({ type: "switch_model", provider, model, endpoint, region, choice }).catch(failed)
    if (choice === "fresh" || active.status === "disconnected") {
      const next = open(active.project, undefined, active.project, execution, state)
      setChats(rows => [...rows, next])
      setSelected(next.key)
    } else if (!active.id) {
      void active.worker?.send({ type: "bind_model", provider, model, endpoint, region }).catch(failed)
    }
  }

  function toggleSessions() {
    last("sessions")
    const closing = sessions && panel === "sessions"
    if (!listWidth) refreshHistory()
    showSessions(!closing)
    focus(closing ? "chat" : "sessions")
    setCursor(undefined)
  }

  function toggleDiff() {
    last("changes")
    const closing = diff && panel === "changes"
    showDiff(!closing)
    focus(closing ? "chat" : "changes")
  }

  function exit(ready?: number) {
    if (previewBanner) return onExit()
    const risky = chats.find(c => c.review || c.mode === "microvm" || (c.key !== ready &&
      (c.approval || c.status === "model" || c.status === "tool" || (c !== active && c.pending))))
    if (risky) {
      setConfirm({ text: `Exit all sessions? ${chatName(risky)} may lose running work or unapplied changes.` })
    } else onExit()
  }

  function close(chat: Chat) {
    setConfirm({ chat, text: `Close ${chatName(chat)}? Running work and unapplied changes will be lost.` })
  }

  useKeyboard(key => {
    if (modal === "reset") {
      key.preventDefault()
      if (key.name === "y" && !key.ctrl && !key.meta && !key.shift && !resetBlocked) {
        configure(undefined)
        onReset?.()
      } else if (["escape", "f3", "n", "return", "enter"].includes(key.name) || (key.ctrl && key.name === "c")) {
        configure(undefined)
      }
      return
    }
    if (modal) return
    if (confirm) {
      key.preventDefault()
      if (key.name === "escape" || key.name === "n") setConfirm(null)
      if (key.name === "y") {
        const chat = confirm.chat
        setConfirm(null)
        if (!chat) return onExit()
        // Unmounting Session closes its connection. Do not replace live rows
        // with a stale snapshot after waiting for a background worker to stop.
        const remaining = chats.filter(c => c.key !== chat.key)
        if (chat.id) refreshHistory()
        if (!remaining.length) remaining.push(open(chat.project))
        setChats(remaining)
        if (selected === chat.key) setSelected(remaining[0].key)
        setCursor(undefined)
      }
      return
    }
    if (key.ctrl && key.name === "n") {
      key.preventDefault()
      select()
    } else if (key.ctrl && key.name === "b") {
      key.preventDefault()
      toggleSessions()
    } else if (key.ctrl && key.name === "g") {
      key.preventDefault()
      toggleDiff()
    } else if (panel !== "chat") {
      if (key.name === "escape" || key.name === "f3" || key.name === "tab") {
        key.preventDefault()
        if (key.name === "tab" && listWidth && changesWidth &&
            (panel === "sessions" ? key.shift : !key.shift)) {
          focus(panel === "sessions" ? "changes" : "sessions")
        } else focus("chat")
      } else if (key.ctrl && key.name === "c") {
        key.preventDefault()
        exit()
      }
    }
  })

  return <box width="100%" height="100%" flexDirection="column" backgroundColor={colors.background}>
    {modal === "reset" && <box flexGrow={1} flexDirection="column" paddingX={2} paddingY={1} gap={1}>
      <text fg={colors.attention}><b>Reset Cipher settings?</b></text>
      <text fg={colors.text}>
        {"This clears Cipher’s saved credentials and settings, then reopens setup.\n"}
        {"All open chats stop. Unsent drafts and unapplied changes may be lost.\n"}
        {"You keep saved chats, shell variables and .env files."}
      </text>
      {resetBlocked && <text fg={colors.attention}>{resetBlocked}</text>}
      <text fg={colors.accent} flexShrink={0}>{resetBlocked ? "Esc cancel" : "Enter or Esc cancel    y reset"}</text>
    </box>}
    {modal === "sandbox" && <Sandbox workspace={active.folder} originalWorkspace={active.project} busy={busy}
      onClose={() => configure(undefined)} onSaved={mode => {
        if (preferences) setEdited({ ...preferences, execution: mode })
        setExecution(mode)
        configure(undefined)
        const next = open(active.project, undefined, active.project, mode)
        if (active.id || active.status === "disconnected" || active.mode) {
          setChats(rows => [...rows, next])
          setNotice("Opened a new chat. The original chat and any pending patch remain in Sessions.")
        } else setChats(rows => rows.map(row => row === active ? next : row))
        setSelected(next.key)
      }} />}
    {(modal === "settings" || modal === "model") && preferences && request &&
      <Setup mode={modal} initial={preferences} request={request} onDone={saved}
        onCancel={() => configure(undefined)} onSandbox={() => configure("sandbox")} />}
    <box visible={!modal} flexDirection="column" flexGrow={1} minHeight={0}>
      {previewBanner && <text height={1} flexShrink={0} paddingX={1} fg={colors.muted} truncate wrapMode="none">{previewBanner}</text>}
      {notice && <text fg={colors.muted} truncate>{notice}</text>}
      {confirm && <text fg={colors.attention}>{visibleText(confirm.text)} · y confirm · Esc cancel</text>}
      {!!background && !confirm && <text fg={colors.attention}>! {background} waiting for approval · Ctrl+B Sessions</text>}
      <box flexDirection="row" flexGrow={1} minHeight={0}>
        <SessionList key={active.project} chats={chats} active={active} focused={panel === "sessions" && !confirm && !modal}
          disabled={!!confirm || !!modal} historyVersion={historyVersion}
          width={listWidth} height={bodyHeight} history={history} cursor={cursor} setCursor={setCursor} select={select} close={close} />
        {chats.map(c => (
          <box key={c.key} visible={!full && c === active} flexGrow={1} minWidth={0} height="100%"
            onMouseDown={() => { if (!confirm && !modal) focus("chat") }}>
            <Session chatKey={c.key} offline={!!previewBanner} workspace={c.folder} height={bodyHeight} startWorker={c.start} devLogPath={devLogPath} merged={c.merged}
              enabled={c === active && panel === "chat" && !confirm && !modal} width={Math.max(1, width - listWidth - changesWidth)}
              preferences={preferences} onConfig={mode => {
                if (previewBanner) throw new Error("Settings are unavailable in the offline preview.")
                if (mode === "reset") {
                  if (!onReset) throw new Error("Restart Cipher to reset settings.")
                  const blocker = resetBlocker(chats)
                  if (blocker) throw new Error(blocker)
                  setNotice("")
                  configure("reset")
                  return
                }
                if (!preferences || !request) throw new Error("Restart Cipher to open preferences.")
                if (mode !== "sandbox" && busy) throw new Error("Wait until this chat is idle to change settings.")
                setNotice("")
                configure(mode)
              }}
              onSessions={toggleSessions} onChanges={toggleDiff} hasList={!!listWidth} hasChanges={!!changesWidth} onExit={ready => latestExit.current(ready ? c.key : undefined)}
              onSwitch={folder => {
                const next = open(folder)
                setChats(prev => prev.map(item => item.key === c.key ? next : item))
                setSelected(next.key)
              }} />
          </box>
        ))}
        {changesWidth > 0 && <Changes key={active.key} chat={active} width={changesWidth} height={bodyHeight}
          onFocus={() => { if (!confirm && !modal) { last("changes"); focus("changes") } }}
          focused={panel === "changes" && !confirm && !modal} />}
      </box>
    </box>
  </box>
}

interface SessionProps {
  chatKey: number
  offline: boolean
  height: number
  merged?: number
  preferences?: SetupState
  onConfig: (mode: Preferences) => void
  workspace: string
  devLogPath?: string
  enabled: boolean
  width: number
  hasList: boolean
  hasChanges: boolean
  onChanges: () => void
  startWorker: StartWorker
  onSwitch: (workspace: string) => void
  onSessions: () => void
  onExit: (ready?: boolean) => void
}

function Session({ chatKey, offline, workspace, startWorker, onSwitch, onExit, devLogPath, enabled, width, height, hasList, hasChanges,
  onSessions, onChanges, onConfig, preferences, merged }: SessionProps) {
  const renderer = useRenderer()
  const composer = useRef<TextareaRenderable>(null)
  const transcript = useRef<ScrollBoxRenderable>(null)
  const preview = useRef<ScrollBoxRenderable>(null)
  const connection = useRef<WorkerConnection>(null)
  const destination = useRef<string | null>(null)
  const [switching, setSwitching] = useState(false)
  const [confirmWorkspace, setConfirmWorkspace] = useState<string | null>(null)
  const hasRun = useRef(false)
  const awaitingContext = useRef(false)
  const reviewActionSent = useRef<string | null>(null)
  const pressedChoice = useRef<ReviewAction | null>(null)
  const previousFocus = useRef<Focus>("composer")
  const agentOrigin = useRef<Focus>("composer")
  const [agents, setAgents] = useState<Agent[]>([])
  const [usage, setUsage] = useState<SessionUsage | null>(null)
  const [agentOpen, setAgentOpen] = useState(false)
  const [selectedAgent, setSelectedAgent] = useState<string | null>(null)
  const [entries, setEntries] = useState<Entry[]>(() => devLogPath
    ? [{ type: "message", label: "Backend log", text: devLogPath, color: colors.muted }]
    : [])
  const [showDetails, setShowDetails] = useState(false)
  const summary = useMemo(() => transcriptRows(entries), [entries])
  const rows = showDetails ? entries : summary
  const hasDetails = summary.some(row => row.type === "activity")
  const [status, setStatus] = useState<WorkerStatus>("starting")
  const [clock, setClock] = useState<SessionClock>(() => ({ start: performance.now() }))
  const [history] = useState(() => new ActivityHistory(clock.start))
  const [sandbox, setSandbox] = useState<SandboxStatus>("pending")
  const [context, setContext] = useState<ContextUsage | null>(null)
  const [verification, setVerification] = useState<Verification | null>(null)
  const [pending, setPending] = useState(0)
  const [exitChoice, setExitChoice] = useState<number | null>(null)
  const choosingExit = exitChoice !== null
  const [executionMode, setExecutionMode] = useState<ExecutionMode | null>(null)
  const [connected, setConnected] = useState(false)
  const [approval, setApproval] = useState<Approval | null>(null)
  const [approveAll, setApproveAll] = useState(false)
  const memory = memoryReview(approval?.name)
  const checking = verification?.status === "running" && !approval && connected
  const [approvalChoice, setApprovalChoice] = useState<ReviewChoice>("deny")
  const [reviewFeedback, setReviewFeedback] = useState<string | null>(null)
  const [focus, setFocus] = useState<Focus>("composer")

  const allowAll = approval?.allow_all && executionMode !== "microvm" && !memory &&
    approval.name !== "apply_patch" && approval.name !== "merge_conflict"
  const canTrust = approval?.name === "verification"
  const confirmingTrust = canTrust && (approvalChoice === "back" || approvalChoice === "confirmTrust")
  const choices: ReviewChoice[] = confirmingTrust
    ? ["back", "confirmTrust"]
    : allowAll ? ["deny", "once", "all"] : ["deny", "once"]
  const labels: Record<ReviewChoice, string> = {
    deny: memory?.no ?? "Deny",
    once: memory?.yes ?? (approval?.name === "upload_project" ? "Allow project"
      : approval?.name === "merge_conflict" ? "Merge locally"
      : approval?.name === "apply_patch" ? "Apply locally" : "Approve once"),
    all: "Approve all",
    back: "Back",
    confirmTrust: "Trust command",
  }
  const stacked = choices.reduce((total, choice) => total + labels[choice].length + 4, 0) > width
  const surfaces: Focus[] = ["composer"]
  if (approval) surfaces.push("review")
  if (agents.length || agentOpen) surfaces.push("agents")
  surfaces.push("transcript")
  const activeFocus = surfaces.includes(focus) ? focus : surfaces.includes(previousFocus.current) ? previousFocus.current : "composer"
  const agentsFocused = enabled && !choosingExit && activeFocus === "agents"
  const inspecting = agentsFocused && agentOpen

  function resetAgents() {
    setAgents([])
    setSelectedAgent(null)
    setAgentOpen(false)
  }

  function addEntry(label: string, text: string, color = colors.muted) {
    setEntries((current) => [...current, { type: "message", label, text, color }])
  }

  useEffect(() => {
    if (!merged) return
    setVerification(null)
    addEntry("Local merge", "Another session updated this checkout. Use /verify to check the new revision.")
  }, [merged])

  function showContext(snapshot: ContextUsage) {
    setEntries((current) => [...current, {
      type: "context", label: `Context usage · ${snapshot.model}`, text: contextDetails(snapshot), color: colors.accent,
    }])
  }

  function switchFailed(reason: string) {
    destination.current = null
    setSwitching(false)
    addEntry("Workspace unchanged", reason, colors.attention)
  }

  function requestSwitch(folder: string) {
    const worker = connection.current
    if (!worker || destination.current) return
    setConfirmWorkspace(null)
    destination.current = folder
    setSwitching(true)
    // The worker may already have a task before its first status event reaches the UI.
    void worker.send({ type: "prepare_workspace_switch" }).catch((error) => switchFailed(errorText(error)))
  }

  useEffect(() => {
    let active = true

    function receive(event: WorkerEvent) {
      if (!active) return
      const now = performance.now()
      history.observe(event, now)
      switch (event.type) {
        case "merge_state":
          addEntry("Local merge", event.message, event.state === "integrated" ? colors.success : colors.attention)
          if (event.state !== "checking") setVerification(null)
          break
        case "workspace_switch_blocked":
          switchFailed(event.message)
          break
        case "workspace_switch_ready": {
          const folder = destination.current
          if (!folder || !connection.current) return
          try {
            if (resolveWorkspace(folder) !== folder) throw new Error("The destination changed. Check the path and try again.")
          } catch (error) {
            switchFailed(errorText(error))
            return
          }
          connection.current = null
          void worker.close().then(() => {
            if (active) onSwitch(folder)
          }).catch((error) => disconnected(errorText(error)))
          break
        }
        case "agent":
          setAgents((current) => updateAgent(current, event))
          break
        case "usage":
          setClock({ start: now - event.elapsed_ms })
          setUsage(event)
          break
        case "verification":
          setVerification(event)
          break
        case "memory_pending":
          setPending(event.count)
          if (!event.count) setExitChoice(null)
          break
        case "exit_ready":
          onExit(true)
          break
        case "cleared":
          setEntries([])
          setShowDetails(false)
          resetAgents()
          setVerification(null)
          setPending(0)
          setExitChoice(null)
          setFocus("composer")
          break
        case "context":
          setContext(event)
          if (awaitingContext.current) {
            awaitingContext.current = false
            showContext(event)
          }
          break
        case "message":
          if (event.role === "user") {
            hasRun.current = true
            resetAgents()
            setVerification(null)
            addEntry("You", event.text, colors.accent)
          }
          else addEntry("◈ Cipher", event.text, colors.thinking)
          break
        case "status":
          setStatus(event.phase)
          setConnected(true)
          break
        case "sandbox_status":
          setSandbox(event.status)
          break
        case "execution_mode":
          setExecutionMode(event.mode)
          break
        case "approval_state":
          setApproveAll(event.active)
          if (!event.active) addEntry("Approve all disabled", "", colors.muted)
          break
        case "queued":
          addEntry(event.kind === "steer" ? "Steering queued" : `Message queued · ${event.count}`, event.text)
          break
        case "steering_applied":
          addEntry("Steering applied", event.text, colors.accent)
          break
        case "stage_started": {
          const startedAt = now
          const label = event.kind === "model" ? "Thinking"
            : event.kind === "approval" ? "Waiting for approval"
            : event.name === "delegate" ? "Delegating" : `Running ${event.name ?? "tool"}`
          setEntries((current) => [...current, { type: "stage", id: event.stage_id, kind: event.kind, label, startedAt }])
          break
        }
        case "stage_finished": {
          const finished = { duration_ms: event.duration_ms, outcome: event.outcome }
          setEntries((current) => current.map((entry) =>
            entry.type === "stage" && entry.id === event.stage_id ? { ...entry, finished } : entry,
          ))
          break
        }
        case "approval_required":
          reviewActionSent.current = null
          pressedChoice.current = null
          setReviewFeedback(null)
          setApprovalChoice(event.name === "retry_save" ? "once" : "deny")
          setApproval(event)
          setStatus("approval")
          break
        case "approval_resolved":
          setApproval((current) => current?.approval_id === event.approval_id ? null : current)
          break
        case "sandbox_activity":
          addEntry(event.label, event.text)
          break
        case "error":
          addEntry("Error", event.message, colors.error)
          break
        case "warning":
          addEntry("Warning", event.message, colors.attention)
          break
      }
    }

    function disconnected(reason: string) {
      if (!active) return
      connection.current = null
      destination.current = null
      setSwitching(false)
      setConfirmWorkspace(null)
      setApproval(null)
      setApproveAll(false)
      setExitChoice(null)
      setPending(0)
      setConnected(false)
      resetAgents()
      setStatus("disconnected")
      const endedAt = performance.now()
      setClock((prev) => ({ ...prev, end: endedAt }))
      setSandbox("pending")
      setEntries((current) => current.map((entry) => entry.type === "stage" && !entry.finished
        ? { ...entry, finished: { duration_ms: Math.floor(endedAt - entry.startedAt), outcome: "interrupted" } }
        : entry))
      addEntry("Connection closed", reason, colors.error)
    }

    let worker: WorkerConnection
    try {
      worker = startWorker(receive, disconnected)
      connection.current = worker
    } catch (error) {
      disconnected(errorText(error))
      return
    }
    return () => {
      active = false
      if (connection.current) void worker.close().catch(() => {})
      connection.current = null
    }
  }, [startWorker, history])

  useEffect(() => {
    if (activeFocus === "composer" || activeFocus === "transcript") previousFocus.current = activeFocus
    if (focus !== activeFocus) setFocus(activeFocus)
  }, [focus, activeFocus])

  function markReviewAction(id: string, feedback: string) {
    reviewActionSent.current = id
    setReviewFeedback(feedback)
  }

  function undoReviewAction(id: string) {
    if (reviewActionSent.current === id) {
      reviewActionSent.current = null
      setReviewFeedback(null)
    }
  }

  function submit() {
    const input = composer.current
    const worker = connection.current
    if (!enabled || !input || choosingExit || confirmWorkspace || destination.current) return
    const draft = input.plainText
    try {
      const local = /^\/(settings|model|sandbox|reset)(?:\s|$)/u.exec(draft.trim())
      if (local) {
        input.setText("")
        if (draft.trim() !== "/" + local[1]) throw new Error("Use /" + local[1] + " without arguments.")
        onConfig(local[1] as Preferences)
        return
      }
      if (!worker || !connected) throw new Error("Open a new chat with Ctrl+B or check /settings.")
      if (/^\/workspace(?:\s|$)/u.test(draft.trim())) {
        if (offline) throw new Error("The offline preview uses a sample workspace.")
        const path = draft.trim().slice("/workspace".length).trim()
        if (!path) {
          input.setText("")
          addEntry("Current workspace", `${workspace}\nUse /workspace <directory> to start a fresh session.\nUse /workspace .. to open the parent folder.`, colors.accent)
          return
        }
        if (status !== "idle" || approval) throw new Error("Finish the current task or review before switching folders.")
        if (pending) throw new Error("Review pending suggestions with /memory before switching folders.")
        const folder = resolveWorkspace(path, workspace)
        if (folder === workspace) {
          input.setText("")
          addEntry("Already in this workspace", workspace)
        } else if (hasRun.current) {
          setConfirmWorkspace(folder)
        } else {
          requestSwitch(folder)
        }
        return
      }
      if (/^\/agents(?:\s|$)/u.test(draft.trim())) {
        if (draft.trim() !== "/agents") throw new Error("Use /agents without arguments.")
        input.setText("")
        agentOrigin.current = "composer"
        setAgentOpen(true)
        setFocus("agents")
        return
      }
      if (draft.trim() === "/sessions" || draft.trim() === "/changes") {
        input.setText("")
        if (draft.trim() === "/sessions") onSessions()
        else onChanges()
        return
      }
      if (draft.trim() === "/usage") {
        input.setText("")
        addEntry("Session usage", usage ? usageDetails(usage) : "No requests yet.", colors.muted)
        return
      }
      const request = parseSubmission(draft)
      if (!request) return
      const requestsContext = request.type === "command" && request.name === "context"
      if (requestsContext) {
        if (context) {
          input.setText("")
          showContext(context)
          return
        }
        awaitingContext.current = true
      } else if (memory || (request.type === "steer" && approval?.name === "apply_patch")) {
        addEntry("Draft kept", "Finish the review first. Press Tab to select a decision.", colors.attention)
        return
      }
      const superseding = request.type === "steer" && !request.task_id && approval && reviewActionSent.current !== approval.approval_id
        ? approval.approval_id
        : null
      if (superseding) markReviewAction(superseding, "Sending steering…")
      input.setText("")
      void worker.send(request).catch((error: unknown) => {
        if (requestsContext) awaitingContext.current = false
        if (superseding) undoReviewAction(superseding)
        if (!input.isDestroyed && !input.plainText) input.setText(draft)
        addEntry("Message could not be sent", errorText(error), colors.error)
      })
    } catch (error) {
      addEntry("Check your message", errorText(error), colors.error)
    }
  }

  function decide(choice: ReviewAction, cancelled = false) {
    const worker = connection.current
    if (!approval || !worker || reviewActionSent.current === approval.approval_id) return
    if (choice === "trust") {
      if (canTrust) {
        setFocus("review")
        setApprovalChoice("back")
      }
      return
    }
    if (choice === "back") {
      setApprovalChoice("deny")
      return
    }
    if (!choices.includes(choice)) return
    const approved = choice !== "deny"
    const id = approval.approval_id
    markReviewAction(id, memory ? "Sending decision…" : approved ? "Sending approval…" : "Sending denial…")
    void worker.send({
      type: "approval", approval_id: id, approved,
      ...(choice === "all" && { all: true }),
      ...(choice === "confirmTrust" && { trust: true }),
      ...(cancelled && { cancelled }),
    }).catch((error: unknown) => {
      undoReviewAction(id)
      addEntry("Approval could not be sent", errorText(error), colors.error)
    })
  }

  const composerFocused = enabled && !choosingExit && !confirmWorkspace && !switching &&
    (connected || (!!preferences && status === "disconnected")) && activeFocus === "composer"
  const [mentionInput, setMentionInput] = useState({ draft: "", cursor: 0 })
  const lastMention = useRef(mentionInput)
  const menu = useMentions({
    ...mentionInput, workspace, enabled: !offline && composerFocused && connected && !approval,
    height: height - (entries.length ? 16 : 12),
  })
  const picking = menu.rows.length > 0
  const pickerHint = width >= 47 ? "↑↓ move   tab, enter choose   esc close" : "↑↓ move  tab choose  esc close"

  function syncMention() {
    const input = composer.current
    if (!input || input.isDestroyed) return
    const value = input.plainText
    const draft = value.includes("@") && !value.trimStart().startsWith("/") ? value : ""
    const cursor = draft ? input.editBuffer.cellOffsetToStringIndex(input.cursorOffset) : 0
    if (lastMention.current.draft === draft && lastMention.current.cursor === cursor) return
    lastMention.current = { draft, cursor }
    setMentionInput(lastMention.current)
  }

  useKeyboard((key) => {
    if (!enabled || (key.ctrl && (key.name === "b" || key.name === "g" || key.name === "n"))) return
    if (picking && !key.ctrl && !key.meta && !key.shift &&
        ["escape", "up", "down", "tab", "return", "enter"].includes(key.name)) {
      key.preventDefault()
      if (key.name === "escape") menu.close()
      else if (key.name === "up" || key.name === "down") menu.move(key.name === "up" ? -1 : 1)
      else {
        const input = composer.current
        const result = menu.choose()
        if (result && input && !input.isDestroyed) {
          input.setText(result.text)
          input.cursorOffset = input.editBuffer.stringIndexToCellOffset(result.cursor)
          syncMention()
        }
      }
      return
    }
    if (key.ctrl && key.name === "c") {
      key.preventDefault()
      const selection = renderer.getSelection()?.getSelectedText()
      if (selection) renderer.copyToClipboardOSC52(selection)
      else if (pending > 0 && connected) setExitChoice(0)
      else onExit()
      return
    }
    if (switching || confirmWorkspace) {
      key.preventDefault()
      if (key.name === "escape" || key.name === "f3") setConfirmWorkspace(null)
      if (confirmWorkspace && (key.name === "return" || key.name === "enter")) requestSwitch(confirmWorkspace)
      return
    }
    if (choosingExit) {
      key.preventDefault()
      if (key.name === "escape") setExitChoice(null)
      if (key.name === "up" || key.name === "down" || key.name === "tab") {
        const step = key.name === "up" || key.shift ? -1 : 1
        setExitChoice((exitChoice + step + exitChoices.length) % exitChoices.length)
      }
      if (key.name === "return" || key.name === "enter") {
        setExitChoice(null)
        if (exitChoice === 0) {
          void connection.current?.send({ type: "command", name: "exit" }).catch((error: unknown) => {
            addEntry("Could not start memory review", errorText(error), colors.error)
          })
        } else if (exitChoice === 1) {
          onExit()
        }
      }
      return
    }
    if (key.name === "tab") {
      key.preventDefault()
      const next = surfaces.indexOf(activeFocus) + (key.shift ? -1 : 1)
      if ((hasList || hasChanges) && (next < 0 || next === surfaces.length)) {
        if (hasChanges && (!hasList || next > 0)) onChanges()
        else onSessions()
        return
      }
      const target = surfaces[(next + surfaces.length) % surfaces.length]
      if (target === "agents") agentOrigin.current = activeFocus
      setAgentOpen(false)
      setFocus(target)
      return
    }
    if (agentsFocused) {
      if (key.name === "escape" || key.name === "f3") {
        key.preventDefault()
        setAgentOpen(false)
        setFocus(agentOrigin.current)
      } else if (key.name === "return" || key.name === "enter") {
        key.preventDefault()
        setAgentOpen(true)
      }
      return
    }
    if (key.ctrl && key.name === "o" && hasDetails && activeFocus !== "review" && !picking) {
      key.preventDefault()
      setShowDetails(value => !value)
      return
    }
    if (checking && (key.name === "escape" || key.name === "f3")) {
      key.preventDefault()
      void connection.current?.send({ type: "cancel_verification" }).catch((error: unknown) => {
        addEntry("Could not cancel checks", errorText(error), colors.error)
      })
      return
    }
    if (key.name === "pageup" || key.name === "pagedown") {
      key.preventDefault()
      const scrollbox = activeFocus === "review" ? preview.current : transcript.current
      scrollbox?.scrollBy(key.name === "pageup" ? -0.5 : 0.5, "viewport")
      return
    }
    if (activeFocus !== "review") return
    if (key.name === "escape" || key.name === "f3") {
      if (confirmingTrust && !reviewFeedback) decide("back")
      else if (memory && !reviewFeedback) decide("deny", true)
      else setFocus("composer")
      return
    }
    if (reviewFeedback) return
    if (key.name === "t" && canTrust && !confirmingTrust && !key.ctrl && !key.meta) decide("trust")
    if (key.name === "left" || key.name === "up" || key.name === "right" || key.name === "down") {
      const step = key.name === "left" || key.name === "up" ? -1 : 1
      setApprovalChoice((current) => choices[choices.indexOf(current) + step] ?? current)
    }
    if (key.name === "return" || key.name === "enter") decide(approvalChoice)
  })

  const reviewFocused = enabled && !choosingExit && activeFocus === "review"
  const transcriptFocused = enabled && !choosingExit && activeFocus === "transcript"
  const activeGrant = approveAll && executionMode !== "microvm"
  const first = entries[0]
  const warning = entries.length === 1 && first.type === "message" && first.label === "Warning"
    && height >= 18 && !first.text.includes("\n") && Bun.stringWidth(first.text) < (width - 8) * 4
    ? first.text : undefined
  const welcome = preferences && (!entries.length || warning) && (status === "starting" || status === "idle")
    && !agents.length && !inspecting && !approval && !activeGrant && !pending && !verification
    && !choosingExit && !confirmWorkspace && !switching && !transcriptFocused
  const upload = approval?.name === "upload_project"
  const tallInput = height >= 14 && !approval
  const flatInput = welcome || (!!preferences && connected && !activeGrant)
  const totals = usage?.models && (usage.tokens || usage.model_cost) && width >= 56
    ? `${usage.tokens} tokens · ${usage.model_cost === null ? "unknown cost" : "$" + usage.model_cost.toFixed(3)}${usage.models.some(m => m.source === "estimate") ? " est." : ""} · /usage`
    : ""
  const contextReport = entries.at(-1)?.type === "context"
  // Keep the split view compact as its transcript gains columns.
  const dashboard = width >= (hasList || hasChanges ? 120 : 80) && height >= 24 && !inspecting && !confirmWorkspace && !choosingExit && !contextReport
  const inset = width >= 56 ? 2 : 1
  const sectionGap = height >= 28 && !inspecting && !contextReport ? 1 : 0
  const alignPanels = (hasList || hasChanges) && height >= 18
  const headerTop = alignPanels ? 1 : sectionGap
  const lineWidth = width - 2 * inset
  const stage = status === "model" || status === "tool"
    ? entries.findLast((entry): entry is StageEntry => entry.type === "stage" && !entry.finished)
    : undefined
  const arrows = stacked ? "↑↓" : "←→"

  // Keep whole shortcuts on one line, in priority order for the focused surface.
  function hints(first: string, ...rest: string[]) {
    let line = first
    for (const hint of rest) {
      const next = `${line} · ${hint}`
      if (next.length <= lineWidth) line = next
    }
    return line
  }

  function placeholder() {
    if (preferences && status === "disconnected") return "Ctrl+B Sessions · /settings · /sandbox"
    if (!connected) return "Waiting for the worker"
    if (flatInput && (approval || offline)) return "Message Cipher…"
    if (flatInput) return width < 44 ? "Message Cipher…" : "Message Cipher…  @ files  / commands"
    if (activeGrant) return width >= 33 ? "Message cipher · /approvals off" : "/approvals off"
    if (lineWidth >= composerHint.length) return composerHint
    return hints("Message cipher", "/context", "/workspace", "/agents", "/verify", "/feedback", "/checks")
  }

  function footerHint() {
    if (picking) return pickerHint
    if (switching) return "Switching workspace…"
    if (confirmWorkspace) return "Enter switch · Esc cancel"
    if (!connected) return "Ctrl+C exit"
    if (choosingExit) return hints(width < 40 ? "↑↓" : "↑↓ select", "Enter confirm", "Esc cancel")
    if (inspecting) return agents.length ? hints("↑↓ select", "Esc back", "PgUp/PgDn details", "Tab transcript") : "Esc back"
    if (agentsFocused) return hints("Enter inspect", "Esc back", "Tab transcript")
    const nextPane = agents.length ? "Tab agents" : "Tab transcript"
    if (checking) return transcriptFocused
      ? hints("Esc stop checks", "Tab compose", "PgUp/PgDn scroll")
      : hints("Esc stop checks", nextPane, "/cancel", "Enter send")
    if (reviewFocused) {
      if (reviewFeedback) return hints("Esc compose", nextPane, "PgUp/PgDn preview", "Ctrl+C exit")
      const escape = confirmingTrust ? "Esc back" : memory ? "Esc cancel" : "Esc compose"
      if (upload) return lineWidth < 38 ? hints(arrows, "Enter", "PgUp/PgDn", "Esc")
        : hints(lineWidth < 52 ? arrows : `${arrows} select`, "Enter confirm", "PgUp/PgDn", lineWidth < 52 ? "Esc" : "Esc compose")
      return hints(width < 41 ? arrows : `${arrows} select`, "Enter confirm", escape, "PgUp/PgDn preview", nextPane)
    }
    const details = hasDetails ? [showDetails ? "Ctrl+O summary" : "Ctrl+O details"] : []
    if (transcriptFocused) return hints("PgUp/PgDn scroll", "Tab compose", ...details, "Ctrl+C copy/exit")
    if (memory || approval?.name === "apply_patch") return hints("Tab review", "/context", "Ctrl+C copy/exit")
    if (approval) return hints("Tab review", "Enter send", "/steer", "/cancel", "Shift+Enter newline", "Ctrl+C copy/exit")
    if (status === "model" || status === "tool") return hints("Enter send", nextPane, "/cancel", ...details, "/steer", "Shift+Enter newline")
    return executionMode === "microvm" || (executionMode === "local" && status === "idle")
      ? hints("Enter send", nextPane, ...details, "Ctrl+B Sessions", "/apply review patch", "Ctrl+G Changes", "/steer", "Ctrl+C exit")
      : hints("Enter send", nextPane, ...details, "Ctrl+B Sessions", "Ctrl+G Changes", "Shift+Enter newline", "/steer", "Ctrl+C copy/exit")
  }

  const footer = footerHint()
  const scopeHint = width < 66 ? "This folder · this session" : "Approve all covers this folder for this session."
  const patchTitle = executionMode === "local" ? "Review local patch" : "Review sandbox patch"
  const trustHint = "Trust across tasks. Revoke with /trust."
  const separateTrust = canTrust && allowAll && width < scopeHint.length + 20
  const hintRows = confirmingTrust ? Math.ceil(trustHint.length / Math.max(1, width - 2))
    : separateTrust ? 2 : canTrust || allowAll ? 1 : 0
  const controlRows = reviewFeedback ? 1 : (stacked ? choices.length : 1) + hintRows
  const compactReview = approval && height <= 12 && controlRows >= 4
  const shortHeader = contextReport || height < 14 || (alignPanels && (width >= 56 || (height < 28 && upload)))
  const headerRows = dashboard ? 7 : compactReview ? 2 : shortHeader ? 3 : 4
  const showRail = width >= 120 && dashboard && !approval
  // Running agents are already counted in the header. Leave room for approval shortcuts.
  const otherAgents = agents.filter((agent) => agent.status !== "running")
  const showSummary = !dashboard && !inspecting && !choosingExit && !confirmWorkspace && !compactReview
    && (agentsFocused || otherAgents.length > 0)
  const bodyRows = height - headerRows - headerTop - sectionGap
  const railRows = bodyRows - 5 - (verification ? 1 : 0)
  // Reserve one transcript row, both borders, review title and composer.
  const reviewSpace = bodyRows - 5 - controlRows - Math.ceil(footer.length / Math.max(1, lineWidth))
    - (verification ? 1 : 0) - (showSummary ? 1 : 0)
  // Give consent details the available rows. Other previews leave space for the latest message.
  const uploadFields = upload && lineWidth >= 56 && reviewSpace >= 16
  const previewLimit = uploadFields ? 14 : upload ? 11 : 10
  const reviewRows = Math.max(1, Math.min(previewLimit, upload ? reviewSpace : reviewSpace - 2))
  const collapseReview = transcriptFocused && reviewSpace < 1
  const tightReview = !!approval && !collapseReview && reviewSpace <= 0

  function reviewButton(action: ReviewAction) {
    const selected = reviewFocused && approvalChoice === action
    const label = action === "trust" ? (reviewFocused ? "t " : "") + "Trust command…" : labels[action]
    return (
      <text
        key={action}
        fg={selected ? colors.attention : colors.text}
        selectable={false}
        onMouseDown={(event) => {
          if (event.button === MouseButton.LEFT) pressedChoice.current = action
        }}
        onMouseOut={() => { pressedChoice.current = null }}
        onMouseDragEnd={() => { pressedChoice.current = null }}
        onMouseUp={(event) => {
          const pressed = pressedChoice.current
          pressedChoice.current = null
          if (event.button === MouseButton.LEFT && !event.isDragging && pressed === action) {
            decide(action)
          }
        }}
      >
        {selected ? <b>▸ {label}</b> : (action === "trust" ? "" : "  ") + label}
      </text>
    )
  }

  return (
    <box width="100%" height="100%" flexDirection="column" backgroundColor={colors.background}>
      {welcome ? <box flexGrow={1} minHeight={0} overflow="hidden" flexDirection="column">
        <WelcomeArt chatKey={chatKey} active={enabled} width={width}
          height={height - (tallInput ? 6 : 4) - (warning ? 5 : 0) - menu.rows.length} />
        {warning && <text paddingX={2} marginBottom={1} fg={colors.attention}>! {visibleText(warning)}</text>}
        <Identity width={width} workspace={workspace} provider={preferences.provider} model={context?.model || preferences.model} />
        <box height={1} flexShrink={0} />
      </box> : <box marginTop={headerTop} marginBottom={sectionGap} flexShrink={0}>
        <SessionHeader width={width} inset={inset} rows={headerRows} workspace={workspace} context={context} mode={executionMode}
          sandbox={sandbox} grant={activeGrant} status={approval ? "approval" : status} clock={clock}
          history={history} stage={stage} agents={agents} agentsFocused={!showRail && !showSummary && !inspecting && agentsFocused}
          transcriptFocused={transcriptFocused} />
      </box>}
      {inspecting && (
        <AgentInspector agents={agents} usage={usage} selected={selectedAgent} select={setSelectedAgent} />
      )}
      <box visible={!inspecting && !welcome} flexDirection="row" flexGrow={1} flexShrink={1}
        minHeight={confirmWorkspace || (approval && reviewSpace < 0) ? 0 : 1}>
        <scrollbox
          ref={transcript}
          minWidth={0}
          flexGrow={1}
          flexShrink={1}
          paddingX={inset}
          focused={transcriptFocused}
          stickyScroll
          stickyStart="bottom"
          verticalScrollbarOptions={{ visible: false }}
        >
          {rows.map((entry, index) => entry.type === "stage" ? (
            <StageLine key={`stage:${entry.id}`} stage={entry} />
          ) : entry.type === "activity" ? (
            <box key={index} flexShrink={0}
              marginTop={entry.failed && rows[index - 1]?.type === "activity" ? sectionGap : 0}
              marginBottom={entry.failed || rows[index + 1]?.type === "message" ? sectionGap : 0}>
              <ActivityLine entry={entry} />
            </box>
          ) : (
            <box key={index} flexDirection="column"
              marginBottom={upload && index === rows.length - 1 ? 0 : 1}
              marginTop={rows[index - 1]?.type === "stage" ? sectionGap : 0}>
              <text fg={entry.color}>
                {entry.color === colors.muted ? visibleText(entry.label) : <b>{visibleText(entry.label)}</b>}
              </text>
              {entry.text && <text fg={colors.text} wrapMode="word">{visibleText(entry.text)}</text>}
            </box>
          ))}
        </scrollbox>
        {showRail && <AgentRail agents={agents} focused={agentsFocused} rows={railRows} />}
      </box>
      {showSummary && <AgentSummary agents={otherAgents} focused={agentsFocused} />}
      {choosingExit && (
        <box flexShrink={0} flexDirection="column" paddingX={1} backgroundColor={colors.background}>
          <text fg={colors.attention}>You have {pending} unsaved memory suggestion{pending === 1 ? "" : "s"}.</text>
          {exitChoices.map((label, index) => (
            <text key={label} fg={index === exitChoice ? colors.accent : colors.text}>
              {index === exitChoice ? "▸ " : "  "}{label}
            </text>
          ))}
        </box>
      )}
      {approval && !choosingExit && (
        <box
          visible={!collapseReview && !inspecting}
          flexShrink={0}
          flexDirection="column"
          paddingX={inset}
          backgroundColor={colors.background}
          border={tightReview ? [] : ["top"]}
          borderColor={colors.edge}
        >
          <text fg={colors.attention} truncate>
            {reviewFocused ? "▸ " : ""}{memory?.title ?? (upload ? "Review project upload" : approval.name === "apply_patch" ? patchTitle :
              approval.name === "merge_conflict" ? "Review resolved conflict" : `Review ${visibleText(approval.name)}`)}
          </text>
          <scrollbox
            key={approval.approval_id}
            ref={preview}
            height={reviewRows}
            scrollX={false}
            verticalScrollbarOptions={upload ? {
              showArrows: false,
              trackOptions: { backgroundColor: colors.panel, foregroundColor: colors.muted },
            } : { visible: false }}
          >
            {upload ? <UploadDetails text={approval.details} width={lineWidth} roomy={uploadFields} />
              : <text fg={colors.text} wrapMode="char">{visibleText(approval.details)}</text>}
          </scrollbox>
          {reviewFeedback
            ? <text fg={colors.muted}>{reviewFeedback}</text>
            : <>
                {confirmingTrust && <text fg={colors.attention} wrapMode="word">{trustHint}</text>}
                <box flexDirection={stacked ? "column" : "row"} gap={stacked ? 0 : 2}>
                  {choices.map(reviewButton)}
                </box>
                {!confirmingTrust && (allowAll || canTrust) && (
                  <box flexDirection={separateTrust ? "column" : "row"} gap={separateTrust ? 0 : 2}>
                    {allowAll && <text fg={colors.muted}>{scopeHint}</text>}
                    {canTrust && reviewButton("trust")}
                  </box>
                )}
              </>}
        </box>
      )}
      {verification && !inspecting && !confirmWorkspace && (
        <text paddingX={1} fg={verification.status === "failed" ? colors.error : colors.muted} truncate flexShrink={0}>
          {width >= 72 ? "Verification · " : ""}{visibleText(verification.name)} {visibleText(verification.status)}
          {verification.status !== "running" && ` · ${verification.duration_ms}ms`}
          {verification.existing > 0 && ` · ${verification.existing} existing`}
          {verification.repairs > 0 && ` · ${verification.repairs} repair${verification.repairs === 1 ? "" : "s"}`}
        </text>
      )}
      {confirmWorkspace && (
        <box flexShrink={0} flexDirection="column" paddingX={1} backgroundColor={colors.background}>
          <text fg={colors.accent}>Start a fresh session?</text>
          <text fg={colors.text} wrapMode="none" truncate>{visibleText(confirmWorkspace).replaceAll("\n", "\\n")}</text>
          <text fg={colors.attention}>Switching stops services and discards unapplied changes.</text>
        </box>
      )}
      {composerFocused && flatInput && !welcome && !approval && totals && <text height={1} flexShrink={0}
        paddingX={3} truncate wrapMode="none" fg={colors.muted}>{totals}</text>}
      {picking && <box marginX={width > 48 ? 2 : 0} flexShrink={0}>
        <Mentions menu={menu} />
      </box>}
      <box
        visible={!choosingExit && !inspecting && !confirmWorkspace && !switching}
        flexDirection="row"
        flexShrink={0}
        border={flatInput || tightReview ? [] : ["top"]}
        title={composerFocused && !flatInput && !tightReview ? (totals ? ` ▸ Message · ${totals} ` : " ▸ Message ") : undefined}
        borderColor={composerFocused ? colors.accent : colors.edge}
        backgroundColor={flatInput ? colors.panel : colors.background}
        marginX={flatInput && width > 48 ? inset : 0}
        marginTop={flatInput && approval && !tightReview ? 1 : 0}
        paddingX={flatInput ? 1 : inset}
        paddingY={flatInput && tallInput ? 1 : 0}
      >
        {flatInput && <text fg={composerFocused ? colors.accent : colors.secondary} flexShrink={0}>■ </text>}
        <textarea
          ref={composer}
          focused={composerFocused}
          flexGrow={1}
          minWidth={0}
          height={tallInput ? (flatInput ? "auto" : 3) : 1}
          minHeight={1}
          maxHeight={3}
          cursorColor={colors.accent}
          textColor={colors.text}
          placeholderColor={colors.muted}
          placeholder={placeholder()}
          onContentChange={syncMention}
          onCursorChange={syncMention}
          onSubmit={submit}
          keyBindings={[
            { name: "return", action: "submit" },
            { name: "enter", action: "submit" },
            { name: "return", shift: true, action: "newline" },
            { name: "enter", shift: true, action: "newline" },
          ]}
        />
      </box>
      {welcome ? <WelcomeFooter width={width}
        mode={executionMode ?? preferences.execution} hint={picking ? pickerHint : undefined} /> :
      <text paddingX={inset} fg={colors.muted} wrapMode="word" flexShrink={0}>
        {switching ? footer : footer.split(" · ").map((item, index) => {
          const [key, ...action] = item.split(" ")
          return <span key={item}>{index ? " · " : ""}<span fg={index === 0 ? colors.accent : colors.text}>{key}</span>{action.length ? " " + action.join(" ") : ""}</span>
        })}
      </text>}
    </box>
  )
}

function UploadDetails({ text, width, roomy }: { text: string; width: number; roomy: boolean }) {
  const details = visibleText(text)
  const [question, project, destination, ...scope] = details.split("\n")
  // Only format the known worker message. Always show unexpected details in full.
  const target = destination?.match(/^Destination: (.+) · version (\S+) · AWS profile (.+)$/)
  if (!project?.startsWith("Project: ") || !target || !scope.length) {
    return <text fg={colors.text} wrapMode="word">{details}</text>
  }
  const labelWidth = 13
  const image = target[1]
  const fields = [
    ["Project", project.slice("Project: ".length)],
    ["Destination", image.length > width - labelWidth ? image.replace(":microvm-image:", ":\nmicrovm-image:") : image],
    ["Version", target[2]],
    ["AWS profile", target[3]],
  ]
  const notice = scope.join("\n").replaceAll(". ", ".\n")
  return <box flexShrink={0} gap={roomy ? 1 : 0}>
    <text fg={colors.text} wrapMode="word"><b>{question}</b></text>
    {roomy ? <box>
      {fields.map(([label, value]) => <box key={label} flexDirection="row">
        <text fg={colors.muted} width={labelWidth} flexShrink={0}>{label}</text>
        <text fg={colors.text} flexGrow={1} minWidth={0} wrapMode="word">{value}</text>
      </box>)}
    </box> : <text fg={colors.text} wrapMode="word">{project + "\n" + destination}</text>}
    <text fg={colors.text} wrapMode="word">{notice}</text>
  </box>
}

const stageStyles: Record<StageEntry["kind"] | StageFinish["outcome"], [string, string, string]> = {
  model: ["›", colors.thinking, " …"],
  tool: ["›", colors.running, " …"],
  approval: ["!", colors.attention, " …"],
  completed: ["✓", colors.success, ""],
  approved: ["✓", colors.success, " · Approved"],
  denied: ["!", colors.attention, " · Denied"],
  failed: ["×", colors.error, " · Failed"],
  interrupted: ["–", colors.muted, " · Interrupted"],
}

function StageLine({ stage }: { stage: StageEntry }) {
  const [now, setNow] = useState(stage.startedAt)
  useEffect(() => {
    if (stage.finished) return
    const timer = setInterval(() => setNow(performance.now()), 100)
    return () => clearInterval(timer)
  }, [stage.finished])

  const elapsed = stage.finished?.duration_ms ?? Math.floor(now - stage.startedAt)
  const duration = elapsed < 1000 ? `${elapsed}ms` : `${(elapsed / 1000).toFixed(1)}s`
  const [symbol, color, suffix] = stageStyles[stage.finished?.outcome ?? stage.kind]
  return (
    <text fg={color} truncate>
      {symbol} <span fg={stage.finished ? colors.muted : color}>{visibleText(stage.label)} · {duration}</span>{suffix}
    </text>
  )
}
