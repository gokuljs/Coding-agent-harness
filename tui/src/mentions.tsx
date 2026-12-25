import { lstat, opendir, realpath } from "node:fs/promises"
import { join } from "node:path"
import { useEffect, useMemo, useState } from "react"
import { colors } from "./display"

type Input = { workspace: string; draft: string; cursor: number; enabled: boolean; height: number }

const ignored = new Set(["node_modules", "__pycache__", "target", "dist", "build", "coverage", "venv",
  "_netrc", "credentials.json", "secrets.json", "service-account.json", "service_account.json"])
const privateName = /^id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?$|\.(?:key|p8|p12|pem|pfx|tfstate(?:\.backup)?)$/i
const unsafe = /[\\/\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u

function allowed(name: string) {
  return !!name && !name.startsWith(".") && !unsafe.test(name) &&
    !ignored.has(name.toLowerCase()) && !privateName.test(name)
}

// Never read file contents or recursively index the workspace. Each component
// must be a normal directory under the same canonical workspace.
async function entries(workspace: string, directory: string, signal: AbortSignal) {
  if (!(await lstat(workspace)).isDirectory()) return []
  const root = await realpath(workspace)
  const folder = join(root, directory)
  if (await realpath(folder) !== folder || signal.aborted) return []
  const names: string[] = []
  let count = 0
  for await (const file of await opendir(folder)) {
    if (signal.aborted || ++count > 2048) break
    if (!allowed(file.name)) continue
    if (file.isDirectory()) names.push(file.name + "/")
    else if (file.isFile()) names.push(file.name)
  }
  if (signal.aborted || await realpath(folder) !== folder) return []
  const order = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" })
  return names.sort((a, b) => Number(b.endsWith("/")) - Number(a.endsWith("/")) || order.compare(a, b))
}

function mention(draft: string, cursor: number) {
  if (draft.trimStart().startsWith("/")) return
  const before = draft.slice(Math.max(0, cursor - 2049), cursor)
  const token = /(?:^|\s)@((?:[^\s\\]|\\ )*)$/u.exec(before)?.[1]
  if (token === undefined || token.length > 2046) return
  const parts = token.replaceAll("\\ ", " ").split("/")
  const prefix = parts.pop()!
  if (parts.length > 32 || !parts.every(allowed) || prefix.startsWith(".") || unsafe.test(prefix)) return
  const start = cursor - token.length - 1
  const directory = parts.join("/")
  return { start, directory, prefix: prefix.toLowerCase() }
}

export function useMentions({ workspace, draft, cursor, enabled, height }: Input) {
  const limit = Math.max(0, Math.min(8, height))
  const token = enabled && limit ? mention(draft, cursor) : undefined
  const directory = token?.directory
  const [listing, setListing] = useState<{ workspace: string; directory: string; names: string[] }>()
  const [index, setIndex] = useState(0)
  const [closed, setClosed] = useState(false)

  useEffect(() => {
    setIndex(0)
    setClosed(false)
  }, [workspace, draft, cursor])

  useEffect(() => {
    if (directory === undefined) {
      setListing(undefined)
      return
    }
    const controller = new AbortController()
    entries(workspace, directory, controller.signal).catch(() => []).then(names => {
      if (!controller.signal.aborted) setListing({ workspace, directory, names })
    })
    return () => controller.abort()
  }, [workspace, directory])

  const prefix = token?.prefix
  const matches = useMemo(() => {
    if (closed || prefix === undefined || !listing || listing.workspace !== workspace || listing.directory !== directory) return []
    return listing.names.filter(name => name.toLowerCase().startsWith(prefix))
      .map(name => "@" + (directory ? directory + "/" : "") + name)
  }, [closed, prefix, listing, workspace, directory])
  const active = Math.min(index, Math.max(0, matches.length - 1))
  const first = Math.max(0, active - limit + 1)

  return {
    rows: matches.slice(first, first + limit),
    selected: active - first,
    move(step: number) {
      const size = matches.length
      if (size) setIndex(i => (i + step % size + size) % size)
    },
    close() { setClosed(true) },
    choose() {
      if (!token || !matches[active]) return
      const path = matches[active].replaceAll(" ", "\\ ")
      const tail = draft.slice(cursor).replace(/^(?:[^\s\\,;!?)\]}]|\\ )*/u, "")
      const left = draft.slice(0, token.start) + path
      const space = !path.endsWith("/") && (!tail || tail.startsWith(" "))
      const text = left + (space && !tail ? " " : "") + tail
      return { text, cursor: left.length + Number(space) }
    },
  }
}

export function Mentions({ menu }: { menu: ReturnType<typeof useMentions> }) {
  if (!menu.rows.length) return null
  return <box flexDirection="column" flexShrink={0}>
    {menu.rows.map((name, index) => {
      const current = index === menu.selected
      return <box key={name} height={1} paddingX={1} flexDirection="row"
        backgroundColor={current ? colors.selected : colors.background}>
        <text fg={colors.accent} flexShrink={0}>{current ? "› " : "  "}</text>
        <text fg={current ? colors.text : colors.secondary} truncate wrapMode="none">{name}</text>
      </box>
    })}
  </box>
}
