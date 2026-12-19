"""Run the browser in the application account, including inside a MicroVM."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from pydantic import Field

if __name__ == "__main__":
    # Isolated Python ignores the application's directory and PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coding_agent.feedback.providers.browser_probe import chromium
from coding_agent.feedback.providers.destinations import Destinations
from coding_agent.tools import _Arguments


class BrowserRequest(_Arguments):
    url: str = Field(min_length=1, max_length=4096)
    extra_origins: list[str] = Field(default_factory=list, max_length=12)


async def inspect_page(args, guest):
    policy = Destinations([args.url, *args.extra_origins], guest=guest)
    blocked = 0
    network = []
    console = []

    async def intercept(route):
        nonlocal blocked
        url = route.request.url
        try:
            policy.check(url)
            # Chromium otherwise follows redirects without a second route callback.
            response = await route.fetch(max_redirects=0, timeout=8000)
            if 300 <= response.status < 400 and "location" in response.headers:
                policy.check(urljoin(url, response.headers["location"]))
            await route.fulfill(response=response)
        except ValueError:
            blocked += 1
            await route.abort()
        except Exception:
            if len(network) < 16:
                network.append("Request unavailable")
            await route.abort()

    async def block_socket(route):
        nonlocal blocked
        blocked += 1
        await route.close()

    def log_response(response):
        if response.status >= 400 and len(network) < 16:
            network.append(f"{response.status} {urlsplit(response.url).path[:160]}")

    def log_error(text):
        if len(console) < 16:
            console.append(text[:256])

    async with chromium() as browser:
        context = await browser.new_context(service_workers="block")
        await context.route("**/*", intercept)
        await context.route_web_socket("**/*", block_socket)
        context.on("response", log_response)
        page = await context.new_page()
        page.on("console", lambda item: log_error(item.text) if item.type == "error" else None)
        page.on("pageerror", lambda error: log_error(str(error)))
        response = await page.goto(args.url, timeout=10000)
        root = page.locator("body")
        return {
            "status": "observed", "http_status": response.status if response else None,
            "text": (await root.inner_text(timeout=3000))[:4096],
            "accessibility": (await root.aria_snapshot(timeout=3000))[:4096],
            "console": console, "network": network, "blocked": blocked,
        }


async def _main():
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    payload = json.load(sys.stdin)
    try:
        async with asyncio.timeout(45):
            result = await inspect_page(BrowserRequest.model_validate(payload["args"]), payload["guest"])
    except Exception as exc:
        result = {"status": "unavailable", "reason": type(exc).__name__}
    print(json.dumps(result))


async def inspect(args, guest, processes, redact):
    # Do not launch Playwright in the privileged runner or expose its environment.
    key = "browser:" + uuid4().hex
    child = await processes.start(key, [sys.executable, "-I", str(Path(__file__).resolve())])
    try:
        payload = json.dumps(dict(args=args.model_dump(), guest=guest)).encode()
        async with asyncio.timeout(55):
            output, _ = await child.communicate(payload)
        result = json.loads(output)
        for field in ("text", "accessibility"):
            if field in result:
                result[field] = redact(result[field])
        for field in ("console", "network"):
            if field in result:
                result[field] = [redact(line) for line in result[field]]
        return result
    except (ValueError, TimeoutError):
        return {"status": "unavailable", "reason": "The browser did not return a result."}
    finally:
        if child.returncode is None:
            child.terminate()
            await asyncio.wait([asyncio.create_task(child.wait())], timeout=3)
        await processes.stop(key)


if __name__ == "__main__":
    asyncio.run(_main())
