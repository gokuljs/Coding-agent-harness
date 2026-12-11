# cipher

cipher is a terminal coding agent.

## Run cipher

Install Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), Bash, and ripgrep. Cipher uses [Bun 1.3.14 or newer](https://opentui.com/docs/getting-started/runtime-support/). If Bun is missing or older, the launcher can use npm to install the required version for this checkout.

```sh
./start.sh --workspace /path/to/project
```

The launcher installs the locked dependencies, creates a local `.env` from `.env.example` if needed, and opens Cipher. Cipher starts the Python worker. The launcher uses the Bun on your path or the executable specified by `CIPHER_BUN`.

For a live model, fill in `OPENAI_API_KEY` in `.env` and set `CODING_AGENT_MODEL` to a model your project can use. The example selects OpenAI and `gpt-5-mini`. Exported shell variables take precedence over the file.

Omit `--workspace` to use the current directory. To use another provider, set `CODING_AGENT_PROVIDER` to `anthropic`, `openrouter`, or `self-hosted` and enter its model ID in `CODING_AGENT_MODEL`. OpenRouter uses an ID in `provider/model` form. Self-hosted servers need an OpenAI-compatible `CODING_AGENT_BASE_URL` that supports tool calls. Set the matching key shown in `.env.example` if required.

Cipher runs tools locally by default. Set `CIPHER_EXECUTION` in `.env` or in your shell, or pass `--execution local|microvm` at launch to override it. To use MicroVM mode, build the runner and configure the deployed image as described in the [sandbox setup guide](infra/microvm/README.md). Type `/apply` in Cipher to review the whole sandbox patch and explicitly apply it locally.

## Use the terminal

- **Enter** sends a message. Messages sent during a run wait in order until it ends. **Shift+Enter** inserts a newline.
- **`/steer <message>`** changes direction within the active run. It waits for the current model call or running tool and skips tool calls that are still pending from that response. The transcript shows when steering is queued and applied.
- **Tab** moves between the composer, approval review when present, and transcript. In review, **←/→** selects **Deny** or **Approve once**, and **Enter** confirms. **Esc** returns to the composer. The review stays visible while you type a steering message. The first action for the pending proposal takes effect.
- The transcript shows a live timer for the active stage and the duration of each completed stage. Tool results feed the model as it works toward the final answer.
- **PgUp/PgDn** scrolls the transcript or the focused approval preview. **Ctrl+C** copies a selection or exits.

`read`, `grep`, and `glob` run inside the workspace automatically. `write` and `edit` show the proposed diff for approval. Each `bash` invocation shows its command and working directory. In Local mode, approved commands run with your host account’s permissions. In MicroVM mode, they run as the guest workspace user.

## Follow backend logs

On macOS, `./start.sh --dev` opens a second Terminal window with diagnostics from the same Python worker. Add `--demo` to try it with the demo model. If Cipher can't open that window, it shows the log path so you can follow the file with `tail -f`.

## Inspect a session

Cipher records Local sessions in AgentTape. MicroVM sessions keep the activity timeline in memory until the terminal closes. On normal exit, find the private cassette in `${XDG_STATE_HOME:-$HOME/.local/state}/cipher/recordings` or set `CIPHER_RECORDINGS_DIR` to choose a directory. An interrupted recording has a `.partial` suffix. Keep recordings private because they contain session inputs and outputs.

Set `LOGFIRE_TOKEN` to a [project write token](https://pydantic.dev/docs/logfire/manage/create-write-tokens/) in the checkout's `.env` and start Cipher normally. In the Logfire project, find the session by the `cipher.run_id` attribute, which matches the cassette filename without its extension.

In **Agents**, open **Cipher**, select **Runs**, and open a prompt. Turns from the same terminal share a conversation. **Messages** shows the prompt, reply, and tool responses. **Tools** shows model-requested calls with their arguments and any available results. **Trace** shows approval decisions, tool executions, and payload parts with the full masked model inputs. The run duration starts when Cipher begins processing the prompt.

Expand a model or tool step in **Trace** to see its payload spans. Within a payload, sort by `cipher.payload.part` and read the `cipher.payload.text` fields in order. Cipher masks detected secrets before sending text to Logfire. The local cassette retains the original content for replay.

## Replay a session offline

After the project dependencies are installed, run:

```sh
uv run --offline --no-sync coding-agent-replay /path/to/session.json
```

Cipher feeds saved prompts, steering, and approval decisions through the current Python agent. Model and tool responses come from the tape. Replay leaves the workspace untouched and reports the first divergent step with a nonzero exit status.

## Run fresh evals

Use the same model settings as a live Cipher session. Each case starts in a temporary workspace and makes fresh model calls.

```sh
uv run --locked coding-agent-eval
uv run --locked coding-agent-eval --case "Respect a denied edit"
uv run --locked coding-agent-eval --case "Follow a long prompt"
```

The report lists each named check. Any failed check or case error makes the command exit nonzero.

With `LOGFIRE_TOKEN` configured, each invocation publishes a distinct experiment under the **Cipher behavior** dataset. Open a case's trace to find its `invoke_agent Cipher` span and follow the model calls, approval decisions, and tool runs. Run the suite twice, open that dataset in Logfire, and choose **Compare runs** on the candidate experiment. Select the other run as the baseline and use the **Cases** tab to inspect named checks across both runs.

For a run with several tool calls, confirm the result in **Messages** or **Trace**. In testing, Logfire's **Tools** tab sometimes showed another call's result even though the trace had the correct call IDs.

## Check the two flows

The demo uses a fake model and needs no API key. Start it with a temporary workspace:

```sh
demo_workspace="$(mktemp -d)"
printf '%s\n' Original > "$demo_workspace/note.txt"
./start.sh --demo --workspace "$demo_workspace"
```

Send `wait` and then another message to see it queue. Send `edit note.txt Original => Replacement` to review the proposed change. You can approve, deny, or type `/steer Explain the change` while the approval is visible.

After setting the OpenAI key, relaunch without `--demo` in the same temporary workspace. Ask the model to use the `read` tool on `note.txt` and check that the transcript shows the tool result followed by the model's answer.

Run the automated tests from the checkout root:

```sh
uv run --locked python -m unittest discover -s backend/tests
(cd tui && bun run typecheck && bun test)
```
