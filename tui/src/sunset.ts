import { RGBA, StyledText, type TextChunk } from "@opentui/core"
import { colors } from "./display"

export const landingFrame = 18

// The two cuts share a baseline. The small one keeps open counters on short screens.
const display = [
  " ####  #### #####  ##  ## ###### ##### ",
  "##      ##  ##  ## ##  ## ##     ##  ##",
  "##      ##  ##  ## ##  ## ##     ##  ##",
  "##      ##  #####  ###### #####  ##### ",
  "##      ##  ##     ##  ## ##     ####  ",
  "##      ##  ##     ##  ## ##     ## ## ",
  " ####  #### ##     ##  ## ###### ##  ##",
]
const compact = [
  " #### ### ####  #  # #### #### ",
  "##     #  #   # #  # #    #   #",
  "##     #  ####  #### ###  #### ",
  "##     #  #     #  # #    #  # ",
  " #### ### #     #  # #### #   #",
]

const black = RGBA.fromHex(colors.background)
const paper = RGBA.fromHex("#fff2d6")
const shadow = RGBA.fromHex("#f75a1f")
const light = RGBA.fromHex("#fff5b0")
const amber = RGBA.fromHex("#ffba42")
const orange = RGBA.fromHex(colors.accent)
const coral = RGBA.fromHex("#ff5534")
const scarlet = RGBA.fromHex("#f73b32")
const ridges = ["#d93139", "#8d2243", "#491c40", "#22132e"].map(c => RGBA.fromHex(c))

// The sun moves along the horizon and the valley changes with each conversation.
const scenes = [
  { sun: 0.53, phase: 0 },
  { sun: 0.36, phase: 2.1 },
  { sun: 0.64, phase: 3.7 },
  { sun: 0.45, phase: 5.3 },
]

export function sunset(width: number, height: number, chatKey: number, frame: number) {
  if (width < compact[0].length + 2 || height < 9) return
  const pixels = new Array<RGBA>(width * height).fill(black)
  function rect(x: number, y: number, w: number, h: number, color: RGBA) {
    const left = Math.max(0, x), right = Math.min(width, x + w)
    if (left >= right) return
    for (let row = Math.max(0, y); row < Math.min(height, y + h); row++) {
      pixels.fill(color, row * width + left, row * width + right)
    }
  }

  const letters = width >= 92 && height >= 21 ? display : compact
  const sy = height >= 48 && width >= 148 ? 2 : 1
  const sx = Math.max(1, Math.min(sy + 1, (width - 6) / letters[0].length))
  const titleHeight = letters.length * sy + 1
  const titleY = Math.round((height - titleHeight) * 0.75)
  const titleX = Math.floor((width - Math.round(letters[0].length * sx) - 1) / 2)
  const horizon = Math.min(titleY - 1, Math.round(height * 0.38))
  const { sun, phase } = scenes[(chatKey - 1) % scenes.length]
  const cx = Math.round(width * sun)
  const remaining = (1 - frame / landingFrame) ** 2

  // Large bands of flat colour keep the sky readable in a coarse terminal grid.
  const sky = [scarlet, coral, coral, orange, orange, amber]
  for (let y = 0; y < horizon; y++) {
    rect(0, y, width, 1, sky[Math.floor(y / horizon * sky.length)])
  }
  const size = Math.max(2, Math.floor(width / 18))
  const radius = Math.max(1, Math.min(Math.round(horizon * 0.46), Math.floor(width / 10)))
  for (let i = 0; i < 6; i++) {
    const x = Math.round(width * (0.06 + i * 0.17 + 0.06 * Math.sin(i + phase) - remaining * 0.1))
    const y = Math.floor(horizon * (0.15 + (i * 3 % 7) * 0.08))
    rect(x, y, size, 1, orange)
    rect(x - size, y + 1, size * 3, 1, amber)
    rect(x + 2 * size + 2, y + 1, 2, 1, amber)
  }

  const cy = horizon - Math.round(radius * (0.7 - remaining))
  for (let dy = -radius; dy < radius; dy++) {
    if (cy + dy >= horizon) break
    // A terminal cell is roughly twice as tall as it is wide.
    const half = Math.round(Math.sqrt(radius ** 2 - (dy + 0.5) ** 2)) * 2
    rect(cx - half, cy + dy, 2 * half, 1, light)
  }

  // Layer the mountain silhouettes from back to front, in two-column steps.
  for (const [layer, color] of ridges.entries()) {
    for (let x = 0; x < width; x += 2) {
      const t = x / width
      const slope = Math.abs(t - sun) / (t < sun ? sun : 1 - sun)
      const peak = Math.sin(17 * t + phase + layer * 2) + 0.45 * Math.sin(43 * t + layer)
      const high = (0.83 - 0.12 * layer) * slope + 0.12 * peak - 0.09
      const y = Math.round(horizon * (1 - high))
      rect(x, y, 2, horizon - y, color)
    }
  }

  // Broken bands of reflected sky narrow towards the viewer.
  const water = titleY - horizon - 1
  for (let i = 0; i < water; i++) {
    const fade = 1 - i / water
    const offset = Math.round(Math.sin(i * 5 + phase + remaining * 4) * radius * 0.4)
    const length = Math.round(radius * 1.7 * fade)
    const y = horizon + i
    const swath = Math.round((width / 2) * fade)
    rect(cx - swath, y, 2 * swath, 1, ridges[i < water / 4 ? 2 : 3])
    rect(cx - length + offset, y, 2 * length, 1, i % 2 ? coral : amber)
    rect(cx - length + offset - 4, y, 2, 1, coral)
    rect(cx + length + offset + 2, y, 2, 1, orange)
  }

  // The near shore frames the wordmark. Stagger the trees along each bank.
  for (const side of [-1, 1]) {
    const bank = side === -1 ? cx : width - cx
    for (let d = 0; d < bank; d += 2) {
      const t = d / bank
      const x = side === -1 ? d : width - d - 2
      const y = Math.round(horizon * (0.78 + 0.49 * t ** 0.7) + Math.sin(14 * t + phase + side))
      rect(x, y, 2, titleY - y, black)
      if (t < 0.55 && d % 6 === 0 && height >= 21) {
        const h = Math.round(horizon * (0.27 + 0.18 * Math.cos(d + phase)) * (1 - t))
        for (let i = 0; i < h; i++) {
          const reach = Math.floor((i + 1) / 3)
          rect(x - reach, y - h + i, 2 + 2 * reach, 1, black)
        }
      }
    }
  }

  // Paint the shadow first. Narrow glyphs have room for a vertical offset only.
  for (const offset of [1, 0]) {
    for (const [y, line] of letters.entries()) {
      for (let x = 0; x < line.length; x++) {
        if (line[x] === " ") continue
        const start = Math.round(x * sx)
        rect(titleX + start + (sx < 1.8 ? 0 : offset), titleY + y * sy + offset,
          Math.round((x + 1) * sx) - start, sy, offset ? shadow : paper)
      }
    }
  }

  // Matching foreground and background fill the entire cell even with extra leading.
  const chunks: TextChunk[] = []
  for (let row = 0; row < pixels.length; row += width) {
    for (let i = row; i < row + width;) {
      const color = pixels[i]
      const start = i++
      while (i < row + width && pixels[i] === color) i++
      chunks.push({ __isChunk: true, text: (color === black ? " " : "█").repeat(i - start), fg: color, bg: color })
    }
    if (row + width < pixels.length) chunks.push({ __isChunk: true, text: "\n" })
  }
  return { width, height, content: new StyledText(chunks) }
}
