export const colors = {
  background: "#000000",
  panel: "#080808",
  selected: "#141414",
  focused: "#202020",
  secondary: "#909090",
  edge: "#444444",
  text: "#ededed",
  muted: "#999999",
  accent: "#ffcb1f",
  running: "#82a1ff",
  thinking: "#94acff",
  success: "#53d59a",
  attention: "#ffca74",
  error: "#ff858f",
}

// Show unprintable bytes from commands and model output as visible escapes.
export function visibleText(text: string): string {
  return text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/gu, (char) =>
    `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  )
}
