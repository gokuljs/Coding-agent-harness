import { MouseButton, type ScrollBoxRenderable, type TextareaRenderable } from "@opentui/core"
import { useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef, useState } from "react"
import { parseSubmission, type Approval, type Phase, type WorkerEvent } from "./protocol"
import { errorText, type StartWorker, type WorkerConnection } from "./worker"

const colors = {
  background: "#10151b",
  panel: "#171f28",
  edge: "#344251",
  text: "#edf2f7",
  muted: "#aab7c4",
  accent: "#80d5cb",
  attention: "#f4ce85",
  error: "#ff9f99",
}

const phaseLabels: Record<Phase, string> = {
  idle: "Ready",
  model: "Model running",
  tool: "Running tool",
  approval: "Approval needed",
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
type Focus = "composer" | "review" | "transcript" | "logs"

const MAX_LOG_LINES = 200

interface AppProps {
  workspace: string
  startWorker: StartWorker
  onExit: () => void
}

export function App({ workspace, startWorker, onExit }: AppProps) {
  const renderer = useRenderer()
  const { width, height } = useTerminalDimensions()
  const composer = useRef<TextareaRenderable>(null)
  const transcript = useRef<ScrollBoxRenderable>(null)
  const preview = useRef<ScrollBoxRenderable>(null)
  const logs = useRef<ScrollBoxRenderable>(null)
  const connection = useRef<WorkerConnection>(null)
  const reviewActionSent = useRef<string | null>(null)
  const pressedChoice = useRef<boolean | null>(null)
  const [entries, setEntries] = useState<Entry[]>([])
  const [workerLogs, setWorkerLogs] = useState<string[]>([])
  const [logsOpen, setLogsOpen] = useState(true)
  const [status, setStatus] = useState("Starting worker")
  const [connected, setConnected] = useState(false)
  const [approval, setApproval] = useState<Approval | null>(null)
  const [approvalChoice, setApprovalChoice] = useState(false)
  const [reviewFeedback, setReviewFeedback] = useState<string | null>(null)
  const [focus, setFocus] = useState<Focus>("composer")

  const logsFit = height >= (approval ? 18 : 11)
  const showLogs = logsOpen && logsFit
  const logRows = approval ? 3 : Math.min(6, Math.floor(height / 4))
  const reviewSpace = height - (width < 80 ? 10 : 9) - (showLogs ? logRows + 2 : 0)
  const reviewRows = Math.max(1, Math.min(10, reviewSpace))
  const surfaces: Focus[] = ["composer"]
  if (approval) surfaces.push("review")
  surfaces.push("transcript")
  if (showLogs) surfaces.push("logs")
  const activeFocus = surfaces.includes(focus) ? focus : "composer"

  function addEntry(label: string, text: string, color = colors.muted) {
    setEntries((current) => [...current, { type: "message", label, text, color }])
  }

  useEffect(() => {
    let active = true

    function receive(event: WorkerEvent) {
      if (!active) return
      switch (event.type) {
        case "message":
          if (event.role === "user") addEntry("You", event.text, colors.accent)
          else addEntry("Agent", event.text, colors.text)
          break
        case "status":
          setStatus(phaseLabels[event.phase])
          setConnected(true)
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
          setApprovalChoice(false)
          setApproval(event)
          setStatus("Approval needed")
          break
        case "approval_resolved":
          setApproval((current) => current?.approval_id === event.approval_id ? null : current)
          break
        case "error":
          addEntry("Error", event.message, colors.error)
          break
      }
    }

    function receiveLog(line: string) {
      if (!active) return
      const displayLine = visibleText(line)
      setWorkerLogs((current) => [...current.slice(-(MAX_LOG_LINES - 1)), displayLine])
    }

    function disconnected(reason: string) {
      if (!active) return
      connection.current = null
      setApproval(null)
      setConnected(false)
      setStatus("Worker disconnected")
      const endedAt = performance.now()
      setEntries((current) => current.map((entry) => entry.type === "stage" && !entry.finished
        ? { ...entry, finished: { duration_ms: Math.floor(endedAt - entry.startedAt), outcome: "interrupted" } }
        : entry))
      addEntry("Connection closed", reason, colors.error)
    }

    let worker: WorkerConnection
    try {
      worker = startWorker(receive, disconnected, receiveLog)
      connection.current = worker
    } catch (error) {
      disconnected(errorText(error))
      return
    }
    return () => {
      active = false
      connection.current = null
      void worker.close().catch(() => {})
    }
  }, [startWorker])

  useEffect(() => {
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
    if (!input || !worker || !connected) return
    const draft = input.plainText
    try {
      const request = parseSubmission(draft)
      if (!request) return
      const superseding = request.type === "steer" && approval && reviewActionSent.current !== approval.approval_id
        ? approval.approval_id
        : null
      if (superseding) markReviewAction(superseding, "Sending steering…")
      input.setText("")
      void worker.send(request).catch((error: unknown) => {
        if (superseding) undoReviewAction(superseding)
        if (!input.isDestroyed && !input.plainText) input.setText(draft)
        addEntry("Message could not be sent", errorText(error), colors.error)
      })
    } catch (error) {
      addEntry("Check your message", errorText(error), colors.error)
    }
  }

  function decide(approved: boolean) {
    const worker = connection.current
    if (!approval || !worker || reviewActionSent.current === approval.approval_id) return
    const id = approval.approval_id
    markReviewAction(id, approved ? "Sending approval…" : "Sending denial…")
    void worker.send({ type: "approval", approval_id: id, approved }).catch((error: unknown) => {
      undoReviewAction(id)
      addEntry("Approval could not be sent", errorText(error), colors.error)
    })
  }

  useKeyboard((key) => {
    if (key.ctrl && key.name === "c") {
      key.preventDefault()
      const selection = renderer.getSelection()?.getSelectedText()
      if (selection) renderer.copyToClipboardOSC52(selection)
      else onExit()
      return
    }
    if (key.ctrl && key.name === "l" && logsFit) {
      key.preventDefault()
      setLogsOpen((open) => !open)
      return
    }
    if (key.name === "pageup" || key.name === "pagedown") {
      key.preventDefault()
      const scrollbox = activeFocus === "review"
        ? preview.current
        : activeFocus === "logs" ? logs.current : transcript.current
      scrollbox?.scrollBy(key.name === "pageup" ? -0.5 : 0.5, "viewport")
      return
    }
    if (key.name === "tab") {
      key.preventDefault()
      const next = surfaces.indexOf(activeFocus) + (key.shift ? -1 : 1)
      setFocus(surfaces[(next + surfaces.length) % surfaces.length])
      return
    }
    if (activeFocus !== "review") return
    if (key.name === "escape") {
      setFocus("composer")
      return
    }
    if (reviewFeedback) return
    if (key.name === "left") setApprovalChoice(false)
    if (key.name === "right") setApprovalChoice(true)
    if (key.name === "return" || key.name === "enter") decide(approvalChoice)
  })

  const composerFocused = connected && activeFocus === "composer"
  const reviewFocused = activeFocus === "review"
  const transcriptFocused = activeFocus === "transcript"
  const logsFocused = activeFocus === "logs"
  const footer = !connected
    ? "Ctrl+C exit"
    : reviewFocused
      ? reviewFeedback
        ? "Tab focus · Esc compose · PgUp/PgDn preview · Ctrl+C exit"
        : "←/→ select · Enter confirm · PgUp/PgDn preview · Tab focus · Ctrl+C exit"
      : transcriptFocused || logsFocused
        ? "PgUp/PgDn scroll · Tab focus · Ctrl+C copy/exit"
        : "Enter send · Shift+Enter newline · /steer · Tab focus · Ctrl+C copy/exit"

  function reviewButton(approved: boolean) {
    const selected = reviewFocused && approvalChoice === approved
    return (
      <text
        fg={selected ? colors.attention : colors.text}
        selectable={false}
        onMouseDown={(event) => {
          if (event.button === MouseButton.LEFT) pressedChoice.current = approved
        }}
        onMouseOut={() => { pressedChoice.current = null }}
        onMouseDragEnd={() => { pressedChoice.current = null }}
        onMouseUp={(event) => {
          const pressed = pressedChoice.current
          pressedChoice.current = null
          if (event.button === MouseButton.LEFT && !event.isDragging && pressed === approved) {
            decide(approved)
          }
        }}
      >
        {selected ? "▸ " : "  "}{approved ? "Approve once" : "Deny  "}
      </text>
    )
  }

  return (
    <box width="100%" height="100%" flexDirection="column" backgroundColor={colors.background}>
      <box flexDirection="row" justifyContent="space-between" flexShrink={0} paddingX={1}>
        <text fg={colors.accent} truncate>cipher</text>
        <text fg={approval ? colors.attention : colors.muted} truncate>{status}</text>
      </box>
      <text paddingX={1} fg={colors.muted} truncate>
        {transcriptFocused ? "▸ Transcript · " : ""}{visibleText(workspace)}
      </text>
      <scrollbox
        ref={transcript}
        flexGrow={1}
        flexShrink={1}
        minHeight={1}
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
      {showLogs && (
        <box
          flexShrink={0}
          flexDirection="column"
          paddingX={1}
          backgroundColor={colors.panel}
          border={["top"]}
          borderColor={logsFocused ? colors.accent : colors.edge}
        >
          <text fg={logsFocused ? colors.accent : colors.text} truncate>
            {logsFocused ? "▸ " : ""}Backend logs · Ctrl+L hide
          </text>
          <scrollbox
            ref={logs}
            height={logRows}
            focused={logsFocused}
            stickyScroll
            stickyStart="bottom"
            verticalScrollbarOptions={{ visible: false }}
          >
            <text fg={colors.muted} wrapMode="char">{workerLogs.join("\n") || "Waiting for backend output"}</text>
          </scrollbox>
        </box>
      )}
      {approval && (
        <box
          flexShrink={0}
          flexDirection="column"
          paddingX={1}
          backgroundColor={colors.panel}
          border={["top"]}
          borderColor={reviewFocused ? colors.accent : colors.attention}
        >
          <text fg={colors.attention}>{reviewFocused ? "▸ " : ""}Review {visibleText(approval.name)}</text>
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
            : <box flexDirection="row">
                {reviewButton(false)}
                {reviewButton(true)}
              </box>}
        </box>
      )}
      <box
        flexDirection="column"
        flexShrink={0}
        border={["top"]}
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
          placeholder={connected ? "Message cipher" : "Waiting for the worker"}
          onSubmit={submit}
          keyBindings={[
            { name: "return", action: "submit" },
            { name: "enter", action: "submit" },
            { name: "return", shift: true, action: "newline" },
            { name: "enter", shift: true, action: "newline" },
          ]}
        />
      </box>
      <text paddingX={1} fg={colors.muted} wrapMode="word" flexShrink={0}>{footer}{logsFit && !showLogs ? " · Ctrl+L logs" : ""}</text>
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

// Show unprintable bytes from commands and model output as visible escapes.
function visibleText(text: string): string {
  return text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/gu, (char) =>
    `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  )
}
