import { RGBA, StyledText, type TextChunk } from "@opentui/core"
import { colors } from "./display"

// Heights on a 3 × 3 isometric grid. Each new conversation gets the next skyline.
const formations = [
  [0, 1, 2,  1, 3, 1,  2, 1, 0],
  [1, 2, 3,  1, 0, 2,  1, 1, 1],
  [1, 0, 3,  2, 1, 2,  3, 0, 0],
  [1, 2, 1,  3, 0, 1,  2, 1, 1],
]
const shades = [colors.background, "#672009", "#aa3409", "#e8550b", colors.accent, "#ffa340", "#ffd282"]
  .map(hex => RGBA.fromHex(hex))
export const landingFrame = 18

export function cubeArt(width: number, height: number, chatKey: number, frame: number) {
  // Cells are roughly twice as tall as they are wide. Each cube occupies
  // two columns per row, including its sloping top and bottom edges.
  const radius = Math.min(16, Math.floor((width - 4) / 6), Math.floor(height / 3))
  if (radius < 3) return
  const step = Math.min(radius + Math.round(radius * 0.4), Math.floor((width - 2 * radius) / 4))
  const rise = Math.round(radius * 0.6)
  const capHeight = Math.ceil(radius / 2)
  const heights = formations[(chatKey - 1) % formations.length]
  const columns = heights.map((levels, i) => {
    const x = i % 3, y = Math.floor(i / 3)
    return { levels, x: (x - y) * step, y: Math.round((x + y) * radius / 4), delay: 2 * x }
  }).filter(c => c.levels).sort((a, b) => a.y - b.y)

  const w = 4 * step + 2 * radius
  const peak = Math.min(...columns.map(c => c.y - (c.levels - 1) * rise))
  const bottom = Math.max(...columns.map(c => c.y)) + radius
  // A tall, narrow pane can fit more layers without stretching the cubes.
  // Build them into the base so the drop finishes at the same time.
  const spare = height - (bottom - peak)
  const extra = spare < 6 ? 0 : Math.min(3, Math.floor(spare / rise))
  const top = peak - extra * rise
  const h = bottom - top
  const cells = new Uint8Array(w * h)
  for (const column of columns) {
    const base = Math.ceil(extra * (column.levels - 1) / 2)
    for (let level = -base; level < column.levels; level++) {
      // The base is visible immediately. Upper blocks accelerate into place.
      const delay = column.delay + (level - 1) * 4
      const progress = Math.min(1, Math.max(0, (frame - delay) / 10))
      const rest = column.y - top - (level + base) * rise
      const y = level <= 0 ? rest : Math.round((rest + radius) * progress ** 2) - radius
      const light = level === column.levels - 1 && column.y >= radius / 2 ? 6 : 5
      for (let u = -radius; u < radius; u++) {
        const col = w / 2 + column.x + u
        const inset = Math.round(Math.abs(u + 0.5) / 4)
        const side = u < 0 ? light - 2 : light - 4
        for (let v = inset; v < radius - inset; v++) {
          if (y + v >= 0) cells[(y + v) * w + col] = v < capHeight - inset ? light : side
        }
      }
    }
  }

  // Fill the entire cell, including any space above and below the glyph.
  // Merge runs of one color to keep each frame in a single text buffer.
  const chunks: TextChunk[] = []
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const shade = cells[y * w + x]
      const color = shades[shade]
      const glyph = shade ? "█" : " "
      const last = chunks.at(-1)
      if (last?.fg === color) last.text += glyph
      else chunks.push({ __isChunk: true, text: glyph, fg: color, bg: color })
    }
    if (y + 1 < h) chunks.push({ __isChunk: true, text: "\n" })
  }
  return { width: w, height: h, content: new StyledText(chunks) }
}
