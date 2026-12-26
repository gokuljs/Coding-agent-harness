# Cipher v1 terminal and parallel sessions

Launch `./start.sh` in the project or use `./start.sh --workspace /path/to/project`. A fresh composer waits for the first request before reserving a checkout. Use `./start.sh --resume <session-id>` to open a saved chat directly.

Chats start at full width. Press **Ctrl+B** for conversations or **Ctrl+G** for Git changes. These panels open beside the chat at 68 columns or wider and fill smaller screens. Only one panel opens at a time. Selecting a conversation closes the panel and restores its draft.

## Follow a task

After the first message, Activity opens on the right at 108 columns and 24 rows or larger. **Ctrl+T** hides or restores it without moving the cursor out of the composer. Each open chat remembers your choice. In smaller terminals, **Ctrl+T** opens Activity full screen. Press it again to return to the conversation. **F2** and `/activity` also toggle Activity.

Activity shows pending decisions first, then agents, recent tools and usage. A tilde marks an estimate. A missing cost means the worker has no price to report. A waiting agent may be waiting on another agent. Only a review request needs your decision. A count tells you when other chats need review. Use **Ctrl+B** to open those chats.

Use **Tab** to reach the agents. A pending review comes first in the tab order. Move with **↑/↓**, then press **Enter** to inspect the task, files and checks. **PgUp/PgDn** scroll the details. Press **Esc** to return to the list and **Esc** again to type.

## Try the layout offline

Run `./start.sh --preview` to try an upload review without a model call or file upload. At 108×24 or larger, press **Tab** twice to move past the pending review to the agents. Press **Enter** to inspect the tester and **↓** to inspect the editor. Press **Ctrl+T** to hide Activity. Press **Ctrl+G** to inspect the sample diff, then **Esc** to return. Press **Ctrl+N** and send a message. A rotating box marks the simulated run for 1.5 seconds. Press **Ctrl+B** and choose the earlier chat to return to the review. **Ctrl+C** exits.

New chats cycle through four mountain sunsets with shifting clouds and reflections on the water. You can type while the sun rises. The animation pauses when a panel has focus and stops after about 1.4 seconds. Set `CIPHER_REDUCED_MOTION=1` for a still scene and a static activity indicator.

Open and saved chats appear together, newest activity first. The highlighted background marks the active chat. The arrow tracks keyboard selection even when a reply moves a row. **Review** means a decision is waiting.

## Use the Cipher font

On macOS, import [Cipher.terminal](../../tui/Cipher.terminal) in Terminal → Settings → Profiles. Open a window with the Cipher profile and run `./start.sh` from the project. The profile uses 15 pt PT Mono, a black background and an orange cursor. It leaves your default profile unchanged.

Other terminals use their own font settings. Choose PT Mono with bold enabled for the same text style throughout Cipher.

## Try two chats

1. Use a temporary Git repository on a branch with at least one commit. Start a task in the first chat.
2. Leave a draft in the first chat. Press **Ctrl+N** or open **Ctrl+B** and select **+ new conversation**. Send another task. Each worker has its own transcript, tools, approvals, costs and workspace.
3. Press **Ctrl+G** to inspect the selected checkout. Press **Ctrl+B**, use **↑/↓** to select the first chat and press **Enter**. Its draft returns while the second worker stays open. Press **Ctrl+G** to check the first chat's changes.
4. Review and apply any remote patch in its own chat with `/apply`. An idle chat with no verified changes has nothing to merge.
5. Watch the session list. A child waits while its parent is busy or dirty. Once the parent is ready, Cipher checks the combined tree. A successful clean merge advances the local branch. Conflicts require a separate review. Cipher never pushes a session merge.

| Control | What it does |
| --- | --- |
| Ctrl+N | Create a conversation and focus its prompt. |
| Ctrl+B or `/sessions` | Focus conversations. Use **↑/↓** and **Enter** to select a chat. Press **Ctrl+B** again to hide the panel. |
| Ctrl+G or `/changes` | Focus Git changes. Use arrows to select a file, **PgUp/PgDn** to scroll and **r** to refresh. A **↳** continues the preceding line. Press **Ctrl+G** again to hide the panel. |
| Ctrl+T, F2 or `/activity` | Show or hide activity for this conversation. |
| Ctrl+O | In the composer or transcript, switch between compact tool summaries and the full log, including call IDs and repeated errors. |
| `@` in the prompt | Browse workspace paths. **Tab** or **Enter** inserts the selected path. **Esc** dismisses the list and keeps the draft. Selecting a path does not send its contents. |
| Tab, Shift+Tab, Esc | Move focus forward, move back or return from a panel to chat. |
| `/settings`, `/model`, `/sandbox` | Change defaults, switch models or manage execution and uploads. |
| `/reset` | Review the reset, then press **y** to clear Cipher’s saved credentials and preferences and reopen setup. **Enter** or **Esc** cancels. |
| `/usage`, `/agents` | Review token and cost totals or inspect this session's specialists. |
| `/merge`, `/cancel` | Retry a stopped local merge or cancel the current task or merge. |
| **x** in Sessions | Confirm closing a live chat. Review outstanding patches first. |

