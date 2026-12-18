import { useKeyboard } from "@opentui/react"
import { spawnSync } from "node:child_process"
import { isAbsolute, relative, resolve, sep } from "node:path"
import { useState } from "react"
import { colors, visibleText } from "./display"

export function workspaceOptions(explicit?: string, cwd = process.cwd()): [string] | [string, string] {
  if (explicit !== undefined) return [resolve(cwd, explicit)]
  const env = { ...process.env }
  // Ignore a parent process's Git checkout, e.g. when launched from a hook.
  delete env.GIT_DIR
  delete env.GIT_WORK_TREE
  delete env.GIT_COMMON_DIR
  const git = spawnSync("git", ["-c", "core.fsmonitor=false", "rev-parse", "--show-toplevel"], {
    cwd, env, encoding: "utf8", timeout: 3000, stdio: ["ignore", "pipe", "ignore"],
  })
  if (git.status !== 0 || !git.stdout) return [cwd]
  const root = git.stdout.replace(/\n$/u, "")
  if (!isAbsolute(root)) return [cwd]
  const inside = relative(root, cwd)
  if (!inside || inside === ".." || inside.startsWith(`..${sep}`) || isAbsolute(inside)) return [cwd]
  return [cwd, root]
}

interface PickerProps {
  folders: [string, string]
  onSelect: (path: string) => void
  onExit: () => void
}

export function WorkspacePicker({ folders, onSelect, onExit }: PickerProps) {
  const [selected, setSelected] = useState(0)
  useKeyboard((key) => {
    if (key.name === "escape" || (key.ctrl && key.name === "c")) {
      key.preventDefault()
      onExit()
    } else if (key.name === "down" || key.name === "up" || key.name === "tab") {
      key.preventDefault()
      setSelected((index) => 1 - index)
    } else if (key.name === "return" || key.name === "enter") {
      key.preventDefault()
      onSelect(folders[selected])
    }
  })
  return (
    <box width="100%" height="100%" backgroundColor={colors.background} paddingX={1} flexDirection="column">
      <text fg={colors.accent}>cipher · Choose a workspace</text>
      <text fg={colors.muted}>This sets the scope for memory, tools and MicroVM uploads.</text>
      <box flexGrow={1} flexDirection="column" justifyContent="center">
        {folders.map((path, index) => (
          <box key={path} flexDirection="column">
            <text fg={index === selected ? colors.accent : colors.muted}>
              {index === selected ? "▸ " : "  "}{index === 0 ? "Current folder" : "Repository root"}
            </text>
            <text paddingLeft={2} fg={colors.text} truncate>{visibleText(path).replaceAll("\n", "\\n")}</text>
          </box>
        ))}
      </box>
      <text fg={colors.muted}>↑↓ select · Enter confirm · Esc exit</text>
    </box>
  )
}
