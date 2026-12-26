import { resolve } from "node:path"

export interface SetupState {
  complete: boolean
  provider: string
  model: string
  endpoint: string
  region: string
  execution: "local" | "microvm"
  sandboxPending?: boolean
  sandboxConfigured?: boolean
  tracing: boolean
  credentials: string[]
  logfireAvailable: boolean
  catalogs: Record<string, string[]>
  notice?: string
  resetWarning?: string
}

export type SetupResult = SetupState & { choice?: "continue" | "fresh" }

export interface SetupInput {
  action: "status" | "refresh" | "verify" | "save" | "trace" | "reset_preview" | "reset"
  provider?: string
  model?: string
  endpoint?: string
  region?: string
  key?: string
  tracing?: boolean
  token?: string
  execution?: SetupState["execution"]
}

export type SetupRequest = (input: SetupInput, signal?: AbortSignal) => Promise<SetupState>

export function checkSettings(request: SetupRequest) {
  const controller = new AbortController()
  const status = request({ action: "status" }, controller.signal)
  // A fast failure can precede the first render. Bootstrap handles it on mount.
  void status.catch(() => {})
  return { controller, status }
}

// The launcher has already synced this environment. Never send credentials to the
// conversation worker, argv, developer log, or the environment of a later call.
export function setupRequest(projectRoot: string, workspace: string): SetupRequest {
  const python = resolve(projectRoot, process.env.UV_PROJECT_ENVIRONMENT || ".venv", "bin/python")
  return async (input, signal) => {
    signal?.throwIfAborted()
    const child = Bun.spawn({
      cmd: [python, "-I", "-m", "coding_agent.setup"],
      cwd: projectRoot,
      env: { ...process.env },
      stdin: new Blob([JSON.stringify({ ...input, workspace })]),
      stdout: "pipe",
      stderr: "ignore",
    })
    const stop = () => { if (child.exitCode === null) child.kill() }
    const timeout = setTimeout(stop, 45_000)
    signal?.addEventListener("abort", stop, { once: true })
    try {
      const [code, text] = await Promise.all([child.exited, new Response(child.stdout).text()])
      signal?.throwIfAborted()
      if (code !== 0 || !text) throw new Error("Setup stopped. Retry or restart Cipher.")
      let result
      try {
        result = JSON.parse(text)
      } catch {
        throw new Error("Could not read the setup response.")
      }
      if (typeof result?.error === "string") throw new Error(result.error)
      if (typeof result?.complete !== "boolean" || !result.catalogs || !Array.isArray(result.credentials) ||
          (result.resetWarning !== undefined && typeof result.resetWarning !== "string")) {
        throw new Error("Incomplete setup response.")
      }
      return result
    } finally {
      clearTimeout(timeout)
      signal?.removeEventListener("abort", stop)
    }
  }
}
