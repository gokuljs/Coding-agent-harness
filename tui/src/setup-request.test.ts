import { expect, test } from "bun:test"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join, resolve } from "node:path"
import { setupRequest } from "./setup-request"

test("startup reads only safe setup fields through a separate process", async () => {
  const home = mkdtempSync(join(tmpdir(), "cipher-settings-"))
  const before = { ...process.env }
  try {
    process.env.XDG_CONFIG_HOME = home
    process.env.OPENAI_API_KEY = "never-present-in-setup-status"
    const request = setupRequest(resolve(import.meta.dir, "../.."), import.meta.dir)
    const state = await request({ action: "status" })
    expect(state.complete).toBe(false)
    expect(state.credentials).toContain("openai")
    expect(JSON.stringify(state)).not.toContain(process.env.OPENAI_API_KEY)
    expect(Object.keys(state.catalogs)).toHaveLength(6)
    const aborted = new AbortController()
    aborted.abort()
    await expect(request({ action: "status" }, aborted.signal)).rejects.toThrow()
  } finally {
    for (const key of ["XDG_CONFIG_HOME", "OPENAI_API_KEY"]) {
      if (key in before) process.env[key] = before[key]
      else delete process.env[key]
    }
    rmSync(home, { recursive: true, force: true })
  }
})
