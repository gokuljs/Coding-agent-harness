import { createCliRenderer } from "@opentui/core"
import { createRoot } from "@opentui/react"
import { fileURLToPath } from "node:url"
import { parseArgs } from "node:util"
import { App } from "./app"
import { errorText, workerLauncher } from "./worker"
import { WorkspacePicker, workspaceOptions } from "./workspace"

async function main() {
  const { values } = parseArgs({
    options: {
      workspace: { type: "string", short: "w" },
      execution: { type: "string" },
      help: { type: "boolean", short: "h" },
    },
  })
  if (values.help) {
    console.log("Usage: ./start.sh [--workspace <directory>] [--execution local|microvm] [--dev]")
    return
  }
  if (!process.stdin.isTTY || !process.stdout.isTTY) {
    throw new Error("Launch the coding agent in an interactive terminal.")
  }
  const folders = workspaceOptions(values.workspace)
  const projectRoot = fileURLToPath(new URL("../../", import.meta.url))
  const devLogPath = process.env.CIPHER_DEV_LOG_PATH || undefined
  const renderer = await createCliRenderer({ exitOnCtrlC: false, useMouse: true, targetFps: 30 })
  const root = createRoot(renderer)
  renderer.once("destroy", () => root.unmount())
  const exit = () => renderer.destroy()
  function start(workspace: string) {
    root.render(
      <App
        workspace={workspace}
        startWorker={workerLauncher(projectRoot, workspace, devLogPath, values.execution)}
        devLogPath={process.env.CIPHER_DEV_LOG_FALLBACK === "1" ? devLogPath : undefined}
        onExit={exit}
      />,
    )
  }
  if (folders.length === 2) {
    root.render(<WorkspacePicker folders={folders} onSelect={start} onExit={exit} />)
  } else {
    start(folders[0])
  }
  await renderer.closed
}

try {
  await main()
} catch (error) {
  console.error(errorText(error))
  process.exitCode = 1
}
