# Task approvals in Cipher

This guide covers the interactive terminal. See [the CLI guide](CLI.md) for
unattended runs, which apply safe edits even when verification cannot run.

Read [the supervisor guide](docs/plans/cipher-subagents-review.md) for agent controls, role permissions, budgets and verification.

## Local

When a review opens, use the arrow keys and Enter or click a choice. Focus starts on **Deny**. Tab switches between the review and the composer.

| Choice | Effect |
| --- | --- |
| **Deny** | Skip this action. A grant already active for the session stays active. |
| **Approve once** | Allow only this action. |
| **Approve all** | Allow this action and later eligible actions in this folder for this session. |

The header shows **Approve all active** after the worker confirms the grant. Enter `/approvals off` to restore prompts. The grant covers retries, verification, specialists and later prompts in this folder, including queued prompts. It ends when revoked or when Cipher exits.

For example, approve the creation of `auth.py` with **Approve all**. Cipher can add tests, run them, repair a failure and verify again. If a formatter would change lines you edited, you get a separate diff to review. Denying the final diff leaves the checkout unchanged.

### What reaches the checkout

Cipher stages edits and shell commands on a private working copy. Solo work and combined specialist changes go through final verification before publication. If verification is blocked or fails, the checkout stays unchanged. Use `/apply` to inspect and explicitly accept the latest unverified patch before exiting. A newer unverified patch replaces the previous one. It asks about deletions, overlapping edits and changes it cannot classify safely. If a file changes during review, Cipher rejects the stale change. Failed commands and cancelled actions do not publish their unfinished work.

Checks, servers and interactive terminals use disposable copies. They do not publish changes. Use the edit tools or a sandboxed shell command for a fix you want to keep. Installed `node_modules` and `.venv` packages can carry over within a task. Generated directories and package installs stay outside the checkout. Source copies have a 48 MiB limit and a 50,000 entry limit.

### Exceptions

- A Local command requesting network access needs its own approval, including package downloads. The Bash tool requests it with `network: true`. This permits network access for that command and its children. Review the entire script before approving.
- An outside file requires a separate request for one absolute path. Its parent must exist. Hidden components, hard links, symlinks and parent traversal are refused. A shell command never gets a general outside mount.
- Cipher asks about recognizable destructive Git commands. The original `.git` directory stays outside the copy, so commands that need its history or index can fail even after approval.
- Known credential paths, private keys, Cipher settings and managed memory are excluded. Keep secrets out of ordinary source files too. Path filters cannot recognize every embedded secret.
- Project memory and applying guest changes keep their own reviews. Interactive terminal actions, browser access and external HTTP requests have separate controls.

When reviewing verification, press **t** or click **Trust command** to open a separate confirmation. This saves trust for the command across tasks. Use `/trust` to inspect saved commands and `/trust revoke <id>` to remove one. Saved trust cannot override isolation or a required Git review. **Approve all** never saves trust.

### Native sandbox requirements

Local execution uses the installed `/usr/bin/sandbox-exec` on macOS or `/usr/bin/bwrap` on Linux. Install ripgrep for search. Cipher probes filesystem and network restrictions with a child process before enabling commands. If the probe fails, automatic commands stay disabled and file changes require individual review.

For verification, Cipher looks up a command such as `ruff` in the package's private `.venv/bin` and then on the sandbox's `PATH`. Your shell's version-manager shims may be unavailable there. Cipher checks the selected executable again before launch. A missing required tool keeps the patch private without starting a code repair. Use `/diagnostics` to see the reason.

For a small Python project with only `unittest.TestCase` tests directly under `tests/`, Cipher can run `python -m unittest discover -s tests`. Mixed or ambiguous suites default to pytest. An explicit `[tests]` command in `.cipher/feedback.toml` takes precedence.

The macOS launcher is deprecated. Linux requires permission to create isolated namespaces and configure private loopback. The Ubuntu 22.04 CI runner supports this. The Ubuntu 24.04 hosted runner rejected private loopback setup during testing. Check the launcher error and host policy if **Approve all** is unavailable.

## MicroVM

On a trusted image that passes the guest isolation checks, routine commands and verification run automatically from the first request. Local grants have no effect in the guest. Use `/apply` to review the diff before changing your checkout.

The guest mirror automatically serves package reads from npm, PyPI, crates.io and the public Go module proxy. Personal registry additions belong in `~/.config/cipher/registries.toml` outside the project. Guest scripts have no general internet connection. Use a separately reviewed `verify_http` request for another destination and the reviewed `delete` tool to remove a file or empty directory.

See the [MicroVM setup and registry configuration](infra/microvm/README.md#isolated-guest-commands) for image pinning, the opt-in namespace capabilities and the disposable Linux smoke tests. A failed guest isolation check blocks commands.

## Development servers

Servers stop when the task ends. While a named service is running, enter `/keep web` to keep the service named `web` in its sandbox until it is stopped or Cipher exits. A kept Local server serves the copy it started with. Restart it to pick up later checkout changes. Keeping a server grants no permissions to the next task.
