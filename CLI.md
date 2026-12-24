# Run Cipher from the command line

Use `cipher` for the interactive terminal or `cipher run` for one unattended task.
The unattended command runs with Python and needs no Bun installation.

**An unattended run can edit and delete files, run commands, install packages
and use the network without asking.** It applies conflict-free edits even if
verification fails or cannot run. Review the changes before committing them.
The host Git repository stays isolated. Cipher does not stage, commit or push.

## Set up a provider

From the Cipher checkout, use Python 3.12 or newer and uv.

```sh
uv sync --locked
source .venv/bin/activate
test -e .env || (umask 077 && cp .env.example .env)
```

Set the following entries in the checkout's ignored `.env` file. Fill in your own key.
Shell variables override this file. You can run Cipher from a different workspace.

```dotenv
CODING_AGENT_PROVIDER=openai
CODING_AGENT_MODEL=gpt-5-mini
OPENAI_API_KEY=
```

```sh
cipher models
cipher run "Find the cause of the failing tests" --workspace ./my-project --model gpt-5-mini
```

`cipher models` fetches the active provider's catalog on demand. For OpenAI
it prints every returned ID, one per line. Some IDs are for tasks such as
embeddings. Choose a model that supports tool calls for coding.

Automatic discovery currently supports OpenAI. For other providers, supply a
model ID directly. Cipher never substitutes another provider's list.

| Provider | Key in `.env` | Model selection |
| --- | --- | --- |
| `openai` | `OPENAI_API_KEY` | Choose an ID from `cipher models --provider openai` |
| `anthropic` | `ANTHROPIC_API_KEY` | Use an Anthropic model ID |
| `openrouter` | `OPENROUTER_API_KEY` | Use the upstream provider and model, such as `openai/gpt-5-mini` |
| `self-hosted` | `CODING_AGENT_API_KEY` if required | Set `CODING_AGENT_BASE_URL` and use the server's model ID |

## Choose a model and resume a session

Each new task starts a session with the configured defaults. Copy its session
ID from the final output. Replace `SESSION_ID` in these examples.

```sh
cipher run "Add tests for the login form" --output json
cipher models --resume SESSION_ID
cipher run --resume SESSION_ID "Cover expired tokens too" --model gpt-5-mini
cipher run --resume SESSION_ID "Run the tests again"
cipher --resume SESSION_ID
```

The session remembers its workspace, provider, model, execution backend,
conversation, tool results, verification history and spending. Explicit
overrides update only that session. To change providers, pass both
`--provider` and `--model`. The new provider receives the resumed conversation.
Listing models leaves the session unchanged.

The interactive terminal displays the session ID and uses its usual
[approval prompts](APPROVALS.md). Close it before continuing the same session
from the CLI. Only one process can use a session at a time.

Snapshots live under `$XDG_STATE_HOME/cipher/sessions`, which defaults to
`~/.local/state/cipher/sessions`. Keep this directory private and outside the
workspace. The history can contain source code, prompts and command output.
Treat it as sensitive even with credential masking.

## Execution and verification

Local execution is the default. Set `CIPHER_EXECUTION` or pass `--execution`
to choose a backend. The agent and its specialists work inside the selected
sandbox. Missing isolation, a changed workspace or unresolved conflicts can
block publication.

```sh
cipher run "Refactor the parser" --execution microvm
cipher run --resume SESSION_ID "Add a fixture" --execution local
```

For unattended MicroVM runs, export a trusted `CIPHER_MICROVM_IMAGE_ARN` and
numeric `CIPHER_MICROVM_IMAGE_VERSION` in the host shell, or configure approved
`CIPHER_MICROVM_PROFILES` there. Resuming starts a fresh guest. Cipher applies
the checked patch before shutdown.

Cipher runs the project's checks and attempts repairs. If checks still fail
or are unavailable, it applies safe changes and exits with code 3. Check
`files_modified` before retrying. An error can occur after files have changed.

## Use Cipher in scripts

```sh
cipher run "Review the parser" --output json
cipher run "Implement the parser" --output stream-json
```

The default is readable text. JSON mode writes one result to stdout. Stream
mode writes one JSON event per line, ending with `type` set to `completed` or
`failed`. Use `status` for the specific outcome. Warnings and argument parsing
errors go to stderr.

The result includes `session_id`, `session_saved`, a unique `run_id`, `provider`,
`model`, `execution`, `status`, `result`, `verification`, `files_modified`,
`tokens`, `cost_usd`, `infrastructure_cost_usd` and `duration_ms`. Costs can be
`null` when pricing is unknown. Usage covers this invocation. Budget limits
include prior runs in the session.

| Exit | Meaning |
| --- | --- |
| 0 | Completed |
| 1 | Execution, cleanup or saving failed |
| 2 | Invalid arguments, configuration or session |
| 3 | Verification failed or was unavailable |
| 4 | Budget or model call limit reached |
| 5 | Blocked task or unsafe patch |
| 130 | Interrupted |

With Logfire enabled, traces include `cipher.source`, `cipher.run_id`,
`cipher.execution`, `cipher.resumed` and the shared `gen_ai.conversation.id`.
See [the settings example](.env.example) for tracing and budget options.
