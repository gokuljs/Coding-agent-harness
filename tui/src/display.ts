export const colors = {
  background: "#000000",
  panel: "#080808",
  alternateRow: "#0f0f0f",
  selected: "#141414",
  focused: "#202020",
  secondary: "#858e96",
  edge: "#444444",
  text: "#f5f0eb",
  paper: "#fff1cd",
  print: "#c51a10",
  title: "#c3ccd2",
  muted: "#9ba4ac",
  accent: "#ff862e",
  running: "#ff9d50",
  thinking: "#ffc18a",
  success: "#77d5a1",
  attention: "#ffda79",
  error: "#ff9096",
}

// Cipher names linked worktrees and branches with the same 32-digit session ID.
// Use the same eight digits as the conversations list in space-limited headings.
export function sessionHeading(name: string): string {
  return name.replace(/^(worktree-|cipher\/)([a-f0-9]{8})[a-f0-9]{24}$/, "$1$2")
}

// Show unprintable bytes from commands and model output as visible escapes.
export function visibleText(text: string): string {
  return text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/gu, (char) =>
    `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  )
}
