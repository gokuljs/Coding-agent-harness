import { RGBA, StyledText, type TextChunk } from "@opentui/core"
import { colors } from "./display"

export const landingFrame = 18

// Draw each cut of the type by hand so serifs and counters survive resizing.
const slab = [
  " ##### #### ######  ###  ### ###### ###### ",
  "##  ##  ##   ##  ##  ##  ##   ##  #  ##  ##",
  "##      ##   ##  ##  ##  ##   ##     ##  ##",
  "##      ##   #####   ######   ####   ##### ",
  "##      ##   ##      ##  ##   ##     ## ## ",
  "##  ##  ##   ##      ##  ##   ##  #  ##  ##",
  " ##### #### ####    ###  ### ###### ###  ##",
]
const compact = [
  " ### ### ###  #  # #### ### ",
  "#  #  #  #  # #  # #    #  #",
  "#     #  ###  #### ###  ### ",
  "#  #  #  #    #  # #    #  #",
  " ### ### #    #  # #### #  #",
]

// Redraw the rider at each resolution. Scaling down the large silhouette
// loses the brim of the hat and the space between the horse's front legs.
const rider = [
  "         ##",
  "        ##",
  "       ##              #  #",
  "      ##             ######",
  "     ##   ###       ########",
  "    ##   #####     ##########",
  "   ### #########   ###########",
  "  #####   ####    #############",
  " #### ##  ###     ########  ####",
  " ###  #######     #######   ###",
  "###   #########  ########   ##",
  "##     ######### ########",
  "         ########### ###    ####",
  "         ##### #########   #######",
  "         #####   #######  ###   ####",
  "         #####   ############     ##",
  "         ##################",
  "          ####################",
  "        #######################",
  "       #################     ###",
  "       ################       ##",
  "       ###############        ##",
  "        #############        ###",
  "      ##############         ###",
  "     ### ##########",
  "    ###  #########",
  "   ####  ########",
  "  ####    ######",
  "  ####    #####",
  " #####   #####",
  " ####   #####",
  "#####   ####",
  "####     ###",
  "         ####",
  "          #####",
  "           ####",
]
const smallRider = [
  "      #",
  "     #          # #",
  "    #  ##      ####",
  "   #  ####    ######",
  "  ## ######  ########",
  " ####  ##    ####  ##",
  "### #####   #####  #",
  "##   #####  ####    ###",
  "      ##########   ## ###",
  "      ###  #########    #",
  "      ############",
  "     ################",
  "    ############    ##",
  "    ###########     ##",
  "   ### #######      ##",
  "  ###  ######",
  "  ##   #####",
  " ###   ####",
  "###   ####",
  "##    ###",
  "       ###",
  "        ###",
]
const tinyRider = [
  "    #     # #",
  "   # ##   ###",
  "  # #### #####",
  " ##  ##  ##  #",
  "# #####  ##   ##",
  "    #######  # ##",
  "    ##########",
  "   ###########",
  "  #######    #",
  " ##  ###",
  " ##  ##",
  "##  ##",
  "     ##",
  "      ##",
]

const black = RGBA.fromHex(colors.background)
const paper = RGBA.fromHex(colors.paper)
const sky = RGBA.fromHex("#cd1815")
const shadow = RGBA.fromHex(colors.print)
const sun = RGBA.fromHex("#ff9628")
const dust = RGBA.fromHex("#f56a1b")
const rock = RGBA.fromHex("#99130d")

// Whole cells with matching foreground and background avoid seams on terminals
// with extra line spacing. One styled run covers each horizontal strip of colour.
class Canvas {
  private pixels: RGBA[]
  private edges = new Map<number, string>()

  constructor(readonly width: number, readonly height: number) {
    this.pixels = new Array(width * height).fill(black)
  }

  rect(x: number, y: number, w: number, h: number, color: RGBA) {
    const left = Math.max(0, x), right = Math.min(this.width, x + w)
    if (left >= right) return
    for (let row = Math.max(0, y); row < Math.min(this.height, y + h); row++) {
      this.pixels.fill(color, row * this.width + left, row * this.width + right)
    }
  }

  stamp(lines: string[], left: number, top: number, color: RGBA, sx = 1, sy = 1) {
    for (const [y, line] of lines.entries()) {
      for (let x = 0; x < line.length; x++) {
        if (line[x] === " ") continue
        this.rect(left + x * sx, top + y * sy, sx, sy, color)
      }
    }
  }

  // Only the silhouette's outline needs half cells. Keep the sky colour
  // underneath the glyph so line spacing cannot expose a black seam.
  silhouette(sprite: string[], cx: number, ground: number, mirror: boolean) {
    const size = Math.max(...sprite.map(row => row.length))
    const left = cx - Math.floor(size / 2)
    for (let y = 0; y < sprite.length; y += 2) {
      const row = ground + (y - sprite.length) / 2
      for (let x = 0; x < size; x++) {
        const top = sprite[y][x] === "#", bottom = sprite[y + 1][x] === "#"
        const i = row * this.width + left + (mirror ? size - x - 1 : x)
        if (top && bottom) this.pixels[i] = black
        else if (top || bottom) this.edges.set(i, top ? "▀" : "▄")
      }
    }
  }

