import { createCliRenderer } from "@opentui/core"
import { createRoot } from "@opentui/react"
import { resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { parseArgs } from "node:util"
import { App } from "./app"
import { errorText, workerLauncher } from "./worker"

async function main() {
  const { values } = parseArgs({
    options: {
      workspace: { type: "string", short: "w" },
      execution: { type: "string" },
      demo: { type: "boolean" },
      help: { type: "boolean", short: "h" },
    },
  })
  if (values.help) {
    console.log("Usage: ./start.sh [--workspace <directory>] [--execution local|microvm] [--demo] [--dev]")
    return
  }
  if (!process.stdin.isTTY || !process.stdout.isTTY) {
    throw new Error("Launch the coding agent in an interactive terminal.")
  }
  const workspace = resolve(values.workspace ?? process.cwd())
  const projectRoot = fileURLToPath(new URL("../../", import.meta.url))
  const devLogPath = process.env.CIPHER_DEV_LOG_PATH || undefined
  const renderer = await createCliRenderer({ exitOnCtrlC: false, useMouse: true, targetFps: 30 })
  const root = createRoot(renderer)
  renderer.once("destroy", () => root.unmount())
  root.render(
    <App
      workspace={workspace}
      startWorker={workerLauncher(projectRoot, workspace, values.demo ?? false, devLogPath, values.execution)}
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
