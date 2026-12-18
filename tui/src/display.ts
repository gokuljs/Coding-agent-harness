export const colors = {
  background: "#10151b",
  panel: "#171f28",
  edge: "#344251",
  text: "#edf2f7",
  muted: "#aab7c4",
  accent: "#80d5cb",
  attention: "#f4ce85",
  error: "#ff9f99",
}

// Show unprintable bytes from commands and model output as visible escapes.
export function visibleText(text: string): string {
  return text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/gu, (char) =>
    `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  )
}
