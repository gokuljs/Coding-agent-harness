import { KeyCodes } from "@opentui/core/testing"
import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { execFileSync } from "node:child_process"
import { mkdirSync, mkdtempSync, realpathSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { act } from "react"
import { WorkspacePicker, workspaceOptions } from "./workspace"

test("workspace detection stops at the nearest Git checkout and honors explicit paths", () => {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "cipher-workspace-")))
  try {
    const root = join(base, "repo")
    const nested = join(root, "nested")
    const launch = join(nested, "app")
    mkdirSync(launch, { recursive: true })
    expect(workspaceOptions(undefined, launch)).toEqual([launch])
    execFileSync("git", ["init", "-q", root])
    expect(workspaceOptions(undefined, root)).toEqual([root])
    expect(workspaceOptions(undefined, launch)).toEqual([launch, root])
    expect(workspaceOptions(".", launch)).toEqual([launch])
    expect(workspaceOptions("..", launch)).toEqual([nested])
    execFileSync("git", ["init", "-q", "--separate-git-dir", join(base, "metadata"), nested])
    expect(workspaceOptions(undefined, launch)).toEqual([launch, nested])
  } finally {
    rmSync(base, { force: true, recursive: true })
  }
})

test.each([false, true])("choose the workspace before any project is opened (use root %p)", async (expand) => {
  const selections: string[] = []
  const terminal = await testRender(
    <WorkspacePicker
      folders={["/repo/apps/api", "/repo"]}
      onSelect={(path) => selections.push(path)}
      onExit={() => selections.push("exit")}
    />,
    { width: 48, height: 12 },
  )
  try {
    const initial = await terminal.waitForFrame((frame) => frame.includes("▸ Current folder"))
    expect(initial).toContain("MicroVM")
    expect(initial).toContain("/repo/apps/api")
    expect(initial).toContain("Enter confirm")
    if (expand) {
      act(() => terminal.mockInput.pressKey(KeyCodes.ARROW_DOWN))
      await terminal.waitForFrame((frame) => frame.includes("▸ Repository root"))
    }
    expect(selections).toEqual([])
    act(() => terminal.mockInput.pressEnter())
    expect(selections).toEqual([expand ? "/repo" : "/repo/apps/api"])
  } finally {
    act(() => terminal.renderer.destroy())
    await terminal.renderer.closed
  }
})
