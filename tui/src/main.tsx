import { createCliRenderer } from "@opentui/core"
import { createRoot } from "@opentui/react"
import { fileURLToPath } from "node:url"
import { parseArgs } from "node:util"
import { App } from "./app"
import { deferredWorker, errorText, savedChats, workerLauncher } from "./worker"
import { resolveWorkspace } from "./workspace"

async function main() {
  const { values } = parseArgs({
    options: {
      workspace: { type: "string", short: "w" },
      execution: { type: "string" },
      resume: { type: "string" },
      help: { type: "boolean", short: "h" },
    },
  })
  if (values.help) {
    console.log("Usage: ./start.sh [--workspace <directory>] [--execution local|microvm] [--resume <id>] [--dev]")
    console.log("Cipher opens in the current directory by default. Use -w to choose another folder.")
    console.log("In Cipher, /workspace <directory> starts a fresh session in that folder.")
    return
  }
  if (!process.stdin.isTTY || !process.stdout.isTTY) {
    throw new Error("Launch the coding agent in an interactive terminal.")
  }
  const workspace = resolveWorkspace(values.workspace)
  const projectRoot = fileURLToPath(new URL("../../", import.meta.url))
  const devLogPath = process.env.CIPHER_DEV_LOG_PATH || undefined
  const renderer = await createCliRenderer({ exitOnCtrlC: false, useMouse: true, targetFps: 30 })
  const root = createRoot(renderer)
  const history = (folder: string) => savedChats(projectRoot, folder)
  renderer.once("destroy", () => root.unmount())
  root.render(
    <App
      workspace={workspace}
      history={history}
      resume={values.resume}
      workerFor={(folder, resume, mode) => {
        const launch = workerLauncher(projectRoot, folder, devLogPath, mode ?? values.execution, resume)
        return resume ? launch : deferredWorker(launch)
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
