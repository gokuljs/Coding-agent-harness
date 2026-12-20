import { expect, test } from "bun:test"
import { execFileSync } from "node:child_process"
import { mkdirSync, mkdtempSync, realpathSync, rmSync } from "node:fs"
import { homedir, tmpdir } from "node:os"
import { join } from "node:path"
import { resolveWorkspace } from "./workspace"

test("workspace paths resolve to existing folders before a session can be replaced", () => {
  expect(resolveWorkspace("~", "/")).toBe(realpathSync(homedir()))
  expect(resolveWorkspace("~/", "/")).toBe(realpathSync(homedir()))
  expect(() => resolveWorkspace(import.meta.path)).toThrow("existing")
  expect(() => resolveWorkspace("missing", import.meta.path)).toThrow("existing")
})

test("launch uses the current directory inside and outside Git unless a workspace is explicit", () => {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "cipher-workspace-")))
  try {
    const root = join(base, "repo")
    const nested = join(root, "nested")
    const launch = join(nested, "app")
    mkdirSync(launch, { recursive: true })
    expect(resolveWorkspace(undefined, launch)).toBe(launch)
    execFileSync("git", ["init", "-q", root])
    expect(resolveWorkspace(undefined, root)).toBe(root)
    expect(resolveWorkspace(undefined, launch)).toBe(launch)
    expect(resolveWorkspace(".", launch)).toBe(launch)
    expect(resolveWorkspace("..", launch)).toBe(nested)
    execFileSync("git", ["init", "-q", "--separate-git-dir", join(base, "metadata"), nested])
    expect(resolveWorkspace(undefined, launch)).toBe(launch)
    expect(resolveWorkspace(root, launch)).toBe(root)
  } finally {
    rmSync(base, { force: true, recursive: true })
  }
})
