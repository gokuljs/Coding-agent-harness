import { accessSync, constants, realpathSync, statSync } from "node:fs"
import { homedir } from "node:os"
import { resolve } from "node:path"

export function resolveWorkspace(path = ".", cwd = process.cwd()): string {
  const target = path === "~" || path.startsWith("~/") ? homedir() + path.slice(1) : path
  try {
    const folder = realpathSync(resolve(cwd, target))
    accessSync(folder, constants.R_OK | constants.X_OK)
    if (statSync(folder).isDirectory()) return folder
  } catch {
    // Missing and inaccessible folders both leave the current session in place.
  }
  throw new Error("Choose an existing, readable workspace directory.")
}
