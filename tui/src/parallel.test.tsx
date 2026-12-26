import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { execFileSync } from "node:child_process"
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join, resolve } from "node:path"
import { act } from "react"
import { App } from "./app"
import type { WorkerEvent } from "./protocol"
import type { WorkerFactory } from "./sessions"
import type { SetupState } from "./setup"
import { checkoutPreview, deferredWorker, savedChats, workerLauncher, type WorkerConnection } from "./worker"

const project = resolve(import.meta.dir, "../..")
const setup: SetupState = {
  complete: true, provider: "self-hosted", model: "offline-test", execution: "local",
  endpoint: "http://127.0.0.1:1/v1", region: "", tracing: false,
  credentials: [], logfireAvailable: false, catalogs: {},
}

test("opening the diff on demand leaves the parent free and workers show only their own Git changes", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cipher-parallel-")))
  const folder = join(home, "project")
  const env = {
    PATH: process.env.PATH, UV_PROJECT_ENVIRONMENT: process.env.UV_PROJECT_ENVIRONMENT,
    HOME: home, XDG_STATE_HOME: join(home, "state"), XDG_CONFIG_HOME: join(home, "config"),
    CIPHER_RECORDINGS_DIR: join(home, "recordings"), CIPHER_EXECUTION: "local",
    CODING_AGENT_PROVIDER: setup.provider, CODING_AGENT_MODEL: setup.model, CODING_AGENT_API_KEY: "dummy",
    CODING_AGENT_BASE_URL: setup.endpoint, CIPHER_CONTEXT_WINDOW: "80000", LOGFIRE_SEND_TO_LOGFIRE: "false",
    UV_CACHE_DIR: join(home, "cache"), UV_OFFLINE: "1", UV_NO_SYNC: "1", CIPHER_BROWSER: "0", CIPHER_SOCRATICODE_ROOT: "",
  }
  const spawn = Bun.spawn
  const connections: WorkerConnection[] = []
  const opened: Extract<WorkerEvent, { type: "session_opened" }>[] = []
  const requests: string[] = []
  const failures: string[] = []
  const lookups: Promise<unknown>[] = []
  let terminal: Awaited<ReturnType<typeof testRender>> | undefined
  try {
    // Bun.spawn otherwise inherits the environment from process startup, including the user's HOME.
    Bun.spawn = new Proxy(spawn, {
      apply(target, context, args) {
        const [options] = args
        if (options.cwd === project) return Reflect.apply(target, context, [{ ...options, env }])
        return Reflect.apply(target, context, args)
      },
    })
    mkdirSync(folder)
    const git = (...args: string[]) => execFileSync("git", ["-c", "user.name=Test", "-c", "user.email=test@example.com",
      "-c", "core.hooksPath=/dev/null", ...args], { cwd: folder, env, stdio: "pipe" })
    git("init", "-q", "-b", "main")
    writeFileSync(join(folder, "sample.txt"), "original\n")
    git("add", "sample.txt")
    git("commit", "-qm", "Add initial text")
    writeFileSync(join(folder, "sample.txt"), "parent edit\n")

    // Only the SQLite chat should appear, even with a valid old snapshot in the same project.
    const savedDir = join(env.XDG_STATE_HOME, "cipher", "sessions")
    mkdirSync(savedDir, { recursive: true, mode: 0o700 })
    const { dev, ino } = statSync(folder)
    writeFileSync(join(savedDir, "225a7f74".repeat(4) + ".json"), JSON.stringify({
      workspace: folder, identity: [dev, ino], execution: "local", model: setup.model, provider: setup.provider,
      title: "Legacy chat",
      messages: [{ kind: "request", parts: [{ part_kind: "user-prompt", content: "Legacy chat" }] }],
    }), { mode: 0o600 })
    const python = resolve(project, env.UV_PROJECT_ENVIRONMENT || ".venv", "bin/python")
    execFileSync(python, ["-I", "-c", `
import sys
from pathlib import Path
from coding_agent.session_store import save
from coding_agent.worktrees import identity

folder, model, provider = sys.argv[1:]
save("da572106" * 4, {
    "workspace": folder, "identity": identity(Path(folder)), "execution": "local",
    "model": model, "provider": provider, "title": "Explain this codebase",
    "messages": [{"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "Explain this codebase"}]}],
})
`, folder, setup.model, setup.provider], { cwd: project, env })

    const workerFor: WorkerFactory = (workspace, id, mode, eager) => (receive, disconnect) => {
      const launch = workerLauncher(project, workspace, undefined, mode, id)
      const start = id || eager ? launch : deferredWorker(launch, checkoutPreview(project, workspace))
      const connection = start(event => {
        if (event.type === "session_opened") opened.push(event)
        if (event.type === "error") failures.push(event.message)
        receive(event)
      }, reason => { failures.push(reason); disconnect(reason) })
      connections.push(connection)
      return {
        send(request) {
          requests.push(request.type)
          if (request.type !== "changes") return Promise.reject(new Error("Unexpected request"))
          return connection.send(request)
        },
        close: () => connection.close(),
      }
    }
    terminal = await testRender(<App workspace={folder} setup={setup} workerFor={workerFor}
      history={workspace => {
        const lookup = savedChats(project, workspace)
        lookups.push(lookup)
        return lookup
      }} onExit={() => {}} />, { width: 180, height: 40, exitOnCtrlC: false })
    const { mockInput, renderOnce, captureCharFrame } = terminal
    async function wait(text: string, sessions: number) {
      const until = Date.now() + 10000
      do {
        await act(async () => {
          await Bun.sleep(60)
          await renderOnce()
        })
        if (failures.length) throw new Error(failures.join("\n"))
        const frame = captureCharFrame()
        if (frame.includes(text) && opened.length === sessions) return frame
      } while (Date.now() < until)
      throw new Error("Expected " + text + " in session " + sessions + "\n" + captureCharFrame())
    }
    const welcome = await wait("Message Cipher", 0)
    expect(welcome).not.toMatch(/conversations|parent edit/)
    expect(requests).toEqual([])
    act(() => mockInput.pressKey("\x07"))
    const preview = await wait("+ parent edit", 0)
    expect(preview).toContain("▸ changes")
    expect(preview).toContain("main · 1 file")
    act(() => mockInput.pressKey("\x02"))
    const history = await wait("Explain this codebase", 0)
    expect(history).not.toMatch(/Legacy chat|225a7f74|da572106/)
    expect(history).toContain("▸ conversations")
    expect(history).not.toContain("parent edit")

    act(() => mockInput.pressKey("\x0e"))
    act(() => mockInput.pressKey("\x07"))
    await wait("+ parent edit", 1)
    expect(opened[0].workspace).toBe(folder)
    expect(opened[0].model).toBe(setup.model)

    act(() => mockInput.pressKey("\x0e"))
    act(() => mockInput.pressKey("\x07"))
    const clean = await wait("No local changes", 2)
    expect(clean).not.toContain("parent edit")
    const child = opened[1]
    expect(child.id).not.toBe(opened[0].id)
    expect(child.original_workspace).toBe(folder)
    expect(child.workspace).toBe(join(env.XDG_STATE_HOME, "cipher", "store", "worktree-" + child.id))
    expect(readFileSync(join(child.workspace, "sample.txt"), "utf8")).toBe("original\n")
    writeFileSync(join(child.workspace, "sample.txt"), "child edit\n")
    act(() => mockInput.pressKey("r"))
    const updated = await wait("+ child edit", 2)
    expect(updated).not.toContain("parent edit")

    act(() => mockInput.pressKey("\x02"))
    const sessions = await wait("▸ conversations", 2)
    expect(sessions.split("\n")[5]).toContain("▏ New chat")
    expect(sessions.split("\n").map(line => line.slice(0, 25)).join("\n")).not.toContain(child.id.slice(0, 8))
    act(() => mockInput.pressArrow("down"))
    act(() => mockInput.pressArrow("down"))
    act(() => mockInput.pressEnter())
    act(() => mockInput.pressKey("\x07"))
    const back = await wait("+ parent edit", 2)
    expect(back).not.toContain("child edit")
    act(() => mockInput.pressKey("\x02"))
    const restored = await wait("Explain this codebase", 2)
    expect(restored.split("\n")[6]).toContain("▏ New chat")
    expect(readFileSync(join(folder, "sample.txt"), "utf8")).toBe("parent edit\n")
    expect(requests.every(type => type === "changes")).toBe(true)
    expect(failures).toEqual([])
  } finally {
    Bun.spawn = spawn
    if (terminal) {
      const { renderer } = terminal
      act(() => renderer.destroy())
      await renderer.closed
    }
    await Promise.allSettled([...lookups, ...connections.map(c => c.close())])
    rmSync(home, { recursive: true, force: true })
  }
}, 45000)
