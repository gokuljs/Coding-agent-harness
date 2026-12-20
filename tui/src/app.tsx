import { MouseButton, type ScrollBoxRenderable, type TextareaRenderable } from "@opentui/core"
import { useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef, useState } from "react"
import { AgentInspector, AgentRail, AgentSummary, updateAgent } from "./agents"
import { contextDetails, contextMeter } from "./context"
import { colors, visibleText } from "./display"
import { commands, parseSubmission, type Agent, type Approval, type ContextUsage, type ExecutionMode, type Phase, type SessionUsage, type Verification, type WorkerEvent } from "./protocol"
import { errorText, type StartWorker, type WorkerConnection } from "./worker"
import { resolveWorkspace } from "./workspace"

type WorkerStatus = Phase | "starting" | "disconnected"
const phaseLabels: Record<WorkerStatus, [string, string]> = {
  starting: ["Starting worker", "Starting"],
  disconnected: ["Worker disconnected", "Disconnected"],
  idle: ["Ready", "Ready"],
  model: ["Model running", "Model"],
  tool: ["Running tool", "Tool"],
  approval: ["Approval needed", "Review"],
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
  label: string
  startedAt: number
  finished?: StageFinish
}
type Entry = { type: "message"; label: string; text: string; color: string } | StageEntry
type Focus = "composer" | "review" | "transcript" | "agents"
type ReviewChoice = "deny" | "once" | "all" | "back" | "confirmTrust"
type ReviewAction = ReviewChoice | "trust"

interface AppProps {
  workspace: string
  workerFor: (workspace: string) => StartWorker
  onExit: () => void
  devLogPath?: string
}

export function App({ workspace: initial, workerFor, ...props }: AppProps) {
  const [workspace, setWorkspace] = useState(initial)
  // Remount the whole session so approvals, chat and drafts stay in their original workspace.
  return <Session key={workspace} {...props} workspace={workspace} startWorker={workerFor(workspace)} onSwitch={setWorkspace} />
}

interface SessionProps extends Omit<AppProps, "workerFor"> {
  startWorker: StartWorker
  onSwitch: (workspace: string) => void
}

