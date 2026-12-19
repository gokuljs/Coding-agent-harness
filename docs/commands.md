# Cipher commands

## Choose a workspace

Run `./start.sh --workspace /path/to/project` to open a specific folder. Use `--workspace .` to stay in the current folder.

Without `--workspace`, Cipher checks whether you started in a Git subfolder. Use **↑/↓** to choose the current folder or the repository root, then press **Enter**. The current folder is selected first. **Esc** exits before the session starts. Outside Git, Cipher uses the current folder.

That choice sets the scope for project instructions, memory, skills, file tools and MicroVM uploads. For example, choosing `apps/api` keeps `apps/web` out of the sandbox. Choosing their repository root can include both.

## Use the composer

Enter a command on its own line and press **Enter**. You can use `/context`, `/feedback`, `/checks` and `/diagnostics` during a run. Wait for **Ready** before starting the other commands in this table.

| Command | What it does |
| --- | --- |
| `/context` | Shows input usage by category, the model window, the space reserved for a reply and the automatic compaction thresholds. |
| `/memory` | Lists saved project knowledge and offers pending suggestions for review. Use `/memory review` to go straight to pending changes. |
| `/verify` | Reruns applicable checks for changed files, or for detected package manifests if no files changed. Use **Esc** or `/verify cancel` to stop running and queued checks for this turn. A new prompt or `/verify` resumes checks. |
| `/feedback` | Shows the execution environment, detected package roots and enabled checks without starting tools. |
| `/checks` | Shows current checks, stale results and recent runs by revision. |
| `/diagnostics` | Lists current findings, separating new, existing and unclassified issues. |
| `/trust` | Lists this workspace’s trusted verification commands. Use `/trust revoke <id>` to remove one. |
| `/skills` | Lists available skills, their sources and which are active. Use `/skills code-review` to activate one, or include `$code-review` in your prompt. |
| `/microcompact` | Trims older tool results without calling the model or changing project memory. |
| `/compact` | Asks the model to summarize the conversation and queues useful project facts for review. You can continue the current task. |
| `/exit` | Reviews pending suggestions before closing. With an empty queue, asks the model to extract lasting facts first. This can incur provider costs. |
| `/clear` | Reviews pending and newly extracted suggestions before clearing the conversation. Saved project memory remains available. |

Use `/steer <message>` to redirect an active run. In MicroVM mode, use `/apply` to review sandbox changes before copying them to the local project.

## Approve a verification command

Press **Tab** to focus the preview. Check the command, directory, execution environment and image version. Use **←/→** to choose **Deny**, **Approve once** or **Trust command**, then press **Enter**.

Trust applies to that command and its definitions in this workspace. A changed script needs fresh approval. Cipher stores grants outside the project and identifies them by a short ID. Model requests to run Bash, edit files or apply a sandbox patch still need their own approval.

## Configure project checks

Cipher reads manifests in the selected workspace to find Python, JavaScript, TypeScript, Go and Rust packages. Use `/feedback` to inspect discovery before approving a command. If the project already has a test command, put its executable and arguments in `.cipher/feedback.toml`. This example uses Python's built-in test runner.

```toml
[feedback]
discovery = "auto"
max_repair_attempts = 3

[tests]
command = ["python", "-m", "unittest", "discover", "-s", "tests"]

[lint]
automatic = true

[build]
trigger = "structural_changes"
```

Each configured command runs in the matching package directory and still needs approval. In a MicroVM it runs in the guest. Use `discovery = "manual"` to select only explicitly configured automatic checks. You can set `enabled = false` in `[lsp]`, `[lint]`, `[tests]` or `[build]` to disable one.

Omit `tests.command` to let Cipher choose tests. The default `strategy = "targeted"` looks for tests related to changed files. Use `"integration"` or `"full"` for a different scope. The default `full_suite = "when_required"` allows a broader run if the mapping is unclear.

Before the first relevant edit, Cipher tries to establish a baseline. A later edit can make a result stale. Denied or unavailable checks and test runs that execute zero tests cannot establish a pass. One correction and its recheck count as one repair attempt. Set the limit from zero to three.

Use **Approve once** for commands that load changing dependencies. Cipher checks direct script and configuration inputs, but cannot predict every file that a command will import or generate.

## Read the context meter

The meter compares input tokens with the usable input budget after reserving reply space. For example, `~7,200 / 12,000 · 60%` means Cipher estimates that you have used 60% of the input budget. At 60% Cipher trims older tool results. At 80% it summarizes the conversation.

If the limit is unknown, Cipher shows the token count without a percentage. You can still use both manual compaction commands. If the provider rejects an oversized request, Cipher tries to shorten the input and retry once.

## Review memory changes

Direct corrections guide the current session. Lasting preferences and recurring verified fixes may produce suggestions. Temporary requests stay in this session, and raw tool output is excluded from memory extraction.

When queued work finishes, Cipher tells you how many suggestions are waiting. Press **Tab** to focus a review, **PgUp/PgDn** to read the preview, **←/→** to choose and **Enter** to confirm. **Esc** cancels a focused memory review and keeps undecided suggestions pending.

**Save locally** writes the reviewed change under `.cipher/memory/` in the chosen project. In MicroVM mode, your code changes stay in the sandbox until you use `/apply`. To edit or remove saved entries, open `.cipher/memory/MEMORY.md` and its linked Markdown files.

If `/clear` cannot extract new suggestions, retry, skip extraction or cancel. Skipping still lets you review earlier suggestions. If a save fails, retry with a fresh preview, discard that suggestion or cancel to keep the conversation. Earlier successful saves remain in place.

**Ctrl+C** copies selected text. With no selection, it exits immediately if no suggestions are pending. Otherwise choose **Review memories**, **Discard and exit** or **Cancel**. A forced shutdown can lose pending suggestions.

## Browser checks

Run `uv sync --locked --extra browser` and `uv run --locked --extra browser playwright install --no-shell chromium` in the harness checkout. Start the terminal with `CIPHER_BROWSER=1 ./start.sh` to keep the browser dependency enabled for local checks. Run `uv run --locked --extra browser python -m coding_agent.feedback.providers.browser_probe` to check a local installation. For the sandbox, test the built image with `sandbox/check-browser.sh cipher-web`.

Ask Cipher to inspect an approved URL. The preview lists the URL, extra origins, viewport and actions. Browser output includes visible text, accessibility information, console errors and network failures. A reference screenshot digest checks for exact changes at the chosen viewport. Capture a new reference when an intentional change affects the image.

To allow a model with image input to receive screenshots, set `CIPHER_MODEL_VISION=1` in the shell that launches Cipher. Sharing also requires approval for the specific browser action. The next model request can include the PNG. Recordings keep the text result only.
