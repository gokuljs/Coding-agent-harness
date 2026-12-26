import type { ScrollBoxRenderable } from "@opentui/core"
import { useKeyboard, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef, useState } from "react"
import { Brand } from "./brand"
import { colors, visibleText } from "./display"
import {
  sandboxConnection, type Deployment, type SandboxConnection, type SandboxRequest, type SandboxState,
} from "./sandbox-request"

type Page = "menu" | "target" | "manual" | "choose" | "provision" | "review" | "allow"

interface SandboxProps {
  workspace: string
  originalWorkspace?: string
  busy?: boolean
  onClose: () => void
  onSaved: (mode: "local" | "microvm") => void
  connect?: (workspace: string) => SandboxConnection
}

const profiles = ["cipher-base", "cipher-python", "cipher-web", "cipher-go", "cipher-rust", "cipher-fullstack"]
const empty = { profile: "", region: "", pins: {}, override: "" }
const clean = (value: string) => visibleText(value).replace(/[\n\t]/g, " ")

export function Sandbox({ workspace, originalWorkspace, busy, onClose, onSaved, connect = sandboxConnection }: SandboxProps) {
  const { width } = useTerminalDimensions()
  const connection = useRef<SandboxConnection | null>(null)
  const scroll = useRef<ScrollBoxRenderable | null>(null)
  const active = useRef(false)
  const [state, setState] = useState<SandboxState>()
  const [page, setPage] = useState<Page>("menu")
  const [index, setIndex] = useState(0)
  const [data, setData] = useState<Deployment>(empty)
  const [role, setRole] = useState("")
  const [namespaces, setNamespaces] = useState(false)
  const [toolchain, setToolchain] = useState(profiles[0])
  const [plan, setPlan] = useState({ text: "", token: "" })
  const [confirm, setConfirm] = useState(false)
  const [notice, setNotice] = useState("")
  const [pending, setPending] = useState("Checking settings…")
  const [searching, setSearching] = useState(false)
  const [created, setCreated] = useState(false)
  const shell = state?.source === "Shell"

  function go(next: Page) {
    setIndex(0)
    setPage(next)
    setConfirm(false)
    setNotice("")
    scroll.current?.scrollTo(0)
  }

  async function send(input: SandboxRequest) {
    const api = connection.current
    if (!api || active.current) return
    active.current = true
    setNotice("")
    setPending(input.action === "plan" ? "Packaging the runner and preparing a plan…"
      : input.action === "apply" ? "Applying the approved plan. Keep this terminal open…" : "Checking settings…")
    try {
      if (input.action === "discover") {
        setSearching(true)
        setPending("Looking for Cipher images in " + input.region + "…")
      }
      let response = await api.request(input)
      if (connection.current !== api) return
      if (input.action === "status" && !busy && "source" in response &&
          response.source === "Unconfigured" && response.region) {
        setState(response)
        setSearching(true)
        setPending("Looking for Cipher images in " + response.region + "…")
        response = await api.request({ action: "discover", profile: response.profile, region: response.region })
      }
      if (connection.current !== api) return
      if ("source" in response) {
        setState(response)
        go("menu")
        setToolchain(response.preferred)
        setNotice(input.action === "revoke" ? "Uploads off. Files already sent cannot be recalled."
          : input.action === "allow" ? "Uploads allowed for this project."
          : response.source === "Lookup failed" ? "" : response.notice ?? "")
      } else if ("mode" in response && (response.mode === "local" || response.mode === "microvm")) {
        onSaved(response.mode)
      } else if ("text" in response && response.token) {
        setPlan(response)
        go("review")
      } else if ("data" in response) {
        setData(response.data)
        setCreated(true)
        setState(previous => previous && { ...previous, ...response.data, source: "Discovered" })
        go("choose")
      } else if (input.action === "cancel") go("menu")
      else throw new Error("Unexpected reply. Reopen /sandbox.")
    } catch (error) {
      if (connection.current !== api) return
      if (input.action === "apply") go("provision")
      setNotice(error instanceof Error ? error.message : "Could not update sandbox settings.")
    } finally {
      if (connection.current === api) {
        active.current = false
        setSearching(false)
        setPending("")
      }
    }
  }

  useEffect(() => {
    try {
      connection.current = connect(originalWorkspace || workspace)
      void send({ action: "status" })
    } catch {
      setPending("")
      setNotice("Cannot start sandbox settings. Check the Python environment.")
    }
    return () => {
      connection.current?.close()
      connection.current = null
      active.current = false
    }
  }, [workspace, originalWorkspace, connect])

  function edit(next: Page) {
    if (!state) return
    const { profile, region, pins, override } = state
    setCreated(false)
    setData({ profile, region, pins: next === "choose" ? pins : {}, override: next === "choose" ? override : "" })
    go(next)
  }

  function search(target: Deployment) {
    if (!target.region.trim()) {
      setNotice("Enter the region where you want to look for Cipher images.")
      return
    }
    void send({ action: "discover", profile: target.profile.trim(), region: target.region.trim() })
  }

  type Row = { label: string; run?: () => void; value?: string; change?: (text: string) => void; placeholder?: string }
  const rows: Row[] = []
  const add = (label: string, run: () => void) => rows.push({ label, run })
  const field = (label: string, value: string, change: (text: string) => void, placeholder = "") =>
    rows.push({ label, value, change, placeholder })
  const cycle = (values: string[], current: string) => values[(values.indexOf(current) + 1) % values.length]
  let title = "Sandbox"
  let description = ""
  if (page === "menu" && state) {
    const unavailable = state.source === "Unavailable"
    const found = state.source === "Discovered"
    const missing = state.source === "No images"
    const failed = state.source === "Lookup failed"
    const target = [state.account, state.profile || "Default credentials", state.region].filter(Boolean).join(" · ")
    const single = state.pins.single
    if (found) {
      title = "Existing AWS sandbox"
      description = target + "\n" + (single
        ? `${single.image.split(":").at(-1)} · version ${single.version}\n${single.image}\n\n`
        : `${Object.keys(state.pins).length} Cipher images found. Review the versions before choosing one.\n\n`)
        + "Use only images you trust. Project uploads require separate permission."
    } else if (missing) {
      title = "Set up an AWS sandbox"
      description = target + "\nNo Cipher images found. Check the account and region before creating one.\n"
        + "You can review the Terraform plan before applying it. AWS charges may apply."
    } else if (failed) {
      title = "Could not check AWS"
      description = target + "\n" + (state.notice || "Retry the lookup or change your AWS profile and region.")
    } else {
      description = state.project + "\n" + (unavailable ? "AWS settings unavailable" :
        state.source === "Unconfigured" ? "Choose an AWS region to look for an existing sandbox." :
        state.source + " · " + state.preferred + " · " + target)
        + (state.destination ? `\nUploads ${state.allowed ? "on" : "off"} for ${state.destination}` : "")
        + (busy ? "\nFinish the current turn before switching modes." : "")
    }
    if (state.allowed || busy) description += "\nRevocation stops new uploads. Files already sent cannot be recalled."
    if (!busy) {
      if (found && single) add("Trust and use existing sandbox", () => void send({ action: "save",
        data: { profile: state.profile, region: state.region, pins: state.pins, override: state.override } }))
      else if (found) add("Review existing images", () => edit("choose"))
      else if (missing) add("Create new sandbox", () => edit("provision"))
      else if (failed) add("Retry AWS lookup", () => search(state))
      add("Use Local", () => void send({ action: "local" }))
      if (!found && Object.keys(state.pins).length) add("Review AWS deployment", () => edit("choose"))
      if (!shell && !unavailable) {
        add("Change AWS profile or region", () => edit("target"))
        add("Enter an image manually", () => edit("manual"))
        if (state.managed) add("Update with Terraform", () => edit("provision"))
      }
    }
    if (!busy && state.destination && !state.allowed) add("Allow project uploads…", () => go("allow"))
    add("Revoke project uploads", () => void send({ action: "revoke" }))
  } else if (page === "allow" && state) {
    title = "Allow project uploads?"
    description = `${state.project}\n${state.destination}\nAWS receives filtered files, including non-ignored new files, on first workspace use. This permission covers linked sessions and future uploads. Charges may apply.`
    add("Cancel", () => go("menu"))
    add("Allow uploads", () => void send({ action: "allow", destination: state.destination }))
  } else if (page === "choose") {
    title = "Review AWS deployment"
    const pins = Object.keys(data.pins)
    description = `${data.profile || "Default credentials"} · ${data.region}\n`
      + (created && !role ? "Attach the operator policy from Terraform outputs to your AWS identity.\n" : "")
      + pins.map(name => `${name} · ${data.pins[name].image} · v${data.pins[name].version}`).join("\n")
      + "\nOnly trust runner images you have reviewed. Guest capabilities are checked on first use."
    if (!shell && !data.pins.single) {
      const automatic = pins.includes(state?.preferred ?? "") ? state?.preferred : pins.find(p => p === "cipher-fullstack")
      const choices = automatic ? ["", ...pins] : pins
      add("Image    " + (data.override || (automatic ? "Auto · " + automatic : "Choose a toolchain")), () =>
        setData({ ...data, override: cycle(choices, data.override) }))
      if (!automatic && !data.override) description += "\nPress Space to select an available toolchain."
    }
    add(shell ? "Use shell configuration" : "Trust and use AWS", () => void send({ action: "save", data }))
  } else if (page === "manual" || page === "provision" || page === "target") {
    if (page !== "provision") {
      field("AWS profile", data.profile, profile => setData({ ...data, profile }), "Default credentials")
      field("Region", data.region, region => setData({ ...data, region }), "us-east-1")
    }
    if (page === "target") {
      title = "Find an AWS sandbox"
      description = "Find Cipher images in this account and region. Nothing is uploaded."
      add("Find existing sandbox", () => search(data))
    } else if (page === "manual") {
      title = "Use a deployed image"
      description = "Pin an image you trust. Cipher checks guest capabilities on first use and asks separately before uploading files."
      const pin = data.pins.single ?? { image: "", version: "" }
      field("Image ARN", pin.image, image => setData({ ...data, pins: { single: { ...pin, image } } }), "arn:aws:lambda:…")
      field("Version", pin.version, version => setData({ ...data, pins: { single: { ...pin, version } } }), "Pinned numeric version")
      add("Trust and use AWS", () => {
        if (!pin.image.trim()) { setIndex(2); setNotice("Enter an image ARN or go back to find an existing sandbox.") }
        else if (!pin.version.trim()) { setIndex(3); setNotice("Enter the image version, for example 1.0.") }
        else void send({ action: "save", data })
      })
    } else {
      title = "Provision with Terraform"
      description = [state?.account, data.profile || "Default credentials", data.region].filter(Boolean).join(" · ") + "\n"
        + "Terraform will plan a private S3 bucket, IAM roles and policies, and Lambda images. Builds, storage, logs and guests may cost money. No resources change until you approve the plan.\n"
        + "Only enable namespaces for a reviewed runner. This grants ALL guest OS capabilities. Without verified isolation, commands stay disabled."
      field("Operator role", role, setRole, "Optional · attach the policy yourself")
      add("Toolchain    " + toolchain, () => setToolchain(cycle(profiles, toolchain)))
      add("Runner namespaces    " + (namespaces ? "On · ALL capabilities" : "Off"), () => setNamespaces(!namespaces))
      add("Build and review plan", () => void send({ action: "plan", profile: data.profile, region: data.region,
        toolchain, namespaces, role }))
    }
  } else if (page === "review") {
    title = confirm ? "Apply this plan and incur AWS charges?" : "Review the Terraform plan"
    description = plan.text
  }

  useKeyboard(key => {
    if (active.current) {
      key.preventDefault()
      if (searching && (key.name === "escape" || key.ctrl && key.name === "c")) {
        connection.current?.close()
        connection.current = null
        active.current = false
        setSearching(false)
        setPending("")
        go("menu")
        try {
          connection.current = connect(originalWorkspace || workspace)
          setState(previous => previous && { ...previous, source: "Lookup failed", notice: "AWS lookup cancelled.",
            pins: {}, override: "", managed: false, account: undefined })
        } catch {
          setNotice("Reopen /sandbox to retry.")
        }
      }
      return
    }
    const name = key.name
    const back = name === "escape" || name === "f3" || (key.ctrl && name === "c")
    const pageUp = name === "pageup" || name === "f7"
    const pageDown = name === "pagedown" || name === "f8"
    if (rows[index]?.change && !back && !pageUp && !pageDown && !["tab", "up", "down", "return"].includes(name)) return
    key.preventDefault()
    key.stopPropagation()
    if (back) {
      if (confirm) setConfirm(false)
      else if (page === "review") void send({ action: "cancel" })
      else if (page === "menu") onClose()
      else go("menu")
    } else if (pageUp || pageDown) {
      scroll.current?.scrollBy(pageUp ? -0.75 : 0.75, "viewport")
    } else if (page === "review") {
      if (name === "up" || name === "down") scroll.current?.scrollBy(name === "up" ? -1 : 1)
      else if (!key.ctrl && name.toLowerCase() === "a") setConfirm(true)
      else if (name === "return" && confirm) void send({ action: "apply", token: plan.token })
    } else if (page === "menu" && (name === "r" || name === "f5")) {
      if (state && ["Lookup failed", "Discovered", "No images"].includes(state.source)) search(state)
      else void send({ action: "status" })
    } else if (rows.length) {
      if ((name === "left" || name === "right" || name === "space") && page !== "menu" && index < rows.length - 1) {
        rows[index].run?.()
      } else if (name === "return" && rows[index].run && (page !== "provision" || index === rows.length - 1)) {
        rows[index].run()
      } else if (["up", "down", "tab", "return"].includes(name)) {
        const delta = name === "up" || (name === "tab" && key.shift) ? -1 : 1
        setIndex(previous => (previous + delta + rows.length) % rows.length)
      }
    }
  })

  if (searching) {
    title = "Checking AWS"
    description = pending
  }
  const descriptionRows = page === "review" ? undefined : visibleText(description).split("\n")
    .reduce((count, line) => {
      const lines = Math.ceil(Bun.stringWidth(line) / Math.max(1, width - 4))
      return count + (lines > 1 ? lines + 1 : 1)
    }, 0)
  const footer = page === "review" ? (confirm ? "Enter Apply  Esc Return to review" : "↑↓ Scroll  PgUp/PgDn Page  a Approve  Esc Cancel")
    : page === "provision" || page === "choose" ? "Tab Next  Space Toggle  PgUp/PgDn Scroll  Enter Continue  Esc Back"
    : page === "manual" || page === "target" ? "Tab Next  Shift+Tab Previous  Enter Continue  Esc Back"
    : "↑↓ Move  Enter Choose  " + (page === "menu" ? "r Refresh  " : "") + "Esc Back"
  return (
    <box flexDirection="column" flexGrow={1} backgroundColor={colors.background} paddingX={2} paddingY={1} gap={1}>
      <box flexDirection="row" gap={2} flexShrink={0}>
        <Brand />
        <text fg={colors.paper} flexShrink={1}><b>{title}</b></text>
      </box>
      <scrollbox key={page} ref={scroll} height={descriptionRows} flexShrink={1} flexGrow={page === "review" ? 1 : 0} minHeight={1} scrollX={false}>
        <text fg={colors.text} wrapMode={page === "review" ? "char" : "word"}>{visibleText(description)}</text>
      </scrollbox>
      {!searching && rows.length > 0 && <box flexDirection="column" flexShrink={0}>
        {rows.map((row, position) => {
          const focused = position === index
          const tint = focused ? colors.accent : colors.text
          return (
            <box key={row.label.split("    ")[0]} flexDirection="row" height={1}>
              <text fg={tint} width={row.change ? 18 : "100%"} truncate>{focused ? "› " : "  "}{row.label}</text>
              {row.change && <input flexGrow={1} value={clean(row.value ?? "")} maxLength={256} focused={focused && !pending}
                onInput={row.change} placeholder={row.placeholder} textColor={tint} focusedTextColor={colors.accent}
                backgroundColor={colors.background} focusedBackgroundColor={colors.background} />}
            </box>
          )
        })}
      </box>}
      {page !== "review" && <box flexGrow={1} />}
      {!searching && (pending || notice) &&
        <text fg={colors.attention} flexShrink={0} maxHeight={3}>{visibleText(pending || notice)}</text>}
      <text fg={colors.muted} flexShrink={0}>{searching ? "Esc cancel lookup" : pending ? "Please wait…" : footer}</text>
    </box>
  )
}
