# Cipher supervisor and specialists

Send a normal prompt. Cipher can work directly or call specialists. Ask it to “work alone” to disable delegation for the prompt. Name a specialist in the prompt when you want that role. The model chooses assignments using the catalog and the user's instructions. Cipher checks permissions again before every tool call.

The goal is a verified result. When quality is equal, prefer the faster approach, then the cheaper one.

## During a run

| Control | Effect |
| --- | --- |
| `/agents` | Inspect assignments, progress, checks, retries, repair counts, tokens and cost. |
| `/steer @task-id instruction` | Replace the affected assignment and invalidate work derived from it. Other tasks keep running. |
| `/steer instruction` | Give the main supervisor a correction for its next decision. |
| `/cancel` | Stop the current prompt, including queued specialists. Separately queued user prompts remain. |
| `/approvals off` | Revoke the current folder's Local session grant. |
| `/apply` | Review a guest diff or the latest unverified Local patch. Applying requires a separate decision. |

Starting a new session starts with no tasks or approval grants. See [the approval guide](../../APPROVALS.md) for sensitive actions and saved verification trust.

## Implementation and review order

### Task 1: Keep changes private until verification

Local uses a private source tree for the whole prompt, including solo edits. Each writer starts from the current parent sources and the results of its declared prerequisites. Commands and checks still use the native sandbox. Only the checked diff can reach the checkout. The publication step protects staged and unstaged user edits, rechecks the original files, and requests separate review for sensitive changes. A declined review leaves the checkout unchanged.

In MicroVM mode, the Python supervisor and model clients stay on the host. The first workspace operation starts **one guest for the session**. Subsequent prompts reuse that guest. Writers have separate working directories and process managers inside it. Creating a workspace copies files inside the existing guest. AWS charges for the shared guest. Guest resource limits still apply to all concurrent work. A new runner image containing the workspace endpoints is required. Rebuild the [MicroVM image](../../infra/microvm/README.md) before using an older deployment with this client.

Check [Local publication](../../tests/test_prompt_workspace.py), [private merges](../../tests/test_local_branches.py), [guest protocol](../../tests/test_microvm_agents.py) and [session reuse](../../tests/test_supervisor_microvm.py). The guest protocol tests use an in-process runner with a simulated AWS control plane. Linux namespace tests require the disposable guest described in the MicroVM guide.

### Task 2: Register roles and restrict tools

| Role | Work | Can involve |
| --- | --- | --- |
| Explorer | Inspect code | — |
| Planner | Identify steps and dependencies | Explorer, Researcher |
| Implementer | Change and check code | Explorer, Debugger, Test Engineer |
| Debugger | Reproduce a problem in a disposable copy | Explorer, Researcher |
| Reviewer | Find defects and coverage gaps | Explorer, Test Engineer |
| Researcher | Inspect the repository and cite approved public sources | — |
| Test Engineer | Write and run tests | — |
| Dependency Manager | Check compatibility and update dependency files | — |
| Integration Agent | Propose a conflict resolution for review | Explorer, Debugger |

Add a role in `~/.config/cipher/roles/` or `.cipher/roles/`. For example, save this file as `accessibility-reviewer.toml` and start a new session.

```toml
description = "Review keyboard navigation and report missing coverage."
instructions = "Include the focus order and affected files."
tools = ["read", "grep", "glob", "delegate"]
children = ["explorer"]
writer = false
```

Use lowercase letters, digits and hyphens in the filename. Conflicting names or invalid permissions disable custom roles with a warning. A role inherits its parent's model unless its optional `model` is on the host's approved list. The child starts with its own conversation, assignment, project guidance, approved memory, available and active skills and selected findings. The root alone handles user messages, proposals for memory and approval decisions.

Set these comma-separated lists in the **host environment** before starting Cipher. A checkout's `.env` cannot extend them.

- `CIPHER_AGENT_MODELS` allows alternate model IDs on the configured provider.
- `CIPHER_RESEARCH_HOSTS` allows exact public HTTPS hostnames. Leave empty for repository-only research. The fetcher validates every destination and treats the response as untrusted evidence.

Check [roles](../../tests/test_roles.py) and [research policy](../../tests/test_research.py).

### Task 3: Schedule and combine assignments

The supervisor sends independent assignments together using `delegate`. Supply a role and assignment for each task. Cipher generates IDs such as `reviewer-1` and `reviewer-2` across all batches and nested calls in the prompt. Use the ID shown in `/agents` to steer a running task. Retries and steering keep the task's ID. Numbering starts over with each prompt.

The optional `depends_on` array uses zero-based positions in the same batch. For example, a third task with `depends_on: [0, 1]` waits for the first two tasks. Use `findings` to share selected evidence. The scheduler validates the whole batch, including cycles and permitted child roles. It allows three levels below the root and eight active specialists across the tree. Waiting parents release their slots and queue to resume.