## Implementation and review order

### Task 1: Track session identity and publication

Check [worker events](../../tests/test_worker_supervisor.py) and [the terminal protocol](../../tui/src/protocol.test.ts). The worker identifies the session before replay. It reports applied files separately from the end of a turn.

### Task 2: Isolate parallel work

The first worker reserves the checkout. [Worktree tests](../../tests/test_session_worktrees.py) cover simultaneous starts, separate branches based on committed HEAD, selected subdirectories and resume locks. Uncommitted parent changes stay in the original checkout. A second writer needs a usable Git branch.

### Task 3: Keep live chats running

Review [the app tests](../../tui/src/app.test.tsx) with duplicate approval IDs. Selecting a different chat leaves the first worker alive. Changing directories with `/workspace` replaces the current chat after its safety checks.

### Task 4: Inspect changes and focus

Check the panels at 180×40 and 80×24. The [welcome screen tests](../../tui/src/welcome.test.tsx) cover resizing, prompt focus and file selection. The [two-worker test](../../tui/src/parallel.test.tsx) creates a temporary repository, edits separate checkouts and switches back to verify the selected session and diff. [Git previews](../../tests/test_session_diff.py) distinguish staged, unstaged, added, deleted and previously merged files. Previews are bounded. They cannot authorize a merge.

### Task 5: Store preferences privately

[Private settings](../../tests/test_private_settings.py) live under `$XDG_CONFIG_HOME/cipher` or `~/.config/cipher`. Shell overrides take precedence. [The setup helper](../../tui/src/setup-request.ts) receives secrets over its own input stream. Enter keys only in the masked fields.

Finish active work and save drafts before using `/reset`. Confirmation closes open chats and removes the active `settings.json`, including provider keys, the Logfire token and AWS image selection. Saved chats, existing backups, shell variables, `.env`, AWS credentials, Terraform state and project upload grants remain. Use **Revoke project uploads** in `/sandbox` to clear a project grant.

### Task 6: Verify provider access

Review [provider tests](../../tests/test_model_providers.py) for OpenAI, Anthropic, Google Gemini, OpenRouter, Modal and custom OpenAI-compatible endpoints. Discovery supplies suggestions. The separate tool check may cost money and sends no existing chat or project files.

### Task 7: Start and reopen the terminal

[Startup tests](../../tui/src/bootstrap.test.tsx) exercise credential setup, interrupted AWS configuration, resume and slow catalog refresh. Returning users can type while the model list refreshes.

### Task 8: Preserve session costs

[Usage tests](../../tests/test_usage_history.py) cover per-model spending and older snapshots. An unavailable price stays unknown. Session costs remain available with tracing disabled.

### Task 9: Review a new model destination

[Continue](../../tests/test_switching.py) keeps the live tools, worktree, history and costs. The new provider receives the previous context on the next request. If local compatibility checks fail, the current worker keeps its previous model. [Start fresh](../../tui/src/preferences.test.tsx) opens a separate chat and keeps the old one available.

### Task 10: Control Logfire export

Connecting a personal project enables full traces in new chats. Prompts, replies and tool output may contain private code. [Skip](../../tests/test_setup_tracing.py) stops active tracing and discards buffered transcript text. It cannot recall previously exported events.

### Task 11: Select or provision AWS images

Follow the [MicroVM guide](../../infra/microvm/README.md). Review the account, region, image versions and deployment plan before approval. The [deployment tests](../../tests/test_microvm_deploy.py) reject a changed plan.

### Task 12: Review uploads and patches

[Upload tests](../../tests/test_microvm_access.py) cover shared project grants, revocation and cancellation. Use `/apply` in the owning chat before its guest expires. Review [task approvals](../../APPROVALS.md) for the scope of each decision.

### Task 13: Merge only tested changes

[The coordinator](../../tests/test_session_integration.py) builds a disposable combined worktree and checks both revisions again before publishing. [Fresh checks](../../tests/test_merge_checks.py) must run and pass. A documentation-only change with no applicable checks stays separate. Unsupported AWS file changes, including binary replacements, also block the merge. Inspect the child worktree when automatic verification cannot proceed.

### Task 14: Approve the exact conflict resolution

[The resolver](../../tests/test_resolution.py) sends eligible conflicting text to the session model without tools or chat history. This can incur model charges. The [worker](../../tests/test_worker_merge.py) shows the tested diff and requires a separate decision. Denial, cancellation or changed files invalidate that review.

### Task 15: Run the checks

Use Bun 1.3.14 or later. The Python tests need working native isolation and loopback. The Terraform tests use a mocked provider. See the MicroVM guide for optional Linux guest and local package checks.

```sh
(cd tui && bun test && bun run typecheck)
LOGFIRE_SEND_TO_LOGFIRE=false uv run --locked python -m unittest discover -s tests -v
(cd infra/microvm && terraform init -backend=false -lockfile=readonly && terraform fmt -check -recursive && terraform validate && terraform test)
```
