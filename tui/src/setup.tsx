import { useKeyboard, usePaste, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef, useState } from "react"
import { Brand } from "./brand"
import { colors, visibleText } from "./display"
import type { SetupInput, SetupRequest, SetupResult, SetupState } from "./setup-request"

export * from "./setup-request"

const providers: Record<string, string> = {
  openai: "OpenAI", anthropic: "Anthropic Claude", google: "Google Gemini",
  openrouter: "OpenRouter", modal: "Modal", "self-hosted": "Custom OpenAI-compatible",
}
const names = Object.keys(providers)
const regions = ["us-west", "eu-west"]
type Step = "settings" | "provider" | "region" | "endpoint" | "model" | "key" | "access" | "choice" |
  "trace" | "token" | "execution"

interface SetupProps {
  mode: "first" | "settings" | "model"
  initial: SetupState
  request: SetupRequest
  onDone: (result: SetupResult) => void
  onCancel: () => void
  onSandbox: () => void
}

export function Setup({ mode, initial, request, onDone, onCancel, onSandbox }: SetupProps) {
  const { width, height } = useTerminalDimensions()
  const [step, setStep] = useState<Step>(mode === "settings" ? "settings" : "provider")
  const [provider, setProvider] = useState(initial.provider)
  const [model, setModel] = useState(initial.model)
  const [endpoint, setEndpoint] = useState(initial.endpoint)
  const [region, setRegion] = useState(initial.region)
  const [models, setModels] = useState<string[]>([])
  const [input, setInput] = useState("")
  const [index, setIndex] = useState(mode === "settings" ? 0 : Math.max(0, names.indexOf(provider)))
  const [notice, setNotice] = useState("")
  const [pending, setPending] = useState("")
  const [trace, setTrace] = useState(false)
  const secret = useRef("")
  const token = useRef("")
  const active = useRef<AbortController | null>(null)
  const first = mode === "first"
  const custom = provider === "self-hosted"
  const modal = provider === "modal"
  const reusable = initial.credentials.includes(provider) &&
    (!custom || endpoint === initial.endpoint) && (!modal || region === initial.region)
  const search = step === "model" || step === "access"
  const masked = step === "key" || step === "token"
  const editable = search || masked || step === "endpoint"
  const label = providers[provider]
  const selected = custom ? endpoint : modal ? "Modal · " + region : label
  const candidate = { provider, model, endpoint, region, key: secret.current }

  useEffect(() => () => {
    active.current?.abort()
    secret.current = token.current = ""
  }, [])

  function go(next: Step, position = 0, text = "") {
    setStep(next)
    setIndex(Math.max(position, 0))
    setInput(text)
    setNotice("")
  }

  function back() {
    if (step === "provider" || step === "settings") {
      if (step === "provider" && mode === "settings") go("settings")
      else onCancel()
    } else if (step === "region" || step === "endpoint") go("provider", names.indexOf(provider))
    else if (step === "model") {
      if (modal) go("region", regions.indexOf(region))
      else if (custom) go("endpoint", 0, endpoint)
      else go("provider", names.indexOf(provider))
    } else if (step === "key") {
      secret.current = ""
      go("model")
    } else if (step === "access") go("key", 0, secret.current)
    else if (step === "choice") go("access")
    else if (step === "trace") {
      if (first) go("access")
      else go("settings", 1)
    } else if (step === "token") go("trace", 1)
    else if (step === "execution") go("trace", trace ? 1 : 0)
  }

  function interrupt() {
    active.current?.abort()
    active.current = null
    setPending("")
  }

  async function call(data: SetupInput, message: string, success: (state: SetupState) => void) {
    if (active.current) return
    const controller = new AbortController()
    active.current = controller
    setPending(message)
    setNotice("")
    try {
      const state = await request(data, controller.signal)
      if (!controller.signal.aborted) success(state)
    } catch (error) {
      if (!controller.signal.aborted) setNotice(error instanceof Error ? error.message : "Could not finish setup.")
    } finally {
      if (active.current === controller) {
        active.current = null
        setPending("")
      }
    }
  }

  function chooseTrace(enabled: boolean, value = "") {
    if (first) {
      token.current = value
      setTrace(enabled)
      go("execution", initial.execution === "microvm" ? 1 : 0)
    } else {
      void call({ action: "trace", tracing: enabled, token: value }, "Saving…", onDone)
    }
  }

  const suggestions = step === "access" ? models : initial.catalogs[provider] ?? []
  const filter = input.trim()
  const matching = [...new Set([model, ...suggestions])].filter(id =>
    id && id.toLowerCase().includes(filter.toLowerCase()))
  if (search && filter && !matching.includes(filter)) matching.push(filter)

  const options: Partial<Record<Step, string[]>> = {
    settings: ["Provider and model", "Logfire tracing", "Sandbox and upload permissions"],
    provider: Object.values(providers),
    region: regions,
    model: matching,
    access: matching,
    choice: ["Continue", "Start fresh"],
    trace: ["Skip · keep statistics local", "Connect personal Logfire project"],
    execution: ["Local · work on this machine", "AWS sandbox · configure deployment and permissions"],
  }
  const rows = options[step] ?? []
  const focus = Math.max(0, Math.min(index, rows.length - 1))

  function submit() {
    const value = input.trim()
    switch (step) {
      case "settings":
        if (focus === 0) go("provider", names.indexOf(provider))
        else if (focus === 1) go("trace", initial.tracing ? 1 : 0)
        else onSandbox()
        break
      case "provider": {
        const next = names[focus]
        setProvider(next)
        setModel(next === initial.provider ? initial.model : "")
        secret.current = ""
        if (next === "modal") go("region", regions.indexOf(region))
        else if (next === "self-hosted") go("endpoint", 0, endpoint)
        else go("model")
        break
      }
      case "region":
        setRegion(rows[focus])
        if (region !== rows[focus]) setModel("")
        go("model")
        break
      case "endpoint":
        try {
          const url = new URL(value)
          if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search ||
              url.hash || /[?#\\\s]/.test(value)) throw new Error()
        } catch {
          setNotice("Enter a complete HTTP or HTTPS base URL without a key, query or fragment.")
          return
        }
        setEndpoint(value.replace(/\/+$/, ""))
        if (value !== endpoint) setModel("")
        go("model")
        break
      case "model":
        if (!matching[focus]) return
        setModel(matching[focus])
        go("key")
        break
      case "key":
        if (!value && !custom && !reusable) return setNotice("Enter a credential to continue.")
        secret.current = value
        void call({ action: "refresh", ...candidate, key: value }, "Refreshing models…", state => {
          const listed = state.catalogs[provider] ?? []
          setModels(listed)
          // A Modal deployment's name is private. Prefer a discovered hostname to an example.
          if (modal && model.startsWith("my-model.") && listed.length && !state.notice) setModel(listed[0])
          go("access")
          setNotice(state.notice ?? "")
        })
        break
      case "access":
        if (!matching[focus]) return
        setModel(matching[focus])
        void call({ action: "verify", ...candidate, model: matching[focus] }, "Checking tool access…", () => {
          if (first) go("trace")
          else go("choice")
        })
        break
      case "choice":
        void call({ action: "save", ...candidate }, "Saving…", state =>
          onDone({ ...state, choice: focus === 0 ? "continue" : "fresh" }))
        break
      case "trace":
        if (focus === 0) chooseTrace(false)
        else go("token")
        break
      case "token":
        if (!value && !initial.logfireAvailable) return setNotice("Enter a personal write token, or go back to Skip.")
        chooseTrace(true, value)
        break
      case "execution":
        void call({ action: "save", ...candidate, tracing: trace, token: token.current,
          execution: focus === 0 ? "local" : "microvm" }, "Saving…", state => {
          onDone(state)
          if (focus === 1) onSandbox()
        })
        break
    }
  }

  function edit(update: (previous: string) => string) {
    setInput(previous => update(previous).slice(0, masked ? 8192 : 2048))
    setIndex(0)
    setNotice("")
  }
  usePaste(event => {
    event.preventDefault()
    event.stopPropagation()
    if (!editable || active.current) return
    const text = new TextDecoder().decode(event.bytes).trim()
    if (/[\x00-\x1F\x7F]/.test(text)) return setNotice("Paste one line at a time.")
    edit(previous => previous + text)
  })
  useKeyboard(key => {
    key.preventDefault()
    key.stopPropagation()
    if (key.name === "escape" || key.ctrl && key.name === "c") {
      if (pending === "Saving…") return
      if (active.current) interrupt()
      else if (key.ctrl) onCancel()
      else back()
      return
    }
    if (active.current) return
    if (key.name === "return") return submit()
    if (rows.length && ["up", "down", "tab"].includes(key.name)) {
      const delta = key.name === "up" || key.name === "tab" && key.shift ? -1 : 1
      setIndex(current => (current + delta + rows.length) % rows.length)
      return
    }
    if (!editable) return
    if (key.ctrl && key.name === "u") edit(() => "")
    else if (key.name === "backspace" || key.name === "delete") edit(previous => previous.slice(0, -1))
    else if (!key.ctrl && !key.meta && key.sequence.length === 1 && key.sequence >= " ") {
      edit(previous => previous + key.sequence)
    }
  })

  const headings: Record<Step, string> = {
    settings: "Settings", provider: "Choose a provider", region: "Choose a Modal region", endpoint: "API base URL",
    model: "Choose a model", key: modal ? "Modal proxy token" : "API key", access: "Verify model access",
    choice: "Switch model", trace: "Logfire tracing", token: "Personal Logfire write token",
    execution: "Choose where tools run",
  }
  const details: Record<Step, string> = {
    settings: label + " · " + model + "  /  " + (initial.tracing ? "Tracing on" : "Tracing off"),
    provider: "Hosted providers receive your prompts, relevant files and tool results.",
    region: "Use the region in your model's hostname.",
    endpoint: "Include the API path, e.g. http://localhost:8000/v1. Keep credentials separate.",
    model: "Unverified · " + (modal || custom ? "Examples only. " : "") + "Type to search or enter a custom model ID.",
    key: (modal ? "Use wk-ID.ws-SECRET. " : "") + (reusable ? "Reuse the existing credential with Enter or type a replacement."
      : custom ? "Leave blank if this endpoint needs no key." : "Type or paste a key. Cipher stores it privately on this machine."),
    access: "A short tool check may be billable. It sends no project files or chat history.",
    choice: "Continue sends prior messages, tool results and project context to this provider on the next request. " +
      "It keeps your total spend. Start fresh keeps the original chat and starts an empty history.",
    trace: "Logfire receives full traces with prompts, replies, tool inputs and outputs, errors and timing. " +
      "Cipher screens secrets, but traces can still contain private code.",
    token: "Use a write token for your own project." + (initial.logfireAvailable ? " Press Enter to reuse your token." : ""),
    execution: "AWS uses a filtered copy. Cipher asks before uploading this project.",
  }
  const limit = Math.max(1, Math.min(10, height - 14))
  const start = Math.max(0, Math.min(focus - Math.floor(limit / 2), rows.length - limit))
  const field = masked ? "•".repeat(Math.min(input.length, 24)) : visibleText(input)
  const enter = step === "access" ? "verify" : step === "key" ? "refresh" : step === "execution" ? "save" : "select"
  const footer = pending ? pending === "Saving…" ? pending : "Esc cancel request"
    : (rows.length ? "↑↓ move   " : "") + "Enter " + enter + "   Esc " +
      (step === "provider" && mode !== "settings" ? first ? "exit" : "cancel" : "back") +
      (editable && width >= 52 ? "   Ctrl+U clear" : "")
  return (
    <box flexGrow={1} flexDirection="column" backgroundColor={colors.background} paddingX={width > 65 ? 3 : 1} paddingY={1}>
      <box flexDirection="row" gap={2} flexShrink={0}>
        <Brand />
        <text fg={colors.paper}><b>{first ? "First launch" : "Preferences"}</b></text>
      </box>
      <box height={1} />
      <text fg={colors.text}><b>{headings[step]}</b></text>
      {["key", "model", "access", "choice", "execution"].includes(step) &&
        <text fg={colors.accent} truncate>{selected}{model && !search ? "  /  " + model : ""}</text>}
      <text fg={colors.muted}>{details[step]}</text>
      {step === "key" && custom && endpoint.startsWith("http:") &&
        <text fg={colors.attention}>HTTP sends the key and prompts without transport encryption.</text>}
      <box height={1} />
      {editable && <text fg={colors.accent} truncate>{search ? "Search  " : "› "}{field.slice(-Math.max(5, width - 18))}▏</text>}
      {rows.slice(start, start + limit).map((row, i) => (
        <text key={row} fg={start + i === focus ? colors.accent : colors.text} truncate>
          {start + i === focus ? "› " : "  "}{visibleText(row)}
        </text>
      ))}
      {rows.length > limit && <text fg={colors.muted}>{focus + 1} of {rows.length}</text>}
      <box flexGrow={1} minHeight={0} />
      {notice && <text fg={colors.attention}>{visibleText(notice)}</text>}
      {pending && <text fg={colors.running}>{pending}</text>}
      <text fg={colors.muted} truncate>{footer}</text>
    </box>
  )
}