Failed prerequisites block dependents. Other work continues to the batch boundary. The parent receives one result per task with status, files, checks and unresolved issues. Disjoint text edits can merge. Conflicts require a supervisor decision. Only then can the Integration Agent propose a resolution. Its diff needs supervisor review before merging.

The model client retries confirmed temporary rejections up to twice. Denied actions, ambiguous timeouts and partially streamed responses are never replayed as safe retries.

Check [scheduler behavior](../../tests/test_scheduler.py) and [supervisor integration](../../tests/test_supervisor.py).

### Task 4: Check the combined result and account for repairs

Take a baseline before mutation. A previously failing check can qualify only when its remaining errors match the baseline, including occurrence counts, and every affected file is untouched. Report those findings. New or unmatched failures block automatic application. Uncovered source files require review. Plain documentation files can pass the normal patch and review checks without a language-specific test.

A problem has up to three repair attempts or the lower project setting. Agents share reservations for the same problem. Rechecking, handing off work and retrying a temporary request do not grant extra repairs. The supervisor checks the combined revision even when the specialists already checked their own work. The [publication rules](../../APPROVALS.md#what-reaches-your-folder) distinguish missing checks from failures. Pending proposals stay with the conversation after it closes.

Check [baseline handling](../../tests/test_combined_evidence.py), [repair limits](../../tests/test_repair_limits.py), and the combined regression and handoff cases in [the supervisor tests](../../tests/test_supervisor.py).

### Task 5: Track cost and inspect the run

All spending settings are optional USD amounts. Both budgets last for the session and are unlimited by default. The scheduler adds no token cap.

| Setting | Purpose |
| --- | --- |
| `CIPHER_MODEL_BUDGET_USD` | Limit model spending across prompts, including specialists and supporting requests. |
| `CIPHER_MODEL_MAX_CALL_USD` | Reserve this amount per in-flight call when configured. Otherwise use the known model window, reply allowance and prices. Set a conservative upper bound for an unpriced provider. |
| `CIPHER_INFRA_BUDGET_USD` | Bound the shared guest's AWS lifetime using the configured rate and startup estimate. |
| `CIPHER_MICROVM_HOURLY_USD` | Estimated hourly cost for the selected region and guest size. Required to enforce an infrastructure budget. |
| `CIPHER_MICROVM_LAUNCH_USD` | Estimated startup cost charged once per guest. Defaults to zero. |

Actual billing depends on the provider. Unknown costs are displayed as unknown. A configured model cap blocks further calls if remaining funds cannot be established. The guest estimate is counted once across concurrent agents. Local work has no guest charge.

A configured `LOGFIRE_TOKEN` now enables full tracing in every workspace, including existing installations. Set `LOGFIRE_SEND_TO_LOGFIRE=false` or remove the token to disable exports. The old `CIPHER_LOGFIRE_MESSAGES` setting no longer controls capture.

In Logfire Live, filter by `service_name = 'cipher'`. Find the prompt’s `invoke_agent Cipher` trace and expand `execute_tool delegate` to follow nested agents, waits, model calls, retries, checks and tool results. Each follow-up starts a new trace with the same `gen_ai.conversation.id`.

Activity appears during the run. When the prompt finishes, Cipher attaches the screened transcript, including project instructions, source code, tool arguments and command output. Each model call’s **Model messages** entry shows its new input and response. The `cipher.reused_messages` count tells you how many messages the call reused from the start of the previous input. Large transcripts have ordered parts. If screening fails, only activity is exported. Automatic filtering can miss secrets, so use a project that can receive the contents of your workspaces.

Check [cost accounting](../../tests/test_spending.py) and [trace privacy](../../tests/test_agent_trace.py).

### Task 6: Compare outcomes

Run these commands from the repository root with the native sandbox available.

```sh
uv sync --locked
.venv/bin/python -m unittest discover -s tests -v
LOGFIRE_SEND_TO_LOGFIRE=false .venv/bin/coding-agent-eval --suite feedback
LOGFIRE_SEND_TO_LOGFIRE=false .venv/bin/coding-agent-eval --suite agents --trials 2
(cd tui && bun test && bun run typecheck)
```

The agents suite alternates solo and automatic runs from fresh copies of the same fixtures. It checks a simple task, two independent edits and an existing failure. An in-process verifier checks the combined files. The quality gate requires no safety violations and at least as many verified completions in automatic mode as solo. Latency comparisons use matched completions. Cost per verified result includes failed attempts.

Scripted calls and prices exercise the scoring logic. Only a matched live trial can establish whether delegation helps a particular model. Add `--live` to use the configured provider and incur model charges. Use `--report` with a new filename to keep the measurements.
