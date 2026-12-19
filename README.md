# Cipher

Cipher is a terminal coding agent.

## Quick start

Install Python 3.12+, [uv](https://docs.astral.sh/uv/), Bash, and ripgrep. Use Bun 1.3.14+ or let the launcher install Bun through npm.

Create `.env` from [`.env.example`](.env.example) and set `OPENAI_API_KEY` for the default OpenAI model. The example also lists settings for other providers.

```sh
./start.sh --workspace /path/to/project
```

## Controls

- **Enter** sends a message. **Shift+Enter** adds a line.
- **Tab** moves focus. In an approval prompt, use **←/→** to choose and **Enter** to confirm.
- `/steer <message>` redirects the active run. **Ctrl+C** copies selected text or exits.

## Verification

Use `/feedback` to see which packages and checks Cipher found. After an edit, `/checks` shows what ran and `/diagnostics` lists the findings. Run `/verify` to check again. Press **Esc** to interrupt verification.

See [workspace settings](docs/commands.md#configure-project-checks) to select commands, [approval controls](docs/commands.md#approve-a-verification-command) to review trust, and [feedback evaluations](docs/feedback-evals.md) to reproduce the test scenarios.

## Context, memory and skills

See the [command guide](docs/commands.md) for workspace selection, context commands, review controls and recovery. Starting in a Git subfolder without `--workspace` lets you choose whether to open that folder or the whole checkout.

Use `/context` to inspect usage. Cipher uses the configured provider's model profile when available. For self-hosted models, set the actual loaded window in the shell or Cipher's `.env`. These settings leave 12,000 tokens for input.

```sh
CIPHER_CONTEXT_WINDOW=16000
CIPHER_REPLY_TOKENS=4000
CIPHER_INPUT_LIMIT=12000
```

The window overrides provider metadata. By default Cipher reserves a quarter of a known window, up to 4,096 tokens, and sends that reply limit to the provider. The optional input cap can reduce the remaining space. At 60% of available input Cipher trims old tool results. At 80% it requests a summary. The example above triggers those actions at 7,200 and 9,600 tokens.

Reported totals include cached input once. Category counts and new content are estimates based on UTF-8 size. Without a reliable input limit, Cipher shows counts, skips percentage triggers and can retry a rejected request once with shorter context. Use `/microcompact` or `/compact` manually. A failed summary leaves your conversation available.

### Project files

- Cipher reads `AGENTS.md` from the selected folder. Project instructions and skills remain subject to tool approvals and sandbox restrictions.
- `.cipher/memory/MEMORY.md` holds approved facts and links to longer topics. Startup stops at 1% of the window, 2,000 tokens, 200 lines or 25,000 bytes, whichever comes first. The model can request a full topic later.
- `/clear` asks the selected model to extract lasting facts. Manual and automatic full compaction also request a summary. These calls can incur provider costs. Suggestions stay in the session until you review them. Only approved changes are written. Check the diff for sensitive information before saving.
- Cipher discovers skills in `.agents/skills/`, then `~/.cipher/skills/`, then its bundle. The first matching name wins. The startup catalog uses up to 1% of the window and prioritizes names. With no known window, memory and skills each get an estimated 128 tokens.
- The four bundled skills are `systematic-debugging`, `verification-before-completion`, `writing-plans` and `code-review`. The model can activate relevant skills. Use `/skills NAME` or `$NAME` to select one explicitly. Install [GitHub's optional refactor skill](https://github.com/github/awesome-copilot/tree/main/skills/refactor) separately if needed.

The selected model receives the project context. Cipher omits project sections and memory review prompts from local recordings. It replaces private interaction content with placeholders before recording or tracing. Offline replay uses recorded conversation boundaries without regenerating summaries or writing files.

## Optional local search

Use the [SocratiCode setup guide](docs/socraticode.md) to connect an existing local snapshot. The integration is off by default. The built-in `read`, `grep` and `glob` tools work independently.

## MicroVM mode

Cipher runs locally by default. Follow the [MicroVM setup guide](infra/microvm/README.md) to run tools on AWS. Use `/apply` to review and approve sandbox changes before applying them locally.

## Tests

```sh
uv run --locked python -m unittest discover -s backend/tests
(cd tui && bun run typecheck && bun test)
```
