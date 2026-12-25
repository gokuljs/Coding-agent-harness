import { useSyncExternalStore } from "react"
import { colors } from "./display"

// One clock keeps all visible indicators in sync, even when a new row appears.
const frames = "▛▜▟▙"
const listeners = new Set<() => void>()
let frame = 0
let timer: ReturnType<typeof setInterval> | undefined

function subscribe(update: () => void) {
  listeners.add(update)
  if (timer === undefined) {
    timer = setInterval(() => {
      frame = (frame + 1) % frames.length
      for (const notify of listeners) notify()
    }, 120)
  }
  return () => {
    listeners.delete(update)
    if (listeners.size === 0) {
      clearInterval(timer)
      timer = undefined
      frame = 0
    }
  }
}

const staticSubscription = () => () => {}
const currentFrame = () => frames[frame]
const staticFrame = () => "▣"

export function BoxLoader({ color = colors.running }: { color?: string }) {
  const reduced = process.env.CIPHER_REDUCED_MOTION === "1"
  const glyph = useSyncExternalStore(reduced ? staticSubscription : subscribe, reduced ? staticFrame : currentFrame)
  return <text width={1} height={1} flexShrink={0} fg={color}>{glyph}</text>
}
