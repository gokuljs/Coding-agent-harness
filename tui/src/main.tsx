import { fileURLToPath } from "node:url"
import { parseArgs } from "node:util"
import { earlyInput } from "./early-input"
import { checkSettings, setupRequest } from "./setup-request"
import { checkoutPreview, deferredWorker, errorText, preloadHistory, savedChats, workerLauncher } from "./worker"
import { resolveWorkspace } from "./workspace"

async function main() {
  const { values } = parseArgs({
    options: {
      workspace: { type: "string", short: "w" },
      execution: { type: "string" },
      resume: { type: "string" },
      preview: { type: "boolean" },
      help: { type: "boolean", short: "h" },
    },
  })
  if (values.help) {
    console.log("Usage: ./start.sh [--workspace <directory>] [--execution local|microvm] [--resume <id>] [--dev]")
    console.log("Run ./start.sh --preview to try a sample chat, upload review and Git diff without an account.")
    console.log("Cipher opens in the current directory by default. Use -w to choose another folder.")
    console.log("First launch connects a model. Use /settings, /model and /sandbox to change preferences.")
    console.log("Ctrl+N creates a chat. Ctrl+B switches conversations. Ctrl+G opens the Git diff.")
    console.log("Activity opens beside chats at 108×24 or larger. Ctrl+T, F2 or /activity toggles it.")
    console.log("Use /sessions to switch chats and /workspace <directory> to open another folder.")
    console.log("Use /reset to review and clear local Cipher data across all projects, then reopen setup.")
    return
  }
  if (values.execution !== undefined && values.execution !== "local" && values.execution !== "microvm") {
    throw new Error("Choose --execution local or --execution microvm.")
  }
  if (!process.stdin.isTTY || !process.stdout.isTTY) {
    throw new Error("Launch the coding agent in an interactive terminal.")
  }
  const workspace = values.preview ? "" : resolveWorkspace(values.workspace)
  const projectRoot = fileURLToPath(new URL("../../", import.meta.url))
  const devLogPath = process.env.CIPHER_DEV_LOG_PATH || undefined
  const requestFor = (folder: string) => setupRequest(projectRoot, folder)
  // Read local settings while OpenTUI loads. Preview never starts a Python process.
  const startup = values.preview ? undefined : checkSettings(requestFor(workspace))
  const history = startup && preloadHistory((folder, offset, toEnd) => savedChats(projectRoot, folder, offset, toEnd), workspace, startup.status, values.execution)
  const editor = values.preview ? undefined : earlyInput(workspace)
  async function loadRenderer() {
    // Give already queued terminal input a turn before loading native modules.
    if (editor) await Bun.sleep(1)
    const modules = await Promise.all([
      import("@opentui/core"), import("@opentui/react"), import("./bootstrap"),
    ])
    if (editor) {
      await Bun.sleep(1)
      // Never let the tail of a bracketed paste become commands in the TUI.
      await editor.finishPaste()
    }
    return modules
  }
  let cancelled = false
  const [{ createCliRenderer }, { createRoot }, { Bootstrap }] =
    await loadRenderer().finally(() => { cancelled = editor?.stop() ?? false })
  if (cancelled) { startup?.controller.abort(); return }
  const renderer = await createCliRenderer({ exitOnCtrlC: false, useMouse: true, targetFps: 30 })
  const root = createRoot(renderer)
  renderer.once("destroy", () => root.unmount())
  if (values.preview) {
    const { Preview } = await import("./preview")
    root.render(<Preview onExit={() => renderer.destroy()} />)
  } else root.render(
    <Bootstrap
      requestFor={requestFor}
      startup={startup}
      earlyDraft={editor?.draft}
      execution={values.execution}
      workspace={workspace}
      history={history}
      resume={values.resume}
      workerFor={(folder, resume, mode, eager) => {
        const launch = workerLauncher(projectRoot, folder, devLogPath, mode, resume)
        return resume || eager ? launch : deferredWorker(launch, checkoutPreview(projectRoot, folder))
      }}
      devLogPath={process.env.CIPHER_DEV_LOG_FALLBACK === "1" ? devLogPath : undefined}
      onExit={() => renderer.destroy()}
    />,
  )
  await renderer.closed
}

try {
  await main()
} catch (error) {
  console.error(errorText(error))
  process.exitCode = 1
}
