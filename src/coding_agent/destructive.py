"""Ask before recognizable destructive Git operations. Isolation still applies to scripts."""

import shlex
from pathlib import PurePath

_GLOBAL_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"}
_SEPARATORS = ";&|()\n\r"


def _git(args):
    while args and args[0].startswith("-"):
        args = args[2 if args[0] in _GLOBAL_VALUES else 1:]
    if not args:
        return False
    command, *options = args
    force = any(arg in {"-f", "--force", "--discard-changes"} for arg in options)
    if command in {"clean", "reset", "restore", "rm", "rebase", "filter-branch", "prune", "update-ref"}:
        return True
    if command == "checkout":
        return force or "-b" not in options
    if command == "switch":
        return force or "-C" in options or "--force-create" in options
    if command in {"branch", "tag"}:
        return force or any(arg in {"-d", "-D", "--delete"} for arg in options)
    if command == "push":
        return force or any(arg.startswith(("--force", "+", ":")) or arg in {"-d", "--delete", "--mirror"}
                            for arg in options)
    if command == "stash":
        return not options or options[0] not in {"list", "show"}
    if command in {"merge", "cherry-pick"}:
        return "--abort" in options
    return command == "commit" and "--amend" in options


def _argv(words, depth=0):
    for index, word in enumerate(words):
        executable = PurePath(word).name
        if executable == "git" and _git(words[index + 1:]):
            return True
        if executable in {"sh", "bash", "zsh", "dash"} and depth < 4:
            for option, value in zip(words[index + 1:], words[index + 2:]):
                if option.startswith("-") and "c" in option and _shell(value, depth + 1):
                    return True
    return False


def _shell(text, depth=0):
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    words = []
    try:
        for word in lexer:
            if word and word[0] in _SEPARATORS:
                if _argv(words, depth):
                    return True
                words = []
            else:
                words.append(word)
    except ValueError:
        # A partial terminal line may contain an unmatched quote.
        pass
    return _argv(words, depth)


def destructive_git(name: str, arguments: dict) -> bool:
    if name == "bash":
        return _shell(arguments.get("command", ""))
    if name in {"service", "terminal", "verification"}:
        return _argv(arguments.get("argv", [])) or _shell(arguments.get("keys", ""))
    return False
