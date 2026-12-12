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

## MicroVM mode

Cipher runs locally by default. Follow the [MicroVM setup guide](infra/microvm/README.md) to run tools on AWS. Use `/apply` to review and approve sandbox changes before applying them locally.

## Tests

```sh
uv run --locked python -m unittest discover -s backend/tests
(cd tui && bun run typecheck && bun test)
```
