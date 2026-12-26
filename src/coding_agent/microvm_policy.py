"""Checks shared by both ends of the authenticated MicroVM connection."""

from urllib.parse import urlsplit

from .destructive import destructive_git
from .feedback.providers.http import LOOPBACK

PROCESS_TOOLS = {"bash", "grep", "glob", "terminal", "service", "browser", "verify_http"}
READ_TOOLS = {"read", "grep", "glob", "command_output"}
ISOLATION_REQUIRED = (
    "MicroVM command isolation is unavailable. Rebuild the runner with enable_runner_namespaces "
    "and verify that the guest supports Linux namespaces and Landlock ABI 2 or newer."
)


def loopback(arguments):
    urls = [arguments["url"], *arguments.get("extra_origins", [])]
    return all(urlsplit(url).hostname in LOOPBACK for url in urls)


def routine(name, arguments):
    if name == "verify_http":
        return loopback(arguments) and arguments.get("method", "GET") in {"GET", "HEAD"}
    if name == "browser":
        return not arguments.get("share_screenshot") and loopback(arguments)
    return name in {"edit", "write", "bash", "terminal", "service"} and not destructive_git(name, arguments)
