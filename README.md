# Cipher

Cipher is a terminal coding agent.

## Quick start

Install Python 3.12+, [uv](https://docs.astral.sh/uv/), Bash, and ripgrep. Use Bun 1.3.14+ or let the launcher install Bun through npm.

Try the demo without an API key.

```sh
./start.sh --demo --workspace /path/to/project
```

For a live session, set `OPENAI_API_KEY` in the `.env` created by the launcher and run `./start.sh --workspace /path/to/project`. See [`.env.example`](.env.example) for other provider settings.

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