function Session({ workspace, startWorker, onSwitch, onExit, devLogPath }: SessionProps) {
  const renderer = useRenderer()
  const { width, height } = useTerminalDimensions()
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
  const [status, setStatus] = useState<WorkerStatus>("starting")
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

  const allowAll = approval?.allow_all && executionMode !== "microvm" && !memory && approval.name !== "apply_patch"
  const canTrust = approval?.name === "verification"
  const confirmingTrust = canTrust && (approvalChoice === "back" || approvalChoice === "confirmTrust")
  const choices: ReviewChoice[] = confirmingTrust
    ? ["back", "confirmTrust"]
    : allowAll ? ["deny", "once", "all"] : ["deny", "once"]
  const labels: Record<ReviewChoice, string> = {
    deny: memory?.no ?? "Deny",
    once: memory?.yes ?? (approval?.name === "apply_patch" ? "Apply locally" : "Approve once"),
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
  const agentsFocused = !choosingExit && activeFocus === "agents"
  const inspecting = agentsFocused && agentOpen

  function resetAgents() {
    setAgents([])
    setSelectedAgent(null)
    setAgentOpen(false)
  }

  function addEntry(label: string, text: string, color = colors.muted) {
    setEntries((current) => [...current, { type: "message", label, text, color }])
  }

  function showContext(snapshot: ContextUsage) {
    addEntry(`Context usage · ${snapshot.model}`, contextDetails(snapshot), colors.accent)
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
      switch (event.type) {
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
          onExit()
          break
        case "cleared":
          setEntries([])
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
          else addEntry("Agent", event.text, colors.text)
          break
        case "status":
          setStatus(event.phase)
          setConnected(true)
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
          const startedAt = performance.now()
          const label = event.kind === "model"
            ? "Thinking"
            : event.kind === "approval" ? "Waiting for approval" : `Running ${event.name ?? "tool"}`
          setEntries((current) => [...current, { type: "stage", id: event.stage_id, label, startedAt }])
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
  }, [startWorker])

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
    if (!input || !worker || !connected || choosingExit || confirmWorkspace || destination.current) return
    const draft = input.plainText
    try {
      if (/^\/workspace(?:\s|$)/u.test(draft.trim())) {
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

  useKeyboard((key) => {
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

  const composerFocused = !choosingExit && !confirmWorkspace && !switching && connected && activeFocus === "composer"
  const reviewFocused = !choosingExit && activeFocus === "review"
  const transcriptFocused = !choosingExit && activeFocus === "transcript"
  const activeGrant = approveAll && executionMode !== "microvm"
  const compact = width < 80
  const sandbox = compact ? "Sandbox" : "Sandbox (MicroVM)"
  const mode = executionMode === "microvm" ? sandbox : executionMode === "local" ? "Local" : ""
  const [fullStatus, shortStatus] = phaseLabels[status]
  const title = [activeGrant && width < 66 ? "" : "cipher", mode, activeGrant && "Approve all active"]
    .filter(Boolean).join(width < 44 ? "  " : " · ")
  const statusLabel = title.length + fullStatus.length + 3 <= width ? fullStatus : shortStatus
  const arrows = stacked ? "↑↓" : "←→"

  // Keep whole shortcuts on one line, in priority order for the focused surface.
  function hints(first: string, ...rest: string[]) {
    let line = first
    for (const hint of rest) {
      const next = `${line} · ${hint}`
      if (next.length <= width - 2) line = next
    }
    return line
  }

  function placeholder() {
    if (!connected) return "Waiting for the worker"
    if (activeGrant) return width >= 33 ? "Message cipher · /approvals off" : "/approvals off"
    if (width >= composerHint.length + 2) return composerHint
    return hints("Message cipher", "/context", "/workspace", "/agents", "/verify", "/feedback", "/checks")
  }

  function footerHint() {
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
      return hints(width < 41 ? arrows : `${arrows} select`, "Enter confirm", escape, "PgUp/PgDn preview", nextPane)
    }
    if (transcriptFocused) return hints("PgUp/PgDn scroll", "Tab compose", "Ctrl+C copy/exit")
    if (memory || approval?.name === "apply_patch") return hints("Tab review", "/context", "Ctrl+C copy/exit")
    if (approval) return hints("Tab review", "Enter send", "/steer", "/cancel", "Shift+Enter newline", "Ctrl+C copy/exit")
    if (status === "model" || status === "tool") return hints("Enter send", nextPane, "/cancel", "/steer", "Shift+Enter newline")
    return executionMode === "microvm" || (executionMode === "local" && status === "idle")
      ? hints("Enter send", nextPane, "/apply review patch", "/steer", "Ctrl+C exit")
      : hints("Enter send", nextPane, "Shift+Enter newline", "/steer", "Ctrl+C copy/exit")
  }

  const footer = footerHint()
  const scopeHint = width < 66 ? "This folder · this session" : "Approve all covers this folder for this session."
  const patchTitle = executionMode === "local" ? "Review local patch" : "Review sandbox patch"
  const trustHint = "Trust across tasks. Revoke with /trust."
  const separateTrust = canTrust && allowAll && width < scopeHint.length + 20
  const hintRows = confirmingTrust ? Math.ceil(trustHint.length / Math.max(1, width - 2))
    : separateTrust ? 2 : canTrust || allowAll ? 1 : 0
  const controlRows = reviewFeedback ? 1 : (stacked ? choices.length : 1) + hintRows
  const headerRows = 1 + (context ? 1 : 0) + (compact ? 1 : 0)
  const showRail = width >= 120 && height >= 24 && !approval && !confirmWorkspace && !choosingExit
  const railRows = height - headerRows - 5 - (verification ? 1 : 0)
  // Reserve one transcript row, both borders, review title and composer.
  const reviewSpace = height - headerRows - 5 - controlRows - Math.ceil(footer.length / Math.max(1, width - 2))
    - (verification ? 1 : 0) - (agents.length ? 1 : 0)
  const reviewRows = Math.max(1, Math.min(10, reviewSpace))
  const collapseReview = transcriptFocused && reviewSpace < 1
  const tightReview = !!approval && !collapseReview && reviewSpace < -1

  function reviewButton(action: ReviewAction) {
    const selected = reviewFocused && approvalChoice === action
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
        {action === "trust" ? (reviewFocused ? "t " : "") + "Trust command…" : (selected ? "▸ " : "  ") + labels[action]}
      </text>
    )
  }

  const workspaceInfo = (
    <box flexDirection="row" gap={1} flexGrow={1} flexShrink={1} minWidth={0} height={1} paddingX={1}>
      {transcriptFocused && <text fg={colors.accent} flexShrink={0}>▸ Transcript</text>}
      <text fg={colors.muted} wrapMode="none" truncate>{visibleText(workspace).replaceAll("\n", "\\n")}</text>
    </box>
  )

  return (
    <box width="100%" height="100%" flexDirection="column" backgroundColor={colors.background}>
      <box flexDirection="column" flexShrink={0} backgroundColor={colors.panel}>
        <box flexDirection="row" justifyContent="space-between" gap={1} height={1} paddingX={1}>
          <text fg={colors.accent} flexShrink={0}>{title}</text>
          {!compact && workspaceInfo}
          <text fg={approval ? colors.attention : colors.muted} flexShrink={0}>{statusLabel}</text>
        </box>
        {context && <ContextLine context={context} width={width} />}
        {compact && !inspecting && (!approval || reviewSpace >= 1 || transcriptFocused) && workspaceInfo}
      </box>
      {inspecting && (
        <AgentInspector agents={agents} usage={usage} selected={selectedAgent} select={setSelectedAgent} />
      )}
      <box visible={!inspecting} flexDirection="row" flexGrow={1} flexShrink={1}
        minHeight={confirmWorkspace || (approval && reviewSpace < 0) ? 0 : 1}>
        <scrollbox
          ref={transcript}
          minWidth={0}
          flexGrow={1}
          flexShrink={1}
          paddingX={1}
          focused={transcriptFocused}
          stickyScroll
          stickyStart="bottom"
          verticalScrollbarOptions={{ visible: false }}
        >
          {entries.map((entry, index) => entry.type === "stage" ? (
            <StageLine key={`stage:${entry.id}`} stage={entry} />
          ) : (
            <box key={index} flexDirection="column" marginBottom={1}>
              <text fg={entry.color}>{visibleText(entry.label)}</text>
              {entry.text && <text fg={colors.text} wrapMode="word">{visibleText(entry.text)}</text>}
            </box>
          ))}
        </scrollbox>
        {showRail && <AgentRail agents={agents} focused={agentsFocused} rows={railRows} />}
      </box>
      {!showRail && agents.length > 0 && !inspecting && !choosingExit && !confirmWorkspace && <AgentSummary agents={agents} focused={agentsFocused} />}
      {choosingExit && (
        <box flexShrink={0} flexDirection="column" paddingX={1} backgroundColor={colors.panel}>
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
          paddingX={1}
          backgroundColor={colors.panel}
          border={tightReview ? [] : ["top"]}
          borderColor={reviewFocused ? colors.accent : colors.attention}
        >
          <text fg={colors.attention} truncate>
            {reviewFocused ? "▸ " : ""}{memory?.title ?? (approval.name === "apply_patch" ? patchTitle : `Review ${visibleText(approval.name)}`)}
          </text>
          <scrollbox
            key={approval.approval_id}
            ref={preview}
            height={reviewRows}
            verticalScrollbarOptions={{ visible: false }}
          >
            <text fg={colors.text} wrapMode="char">{visibleText(approval.details)}</text>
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
        <box flexShrink={0} flexDirection="column" paddingX={1} backgroundColor={colors.panel}>
          <text fg={colors.accent}>Start a fresh session?</text>
          <text fg={colors.text} wrapMode="none" truncate>{visibleText(confirmWorkspace).replaceAll("\n", "\\n")}</text>
          <text fg={colors.attention}>Switching stops services and discards unapplied changes.</text>
        </box>
      )}
      <box
        visible={!choosingExit && !inspecting && !confirmWorkspace && !switching}
        flexDirection="column"
        flexShrink={0}
        border={tightReview ? [] : ["top"]}
        borderColor={composerFocused ? colors.accent : colors.edge}
        backgroundColor={colors.panel}
        paddingX={1}
      >
        <textarea
          ref={composer}
          focused={composerFocused}
          height={height >= 14 && !approval ? 3 : 1}
          textColor={colors.text}
          placeholderColor={colors.muted}
          placeholder={placeholder()}
          onSubmit={submit}
          keyBindings={[
            { name: "return", action: "submit" },
            { name: "enter", action: "submit" },
            { name: "return", shift: true, action: "newline" },
            { name: "enter", shift: true, action: "newline" },
          ]}
        />
      </box>
      <text paddingX={1} fg={colors.muted} wrapMode="word" flexShrink={0}>
        {footer}
      </text>
    </box>
  )
}

function ContextLine({ context, width }: { context: ContextUsage; width: number }) {
  const available = width - 4 // Side padding and the gap between model and usage.
  const model = visibleText(context.model.replace(/[\n\t]/gu, " ")).trim() || "Unknown model"
  const remaining = available - Bun.stringWidth(model)
  let name = model
  let meter = contextMeter(context, remaining)
  if (meter.length > remaining && model.includes("/")) {
    name = model.slice(model.lastIndexOf("/") + 1) || model
    meter = contextMeter(context, available - Bun.stringWidth(name))
  }
  return (
    <box flexDirection="row" justifyContent="space-between" gap={2} flexShrink={0} height={1} paddingX={1}>
      <text fg={colors.text} wrapMode="none" truncate>{name}</text>
      <text fg={colors.accent} wrapMode="none" flexShrink={0}>{meter}</text>
    </box>
  )
}

const outcomeLabels: Record<StageFinish["outcome"], string> = {
  completed: "",
  approved: " · Approved",
  denied: " · Denied",
  failed: " · Failed",
  interrupted: " · Interrupted",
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
  const suffix = stage.finished ? outcomeLabels[stage.finished.outcome] : " …"
  const color = stage.finished?.outcome === "failed" ? colors.error : stage.finished ? colors.muted : colors.accent
  return <text fg={color} truncate>{visibleText(stage.label)} · {duration}{suffix}</text>
}
