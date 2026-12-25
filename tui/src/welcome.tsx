import { memo } from "react"
import { homedir } from "node:os"
import { colors, visibleText } from "./display"

// Half blocks give us two square pixels per cell without terminal image protocols.
const ink: Record<string, string> = {
  k: "#000000", b: "#3f66ff", r: "#ff4127", y: "#ffcb1f", p: "#ff8fb6", w: "#f6f0e4", d: "#1d1e33",
}
const strips = [
  "yyyyybbyyyrrrbbrr", "bbwwddbbyybppryypppy", "rrybbbrdddbbb", "rrbbyyybbbprryrr",
  "yybbbrrp", "dddyybyyyr", "pprrddwwrrr", "ddrrryy", "rrrpppbbb", "bbrddrddrr",
  "rrppby", "rrbbddyy", "ppby", "rr", "wwbyybrrr", "yr", "bbr", "rrrdd",
  "bbppp", "yyyyyyybb", "yrrbb", "ddbbbp", "bbrrppww", "wppyyyrrryy",
  "pprrrryyyyy", "bbbbyrrrpprr", "bbyryyrrbyybbr", "wwyypbbbyyww",
  "yypbbyyyybbbppbbbyy", "bbdppprrbbrrrbbrr", "ddwwrrrbbyybppwwbb",
]

// C I P H E R, drawn a row at a time. The last half-cell is a red drop shadow.
const glyphs = [
  ["01111", "11000", "11000", "11000", "01111"],
  ["1111", "0110", "0110", "0110", "1111"],
  ["11110", "11001", "11110", "11000", "11000"],
  ["11001", "11001", "11111", "11001", "11001"],
  ["1111", "1100", "1110", "1100", "1111"],
  ["11110", "11001", "11110", "11011", "11001"],
]
const mark = Array.from({ length: 5 }, (_, y) => glyphs.map(g => g[y]).join("0"))

function pixels(width: number, height: number) {
  const scale = Math.max(1, Math.min(Math.floor(width / 90), Math.floor(height / 12)))
  const wordWidth = mark[0].length * scale
  const x0 = Math.floor((width - wordWidth) / 2)
  const y0 = Math.floor(height * 1.78 - 6 * scale)
  const columns = Math.min(width, strips.length)
  const barWidth = width / columns
  const bars = Array.from({ length: columns }, (_, i) => {
    const line = strips[Math.round(i * (strips.length - 1) / (columns - 1))]
    const inTitle = (i + 1) * barWidth >= x0 - 1 && i * barWidth <= x0 + wordWidth + 1
    return { line, length: Math.min(Math.round(line.length * height / 10), inTitle ? y0 - 2 : height * 2) }
  })
  function color(x: number, y: number) {
    const { length, line } = bars[Math.floor(x / barWidth)]
    if (y < length) return line[Math.floor(y * line.length / length)]
    const column = Math.floor((x - x0) / scale)
    const row = Math.floor((y - y0) / scale)
    if (mark[row]?.[column] === "1") return "w"
    if (mark[row - 1]?.[column] === "1") return "r"
    return "k"
  }
  return Array.from({ length: height }, (_, row) => {
    const runs: { top: string; bottom: string; size: number }[] = []
    for (let x = 0; x < width; x++) {
      const top = color(x, row * 2), bottom = color(x, row * 2 + 1)
      const last = runs.at(-1)
      if (last && last.top === top && last.bottom === bottom) last.size++
      else runs.push({ top, bottom, size: 1 })
    }
    return runs
  })
}

export const WelcomeArt = memo(function WelcomeArt({ width, height }: { width: number; height: number }) {
  if (width < 37 || height < 7) return <box flexGrow={1} justifyContent="center" alignItems="center">
    <text fg={ink.w}><b>C I P H E R</b></text>
  </box>
  const rows = Math.min(height, Math.round(height / 2 + 6))
  return <box height={rows} flexShrink={0} overflow="hidden">
    {pixels(width, rows).map((line, y) =>
      <text key={y} height={1} wrapMode="none" selectable={false}>
        {line.map(({ top, bottom, size }, i) => <span key={i} fg={ink[top]} bg={ink[bottom]}>
          {(top === bottom ? " " : "▀").repeat(size)}
        </span>)}
      </text>)}
  </box>
})

export function Identity({ workspace, provider, width }: {
  workspace: string; provider: string; width: number
}) {
  const home = homedir()
  const path = visibleText(workspace.startsWith(home + "/") ? "~" + workspace.slice(home.length) : workspace)
    .replace(/[\n\t]/g, " ")
  const space = Math.max(1, width - 16 - provider.length)
  return <box flexDirection="row" flexShrink={0} height={1} paddingX={width > 48 ? 3 : 1} gap={2}>
    <text fg={ink.y} flexShrink={0}><b>CIPHER</b></text>
    <text fg={colors.muted} flexShrink={0}>{visibleText(provider)}</text>
    <text fg={colors.secondary} textAlign="right" flexGrow={1} truncate wrapMode="none">
      {path.length > space ? "…" + path.slice(path.length - space + 1) : path}
    </text>
  </box>
}

export function WelcomeFooter({ width, model, mode, hint }: {
  width: number; model: string; mode: string; hint?: string
}) {
  const padding = width > 48 ? 3 : 1
  const shortcuts = hint ?? (width >= 58 ? "ctrl+n new  ctrl+b chats  ctrl+g changes" :
    width >= 42 ? "^N new  ^B chats  ^G changes" : "^N new  ^B chats  ^G diff")
  const available = width - 2 * padding - shortcuts.length - 2
  return <box height={1} flexShrink={0} paddingX={padding} flexDirection="row" gap={2}>
    {available >= 5 && <text fg={colors.muted} flexGrow={1} minWidth={0} truncate wrapMode="none">
      {visibleText(model)}{available >= model.length + mode.length + 2 && <span fg={colors.secondary}>  {mode}</span>}
    </text>}
    <text fg={colors.secondary} flexShrink={0} wrapMode="none">{shortcuts}</text>
  </box>
}
