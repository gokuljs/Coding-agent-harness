"""Cipher's command line entry point."""

import os
import sys
from collections.abc import Sequence

from .settings import CHECKOUT, load_settings


def main(argv: Sequence[str] | None = None) -> int:
    options = list(sys.argv[1:] if argv is None else argv)
    launcher = CHECKOUT / "start.sh"
    if not options and launcher.is_file():
        os.execv(launcher, [str(launcher)])

    import argparse

    parser = argparse.ArgumentParser(prog="cipher", description="Open Cipher in the current workspace.")
    parser.add_argument("-w", "--workspace")
    parser.add_argument("--resume", metavar="SESSION_ID", help="Open a saved session interactively.")
    parser.add_argument("--execution", choices=("local", "microvm"))
    parser.add_argument("--dev", action="store_true")
    commands = parser.add_subparsers(dest="command")
    reset = commands.add_parser("reset", help="Clear Cipher’s private local data across all projects.")
    reset.add_argument("--yes", action="store_true", help="Confirm removal, including unfinished work.")
    reset.add_argument("--legacy-only", action="store_true", help="Remove only old JSON chats.")
    models = commands.add_parser("models", help="List models from the configured provider.")
    models.add_argument("--resume", metavar="SESSION_ID", default=argparse.SUPPRESS,
                        help="List models from this session's provider.")
    models.add_argument("--provider", help="Override CODING_AGENT_PROVIDER for this lookup.")
    run = commands.add_parser("run", help="Run one coding task without interactive prompts.",
                              description="Run in an isolated workspace and apply safe, conflict-free edits. "
                              "If no check applies, even edits to existing files can succeed with a warning "
                              "and verification=unverified. Failed or unavailable required checks prevent "
                              "automatic writes. Use --output json to inspect applied_files and pending_changes.")
    run.add_argument("prompt")
    run.add_argument("--resume", metavar="SESSION_ID", default=argparse.SUPPRESS)
    run.add_argument("-w", "--workspace", default=argparse.SUPPRESS)
    run.add_argument("--execution", choices=("local", "microvm"), default=argparse.SUPPRESS)
    run.add_argument("--provider", help="Use this provider for the task.")
    run.add_argument("--model", help="Use this model ID on the selected provider.")
    run.add_argument("--output", choices=("text", "json", "stream-json"), default="text")
    args = parser.parse_args(options)
    if args.command is None:
        if not launcher.is_file():
            parser.error("Start the interactive terminal from a Cipher checkout.")
        if args.resume is not None and args.workspace is None:
            from .sessions import SessionError, read_snapshot

            try:
                options.extend(["--workspace", str(read_snapshot(args.resume).workspace)])
            except (OSError, SessionError) as error:
                parser.error(str(error))
        os.execv(launcher, [str(launcher), *options])

    if args.command == "reset":
        return _reset(args)

    if args.command == "run":
        from .run import run_task

        return run_task(args, load_settings)

    # Interactive launches replace this process before they need model discovery.
    import asyncio

    from .providers import ProviderConfigurationError, available_models
    from .sessions import SessionError, read_snapshot

    try:
        settings = load_settings()
        if args.provider is not None:
            settings["CODING_AGENT_PROVIDER"] = args.provider
        elif args.resume is not None:
            settings["CODING_AGENT_PROVIDER"] = read_snapshot(args.resume).provider
        for model in asyncio.run(available_models(settings)):
            print(model)
    except (ProviderConfigurationError, SessionError) as error:
        print(f"cipher: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        # Provider errors may include request bodies or credentials.
        print(f"cipher: Could not list models ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


def _reset(args):
    from pathlib import Path
    from .reset import clean_legacy, reset_all, reset_warning
    from .workspace_identity import SessionError

    workspace = Path(args.workspace or ".").resolve()
    try:
        print("Remove old JSON chats only." if args.legacy_only else reset_warning(workspace))
        if not args.yes:
            if not sys.stdin.isatty():
                print("Reset cancelled. Use --yes to confirm without a terminal.", file=sys.stderr)
                return 2
            if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Reset cancelled.")
                return 1
        if args.legacy_only:
            clean_legacy(workspace)
            print("Removed old JSON chats.")
        else:
            reset_all(workspace)
            print("Cleared local Cipher data. Run cipher to open setup.")
        return 0
    except SessionError as error:
        print(f"Reset stopped. {error}", file=sys.stderr)
    except (ValueError, OSError):
        print("Reset could not finish. Check your private data directories and retry.", file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("Reset interrupted.", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
