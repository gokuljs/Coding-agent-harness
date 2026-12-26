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
  // One column by half a row is approximately square. The tallest formation
  // fits in six radii. Spread its towers apart when there are spare columns.
  const radius = Math.min(10, Math.floor((width - 4) / 6), Math.floor(height / 3))
  if (radius < 3) return
  const step = Math.min(radius + Math.round(radius * 0.4), Math.floor((width - 2 * radius) / 4))
  const rise = radius + Math.floor(radius / 3)
  const heights = formations[(chatKey - 1) % formations.length]
  const columns = heights.map((levels, i) => {
    const x = i % 3, y = Math.floor(i / 3)
    return { levels, x: (x - y) * step, y: Math.floor((x + y) * radius / 2), delay: 2 * x }
  }).filter(c => c.levels).sort((a, b) => a.y - b.y)

  const w = 4 * step + 2 * radius
  const top = Math.min(...columns.map(c => c.y - (c.levels - 1) * rise))
  const bottom = Math.max(...columns.map(c => c.y)) + 2 * radius
  const h = Math.ceil((bottom - top) / 2)
  const pixels = new Uint8Array(w * h * 2)
  for (const column of columns) {
    for (let level = 0; level < column.levels; level++) {
      // The base is visible immediately. Upper blocks accelerate into place.
      const delay = column.delay + (level - 1) * 4
      const progress = Math.min(1, Math.max(0, (frame - delay) / 10))
      const rest = column.y - top - level * rise
      const y = level === 0 ? rest : Math.round((rest + 2 * radius) * progress ** 2) - 2 * radius
      const light = level === column.levels - 1 && column.y >= radius ? 6 : 5
      for (let u = -radius; u < radius; u++) {
        const col = w / 2 + column.x + u
        const inset = Math.floor((Math.abs(u + 0.5) + radius % 2) / 2)
        const side = u < 0 ? light - 2 : light - 4
        for (let v = inset; v < 2 * radius - inset; v++) {
          if (y + v >= 0) pixels[(y + v) * w + col] = v < radius - inset ? light : side
        }
      }
    }
  }

  // Pack two pixel rows into each terminal row. Merge adjacent equal colors
  // so an animation frame updates one text buffer instead of hundreds of nodes.
  const chunks: TextChunk[] = []
  for (let y = 0; y < 2 * h; y += 2) {
    for (let x = 0; x < w; x++) {
      const upper = pixels[y * w + x], lower = pixels[(y + 1) * w + x]
      const fg = shades[upper], bg = shades[lower]
      const glyph = upper === lower ? (upper ? "█" : " ") : "▀"
      const last = chunks.at(-1)
      if (last?.fg === fg && last.bg === bg) last.text += glyph
      else chunks.push({ __isChunk: true, text: glyph, fg, bg })
    }
    if (y + 2 < 2 * h) chunks.push({ __isChunk: true, text: "\n" })
  }
  return { width: w, height: h, content: new StyledText(chunks) }
}
