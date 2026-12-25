import { fileURLToPath } from "node:url"
import { resolve } from "node:path"

export interface Deployment {
  profile: string
  region: string
  pins: Record<string, { image: string; version: string }>
  override: string
}

export interface SandboxState extends Deployment {
  source: string
  preferred: string
  project: string
  allowed: boolean
  destination: string
  notice?: string
  account?: string
  managed?: boolean
}

export type SandboxRequest =
  | { action: "status" | "local" | "revoke" | "cancel" }
  | { action: "discover"; profile: string; region: string }
  | { action: "allow"; destination: string }
  | { action: "save"; data: Deployment }
  | { action: "plan"; profile: string; region: string; role: string; toolchain: string; namespaces: boolean }
  | { action: "apply"; token: string }

export type SandboxReply = SandboxState | { text: string; token: string } | { mode: string } | { data: Deployment } | { cancelled: boolean }
export interface SandboxConnection {
  request(input: SandboxRequest): Promise<SandboxReply>
  close(): void
}

// Only this connection can confirm a reviewed plan. Closing it discards the in-memory authorization.
export function sandboxConnection(workspace: string): SandboxConnection {
  const root = fileURLToPath(new URL("../../", import.meta.url))
  const python = resolve(root, process.env.UV_PROJECT_ENVIRONMENT || ".venv", "bin/python")
  const child = Bun.spawn({
    cmd: [python, "-I", "-m", "coding_agent.sandbox_setup", workspace],
    cwd: root, stdin: "pipe", stdout: "pipe", stderr: "ignore",
  })
  const output = child.stdout.pipeThrough(new TextDecoderStream()).getReader()
  let closed = false
  const unavailable = () => new Error("Sandbox settings are unavailable. Reopen /sandbox.")
  return {
    async request(input) {
      if (closed) throw unavailable()
      child.stdin.write(JSON.stringify(input) + "\n")
      await child.stdin.flush()
      let text = ""
      while (!text.endsWith("\n")) {
        const chunk = await output.read()
        if (chunk.done) throw unavailable()
        text += chunk.value
        if (text.length > 3_200_000) throw unavailable()
      }
      let reply
      try { reply = JSON.parse(text) } catch { throw unavailable() }
      if (typeof reply?.error === "string") throw new Error(reply.error)
      if (!reply || typeof reply !== "object") throw unavailable()
      return input.action === "cancel" ? { cancelled: true } : reply
    },
    close() {
      closed = true
      child.stdin.end()
    },
  }
}
