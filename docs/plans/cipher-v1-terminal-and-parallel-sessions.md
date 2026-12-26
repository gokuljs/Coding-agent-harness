# Cipher v1 terminal and parallel sessions

Run `cipher` from an existing project folder or use `cipher --workspace /path/to/project`. From the Cipher checkout you can also use `./start.sh --workspace /path/to/project`. An empty directory, an untracked subfolder such as `exp/`, a repository without commits and a linked Git worktree all work. Keep Cipher's private settings and history outside the chosen folder.

You can type while the terminal and settings load. In a configured chat, press **Enter** once to queue your first message. Cipher checks the folder and model destination before sending it. A request ID prevents a duplicate delivery. If startup fails, check the retained text before retrying. You can keep typing a second draft while the first waits.

Chats start at full width. Press **Ctrl+B** for conversations or **Ctrl+G** for pending edits or Git changes. These panels open beside the chat at 68 columns or wider and fill smaller screens. Only one panel opens at a time. Selecting a conversation closes the panel and restores its draft.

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

1. Open Cipher in a temporary folder. Ask it to create a small text file. Approve any requested actions.
2. Use **Ctrl+N** to start another chat in that folder. Each worker has its own transcript, approvals, costs and workspace. Switch with **Ctrl+B**, **↑/↓** and **Enter**. Each chat retains its draft.
3. The first file operation snapshots eligible files on disk, including uncommitted work. A live chat keeps its own file versions and incorporates its successful writes. Reopening a closed local chat starts its next workspace from disk. A pending proposal keeps its original version checks.
4. Try changes to different files in each chat. Eligible edits go directly into the selected folder. Cipher creates no branches, commits or additional Git worktrees. If both chats start with the same file and the first saves a change, the second cannot silently replace it.
5. Press **Ctrl+G** to inspect a pending diff or use `/apply` to review it. Review a pending proposal before continuing that conversation. **Ctrl+N** starts another task without discarding it.