  render() {
    const { width, height, pixels } = this
    const chunks: TextChunk[] = []
    for (let row = 0; row < pixels.length; row += width) {
      for (let i = row; i < row + width; i++) {
        const bg = pixels[i]
        const edge = this.edges.get(i)
        const fg = edge ? black : bg
        const glyph = edge ?? (bg === black ? " " : "█")
        const last = chunks.at(-1)
        if (last?.fg === fg && last.bg === bg) last.text += glyph
        else chunks.push({ __isChunk: true, text: glyph, fg, bg })
      }
      if (row + width < pixels.length) chunks.push({ __isChunk: true, text: "\n" })
    }
    return { width, height, content: new StyledText(chunks) }
  }
}

function landscape(canvas: Canvas, ground: number, chatKey: number, frame: number) {
  const { width } = canvas
  const positions = [0.5, 0.4, 0.58, 0.47]
  const scene = (chatKey - 1) % positions.length
  const cx = Math.round(width * positions[scene])
  const remaining = (1 - frame / landingFrame) ** 2
  const radius = Math.min(ground - (ground >= 16 ? 2 : 1), Math.floor(width / 5))
  const cy = ground + Math.round(radius * remaining * 0.5)
  const slope = Math.min(3, Math.floor(ground / 8))
  canvas.rect(0, 0, width, ground + slope, sky)

  // A terminal cell is roughly twice as tall as it is wide. Leave gaps
  // around the rim of the sun for a worn, screen-printed edge.
  for (let dy = -radius; dy < 0; dy++) {
    const half = Math.round(2 * Math.sqrt(radius ** 2 - (dy + 0.5) ** 2))
    const y = cy + dy
    if (y >= ground) break
    canvas.rect(cx - half, y, 2 * half, 1, sun)
    if (radius >= 10) {
      for (const side of [-1, 1]) {
        if ((dy + scene + side) % 5 === 0) continue
        const x = cx + side * (half + 2)
        canvas.rect(x - 1, y - 1, 2, 1, sun)
      }
    }
  }
  for (let i = 0; ground >= 10 && i < 5; i++) {
    const y = Math.round(ground * (0.25 + (i * 3 % 5) * 0.12))
    const x = cx + Math.round(radius * (i % 2 ? 0.9 : -1.3) - remaining * radius)
    canvas.rect(x + i, y, Math.ceil(radius / 3), 1, dust)
  }

  // Wind-cut mesas, then a single black ridge with sparse tufts of grass.
  for (let x = 0; x < width; x += 2) {
    const t = x / width
    const distance = Math.abs(x - cx) / width
    const wave = Math.sin(t * 21 + scene) + 0.35 * Math.sin(t * 43 + scene)
    const peak = Math.min(0.33, 0.18 + 0.15 * wave)
    const y = Math.round(ground * (1 - peak * Math.min(1, distance * 5)))
    canvas.rect(x, y, 2, ground + slope - y, rock)
    const ridge = ground + Math.min(slope, Math.round(2 * slope * distance))
    canvas.rect(x, ridge, 2, slope + ground - ridge, black)
    if (distance > 0.12 && ground >= 10) {
      const grass = Math.floor(2.5 * Math.abs(Math.sin(x * 5.7 + scene) ** 5))
      canvas.rect(x, ridge - grass, 1, grass, black)
    }
  }

  const horse = ground >= 20 && width >= 65 ? rider : ground >= 13 && width >= 46 ? smallRider : tinyRider
  if (ground > horse.length / 2) canvas.silhouette(horse, cx, ground, scene % 2 === 1)
}

export function sunset(width: number, height: number, chatKey: number, frame: number) {
  if (width < compact[0].length + 2 || height < 9) return
  // Reserve the last two rows for a text heading on very short screens.
  if (height < 16) {
    const canvas = new Canvas(width, height - 2)
    landscape(canvas, height - 3, chatKey, frame)
    return canvas.render()
  }
  const canvas = new Canvas(width, height)
  const letters = width >= 96 && height >= 21 ? slab : compact
  const sy = height >= 52 && width >= 166 ? 2 : 1
  const sx = width >= 2 * letters[0].length + 4 ? sy + 1 : 1
  const titleY = Math.ceil((height - letters.length * sy - 1) * 0.75) + 1
  const titleX = Math.floor((width - letters[0].length * sx - 1) / 2)
  landscape(canvas, Math.min(titleY - 1, Math.round(height * 0.5)), chatKey, frame)
  canvas.stamp(letters, titleX + (sx > 1 ? 1 : 0), titleY + 1, shadow, sx, sy)
  canvas.stamp(letters, titleX, titleY, paper, sx, sy)
  return canvas.render()
}
