export const colors = {
  background: "#000000",
  panel: "#000000",
  edge: "#414f67",
  text: "#ebeef9",
  muted: "#a6b3cd",
  accent: "#76d8ff",
  running: "#76d8ff",
  thinking: "#c8a1ff",
  success: "#72e4b8",
  attention: "#ffca74",
  error: "#ff858f",
}

// Show unprintable bytes from commands and model output as visible escapes.
export function visibleText(text: string): string {
  return text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/gu, (char) =>
    `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  )
}