For scripts, run `cipher run "your task" --output json` in the target folder. When no check applies, a safe edit can succeed with `verification=unverified`. The TUI holds edits to existing files for review in that case. The [approval guide](../../APPROVALS.md#what-reaches-your-folder) covers both interfaces, failed checks and recovery.

## Local history and reset

Cipher stores chat summaries, masked transcripts, prompt receipts and pending changes in `$XDG_STATE_HOME/cipher/store/history.sqlite3`. The default path is `~/.local/state/cipher/store/history.sqlite3`. Keep the database private. Recovery stores actual file contents. The Sessions panel reads the newest 64 titles for the selected folder first and loads more as you navigate. Reopening a chat shows recent messages while the worker restores its full history. Use `cipher --resume <session-id>` to reopen one directly.

Old JSON sessions stay off the list. Use `cipher reset --legacy-only` to remove them while keeping SQLite history. For a fresh setup across projects use `cipher reset`, `./start.sh reset` or `/reset`. Read the warning about unfinished work. **Enter** cancels. Confirm with **y** only if you can discard drafts and pending edits. The terminal closes its workers before deletion. If another process has a session open, close it and retry. Unattended resets require `--yes`.

Full reset removes the selected local history, old JSON chats, default recordings, saved credentials, settings, sandbox selection, upload permissions and verification trust. An alternate HOME leaves the operating system account's verification trust intact. Project files, Git history and worktrees, personal skills, custom recordings, shell and `.env` credentials, Terraform state and AWS resources remain. Configure Cipher again and approve any new uploads.

| Control | What it does |
| --- | --- |
| Ctrl+N | Create a conversation and focus its prompt. |
| Ctrl+B or `/sessions` | Focus conversations. Use **↑/↓** and **Enter** to select a chat. Press **Ctrl+B** again to hide the panel. |
| Ctrl+G or `/changes` | Inspect pending edits or Git changes. Use arrows to select a file, **PgUp/PgDn** to scroll and **r** to refresh. A **↳** continues the preceding line. Press **Ctrl+G** again to hide the panel. |
| Ctrl+T, F2 or `/activity` | Show or hide activity for this conversation. |
| Ctrl+O | In the composer or transcript, switch between compact tool summaries and the full log, including call IDs and repeated errors. |
| `@` in the prompt | Browse workspace paths. **Tab** or **Enter** inserts the selected path. **Esc** dismisses the list and keeps the draft. Selecting a path does not send its contents. |
| Tab, Shift+Tab, Esc | Move focus forward, move back or return from a panel to chat. |
| `/settings`, `/model`, `/sandbox` | Change defaults, switch models or manage execution and uploads. |
| `/reset` | Review the reset, then press **y** to clear local Cipher data across projects and reopen setup. **Enter** or **Esc** cancels. |
| `/usage`, `/agents` | Review token and cost totals or inspect this session's specialists. |
| `/merge`, `/cancel` | Retry integration for an older linked session or cancel the current task. |
| **x** in Sessions | Confirm closing a live chat. Review outstanding patches first. |

## Startup measurements

Run these commands from a configured Cipher checkout. The [benchmark](../../benchmarks/startup.py) launches the installed command in a 120×36 terminal with echo disabled. It creates a temporary project and history. The large fixture puts 1,001 of 10,000 chats in the active folder, with a long conversation first. A [separate test](../../tests/test_session_store.py) checks that listing titles skips 1,000 older JSON files.

```sh
.venv/bin/python benchmarks/startup.py
.venv/bin/python benchmarks/startup.py --wait-for-welcome --chats 10000 --runs 12
.venv/bin/python benchmarks/startup.py --worker
```

The table shows milliseconds on the same Mac with Bun 1.3.14. Each pair gives the median and 95th percentile across 100 repeat launches. The baseline used the JSON launcher at `5eb67db`. The SQLite run used `304ba16`. Typing measures process start to visible input. The benchmark then presses **Ctrl+B** immediately. Selecting the first chat measures time to the latest saved reply.

| History | Action | JSON median / p95 | SQLite median / p95 | p95 target |
| --- | --- | ---: | ---: | ---: |
| Empty | Type | 368.7 / 382.7 | 83.5 / 96.5 | 100 |
| Empty | Open Sessions | 18.9 / 20.5 | 188.5 / 203.2 | 100 |
| 10,000 | Type | 372.0 / 404.7 | 90.0 / 106.2 | 100 |
| 10,000 | Open Sessions | 428.5 / 474.8 | 240.0 / 281.3 | 100 |
| 10,000 | Show latest reply | 1896.9 / 2091.9 | 96.9 / 125.1 | 200 |

With 10,000 chats the reply preview met its target. Typing and immediate Sessions missed theirs. The early composer accepts text while OpenTUI loads. Pressing **Ctrl+B** at that point includes the remaining renderer startup time, which also explains the empty-history regression. In 12 additional launches with 10,000 chats, waiting for the welcome screen first gave a median of 23.8 ms and a p95 of 171.8 ms for Sessions. That smaller sample is diagnostic.

- **First launch** on each fresh profile was measured separately. With empty history, the first character took 1559.3 ms before and 253.5 ms after. With 10,000 chats the first character, Sessions and latest reply took 395.1, 360.7 and 2035.4 ms before and 94.2, 256.4 and 103.9 ms after. The OS file cache stayed enabled.
- **Dependency installation** in a separate temporary checkout with existing caches took 715.3 ms for `uv sync --locked` and 85.4 ms for `bun install --frozen-lockfile`. Repeat launches reuse the installed dependencies.
- **Worker and CLI** timings come from one repeat run with a loopback test model. The TUI showed the submitted user turn after 2377.4 ms and the test reply after 2441.4 ms. All typed characters arrived once. The CLI reached the model after 1705.3 ms and exited after 2042.4 ms. The fixture itself took 0.24 ms to respond. Real inference latency depends on the provider.
- **Sandbox** verification in a fresh native sandbox took 69.1 ms. The integration suite simulates the MicroVM protocol. These measurements exclude AWS startup.

## Implementation and review order

### Task 1: Track session identity and publication

Check [worker events](../../tests/test_worker_supervisor.py) and [the terminal protocol](../../tui/src/protocol.test.ts). The worker identifies the session before replay. It reports applied files separately from the end of a turn.

### Task 2: Isolate parallel work

The [terminal integration tests](../../tui/src/parallel.test.tsx) cover two workers in a repository root and in an untracked subfolder. They compare the index, branches and worktrees before and after the run. [Local publication tests](../../tests/test_prompt_workspace.py) and [recovery tests](../../tests/test_recovery.py) cover review, interrupted writes and replaced directories.

### Task 3: Keep live chats running

Review [the app tests](../../tui/src/app.test.tsx) with duplicate approval IDs. Selecting a different chat leaves the first worker alive. Changing directories with `/workspace` replaces the current chat after its safety checks.

### Task 4: Inspect changes and focus

Check the panels at 180×40 and 80×24. The [welcome screen tests](../../tui/src/welcome.test.tsx) cover resizing, prompt focus and file selection. The [two-worker test](../../tui/src/parallel.test.tsx) creates a temporary repository, switches live chats and checks the selected session and pending diff. [Git previews](../../tests/test_session_diff.py) distinguish staged, unstaged, added, deleted and previously merged files. Previews are bounded. They cannot authorize a merge.

### Task 5: Store preferences privately

[Private settings](../../tests/test_private_settings.py) live under `$XDG_CONFIG_HOME/cipher` or `~/.config/cipher`. Shell overrides take precedence. [The setup helper](../../tui/src/setup-request.ts) receives secrets over its own input stream. Enter keys only in the masked fields.

[Reset tests](../../tests/test_reset.py) exercise pending warnings, shared profiles, linked paths and the files that survive cleanup. Use **Revoke project uploads** in `/sandbox` to clear a single project grant.

### Task 6: Verify provider access

Review [provider tests](../../tests/test_model_providers.py) for OpenAI, Anthropic, Google Gemini, OpenRouter, Modal and custom OpenAI-compatible endpoints. Discovery supplies suggestions. The separate tool check may cost money and sends no existing chat or project files.

### Task 7: Start and reopen the terminal

[Startup tests](../../tui/src/bootstrap.test.tsx) exercise credential setup, interrupted AWS configuration, resume and slow catalog refresh. Returning users can type while the model list refreshes.

### Task 8: Preserve session costs

[Usage tests](../../tests/test_usage_history.py) cover per-model spending and older snapshots. An unavailable price stays unknown. Session costs remain available with tracing disabled.

### Task 9: Review a new model destination

[Continue](../../tests/test_switching.py) keeps the live tools, workspace, history and costs. The new provider receives the previous context on the next request. If local compatibility checks fail, the current worker keeps its previous model. [Start fresh](../../tui/src/preferences.test.tsx) opens a separate chat and keeps the old one available.

### Task 10: Control Logfire export

Connecting a personal project enables full traces in new chats. Prompts, replies and tool output may contain private code. [Skip](../../tests/test_setup_tracing.py) stops active tracing and discards buffered transcript text. It cannot recall previously exported events.

### Task 11: Select or provision AWS images

Follow the [MicroVM guide](../../infra/microvm/README.md). Review the account, region, image versions and deployment plan before approval. The [deployment tests](../../tests/test_microvm_deploy.py) reject a changed plan.

### Task 12: Review uploads and patches

[Upload tests](../../tests/test_microvm_access.py) cover shared project grants, revocation and cancellation. Use `/apply` in the owning chat to review saved proposals. Other guest state expires with the guest. Review [task approvals](../../APPROVALS.md) for the scope of each decision.

### Task 13: Check older linked sessions

The following merge and resolution checks apply only to older sessions with registered linked checkouts. [The coordinator](../../tests/test_session_integration.py) builds a disposable combined worktree and checks both revisions again before publishing. [Fresh checks](../../tests/test_merge_checks.py) must run and pass. A documentation-only change with no applicable checks stays separate. Unsupported AWS file changes, including binary replacements, also block the merge. Inspect the child worktree when automatic verification cannot proceed.

### Task 14: Approve the exact conflict resolution

[The resolver](../../tests/test_resolution.py) sends eligible conflicting text to the session model without tools or chat history. This can incur model charges. The [worker](../../tests/test_worker_merge.py) shows the tested diff and requires a separate decision. Denial, cancellation or changed files invalidate that review.

### Task 15: Run the checks

Use Bun 1.3.14 or later. The Python tests need working native isolation and loopback. The Terraform tests use a mocked provider. See the MicroVM guide for optional Linux guest and local package checks.

```sh
(cd tui && bun test && bun run typecheck)
LOGFIRE_SEND_TO_LOGFIRE=false uv run --locked python -m unittest discover -s tests -v
(cd infra/microvm && terraform init -backend=false -lockfile=readonly && terraform fmt -check -recursive && terraform validate && terraform test)
```
