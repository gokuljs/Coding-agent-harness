import { testRender } from "@opentui/react/test-utils"
import { expect, test } from "bun:test"
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { act, useState } from "react"
import { Mentions, useMentions } from "./mentions"

async function picker(width = 80, height = 24) {
  const root = mkdtempSync(join(tmpdir(), "cipher-mentions-"))
  const workspace = join(root, "repo")
  mkdirSync(workspace)
  for (const folder of ["src", "design docs", ".git", "node_modules", "dist"]) {
    mkdirSync(join(workspace, folder))
    writeFileSync(join(workspace, folder, "index.ts"), "source content")
  }
  for (const file of ["README.md", ".env", "credentials.json", "secret.pem", "bad\nline", "bad\u202eend", "Résumé.md"]) {
    writeFileSync(join(workspace, file), "private")
  }
  for (let i = 0; i < 12; i++) writeFileSync(join(workspace, "item" + i + ".ts"), "")
  symlinkSync(root, join(workspace, "outside"))
  symlinkSync(join(workspace, "src"), join(workspace, "alias"))
  let menu!: ReturnType<typeof useMentions>
  let set!: (draft: string, cursor?: number, enabled?: boolean, rows?: number) => void
  function Test() {
    const [input, update] = useState({ draft: "", cursor: 0, enabled: true, height: 8 })
    set = (draft, cursor = draft.length, enabled = true, height = 8) => update({ draft, cursor, enabled, height })
    menu = useMentions({ workspace, ...input })
    return <Mentions menu={menu} />
  }
  const terminal = await testRender(<Test />, { width, height, exitOnCtrlC: false })
  await terminal.renderOnce()
  return {
    get menu() { return menu },
    type: (...args: Parameters<typeof set>) => act(() => set(...args)),
    wait: (text: string) => terminal.waitForFrame(async frame => {
      if (frame.includes(text)) return true
      await act(async () => { await Bun.sleep(4) })
      return false
    }, { maxPasses: 80 }),
    async close() {
      act(() => terminal.renderer.destroy())
      await terminal.renderer.closed
      rmSync(root, { recursive: true, force: true })
    },
  }
}

test("the picker shows eight visible rows and drills into a directory without submitting", async () => {
  const app = await picker(120, 40)
  try {
    app.type("@")
    const frame = await app.wait("› @design docs/")
    expect(frame).toContain("@src/")
    expect(app.menu.rows).toHaveLength(8)
    act(() => app.menu.move(1))
    await app.wait("› @src/")
    expect(app.menu.choose()).toEqual({ text: "@src/", cursor: 5 })
    app.type("@src/")
    expect(await app.wait("› @src/index.ts")).not.toContain("source content")
    expect(app.menu.choose()).toEqual({ text: "@src/index.ts ", cursor: 14 })
  } finally { await app.close() }
})

test("completion preserves a Unicode prefix and the rest of the message", async () => {
  const app = await picker()
  try {
    const prefix = "请看 🔍 "
    app.type(prefix + "@ré please", prefix.length + 3)
    await app.wait("› @Résumé.md")
    expect(app.menu.choose()).toEqual({ text: prefix + "@Résumé.md please", cursor: prefix.length + 11 })
    app.type("See @READ, thanks", 9)
    await app.wait("› @README.md")
    expect(app.menu.choose()).toEqual({ text: "See @README.md, thanks", cursor: 14 })
    app.type("@de")
    await app.wait("› @design docs/")
    const chosen = app.menu.choose()!
    expect(chosen.text).toBe("@design\\ docs/")
    app.type(chosen.text)
    await app.wait("› @design docs/index.ts")
  } finally { await app.close() }
})

test("movement keeps selection visible on short menus and Escape restores typing", async () => {
  const app = await picker(40, 12)
  try {
    app.type("@item", 5, true, 3)
    await app.wait("› @item0.ts")
    expect(app.menu.rows).toHaveLength(3)
    act(() => app.menu.move(-1))
    await app.wait("› @item11.ts")
    expect(app.menu.selected).toBe(2)
    act(() => app.menu.close())
    expect(app.menu.rows).toHaveLength(0)
    expect(app.menu.choose()).toBeUndefined()
    app.type("@item1")
    await app.wait("› @item1.ts")
    app.type("@item1", 6, false)
    expect(app.menu.rows).toHaveLength(0)
  } finally { await app.close() }
})

test("private names, traversal, symlinks, email and steering directives never become candidates", async () => {
  const app = await picker()
  try {
    app.type("@")
    await app.wait("@src/")
    for (const draft of ["foo@example", "/steer @src", "@.git/", "@../", "@/", "@src//", "@outside/", "@src/../../",
      "@alias/", "@node_modules/", "@dist/", "@.env", "@cred", "@secret", "@bad", "@alias", "@outside"]) {
      app.type(draft)
      await act(async () => { await Bun.sleep(8) })
      expect(app.menu.rows).toEqual([])
      expect(app.menu.choose()).toBeUndefined()
    }
  } finally { await app.close() }
})
