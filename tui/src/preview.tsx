import { useTerminalDimensions } from "@opentui/react"
import { App } from "./app"
import type { ChangedFile } from "./protocol"
import type { WorkerFactory } from "./sessions"
import type { SetupState } from "./setup"

const setup: SetupState = {
  provider: "offline", model: "demo", execution: "microvm", complete: true, credentials: [],
  endpoint: "", region: "", catalogs: {}, tracing: false, logfireAvailable: false,
}
const patch: ChangedFile = {
  path: "src/cart.ts", status: "M", owned: true, additions: 2, deletions: 1,
  text: `@@ -1,3 +1,4 @@
 export function itemCount(n: number) {
-  return n + " items"
+  const unit = n === 1 ? " item" : " items"
+  return n + unit
 }`,
}
const details = `Send filtered project files to AWS?
Project: /work/example
Destination: arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher-microvm · version 1.0 · AWS profile default credentials
This includes non-ignored new files and future sessions in this project’s linked worktrees. AWS charges may apply. Revoke future uploads in /sandbox. Files already sent cannot be recalled.`

// Only the initial chat resumes the sample. New chats start empty.
const offlineWorker: WorkerFactory = (workspace, id) => emit => {
  emit({ type: "status", phase: id ? "approval" : "idle" })
  if (id) {
    emit({ type: "session_opened", workspace, id, model: setup.model })
    emit({ type: "execution_mode", mode: "microvm" })
    emit({ type: "sandbox_status", status: "checking" })
    emit({ type: "context", model: setup.model, used: 1240, capacity: 16000, reserved: 4000,
      input_limit: 12000, estimated: true, breakdown: { conversation: 1240 } })
    emit({ type: "message", role: "user", text: "Fix the item count" })
    emit({ type: "message", role: "assistant", text: "I fixed the label. Can I run the tests?" })
    emit({ type: "approval_required", approval_id: "sample", name: "upload_project", details })
  }
  let reviewing = !!id
  let pending: ReturnType<typeof setTimeout> | undefined
  function finish(cancelled = false) {
    clearTimeout(pending)
    pending = undefined
    if (!reviewing) emit({ type: "status", phase: "idle" })
    emit({ type: "message", role: "assistant", text: cancelled
      ? "Preview cancelled." : "This chat is local to the preview. No model was called." })
  }

  return {
    async close() { clearTimeout(pending) },
    async send(request) {
      if (request.type === "changes") {
        emit({ type: "changes", branch: "preview", files: id ? [patch] : [], truncated: false })
      } else if (request.type === "approval") {
        reviewing = false
        emit({ type: "approval_resolved", approval_id: request.approval_id })
        emit({ type: "status", phase: "idle" })
        emit({ type: "sandbox_status", status: "pending" })
        emit({ type: "message", role: "assistant", text: request.approved
          ? "Simulated approval. No files were sent." : "Upload denied. No files were sent." })
      } else if (request.type === "prompt") {
        emit({ type: "message", role: "user", text: request.text })
        if (reviewing) return finish()
        // Give the offline chat time to show the same running state as a live worker.
        clearTimeout(pending)
        emit({ type: "status", phase: "model" })
        pending = setTimeout(finish, 1500)
      } else if (request.type === "cancel_prompt" && pending) {
        finish(true)
      } else if (request.type === "command" && request.name === "exit") {
        emit({ type: "exit_ready" })
      } else {
        emit({ type: "warning", message: "This command is unavailable in the offline preview." })
      }
    },
  }
}

export function Preview({ onExit }: { onExit: () => void }) {
  const { width } = useTerminalDimensions()
  const keys = "Ctrl+N new  Ctrl+B chats  Ctrl+G diff  Ctrl+C exit"
  const hints = [" · No uploads or model calls  " + keys, "  " + keys,
    "  ^N new  ^B chats  ^G diff  ^C exit", "  ^N new  ^B chats  ^G diff", "  ^C exit"]
  const title = "Offline preview"
  const banner = title + (hints.find(hint => title.length + hint.length <= width - 2) ?? "")
  return <App workspace="/work/example" resume={"1".repeat(32)} workerFor={offlineWorker}
    setup={setup} onExit={onExit} previewBanner={banner} />
}
