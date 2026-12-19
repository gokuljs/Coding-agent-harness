"""Run the browser in the application account, including inside a MicroVM."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import signal
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from pydantic import Field

if __name__ == "__main__":
    # Isolated Python ignores the application's directory and PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coding_agent.feedback.providers.browser_probe import chromium
from coding_agent.feedback.providers.destinations import Destinations
from coding_agent.tools import _Arguments


class BrowserResult(str):
    """Only the text view enters history serialization and offline replay."""

    def __new__(cls, text: str, png: bytes):
        if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) > 1024 * 1024:
            raise ValueError("Expected a PNG screenshot smaller than 1 MiB.")
        result = super().__new__(cls, text)
        result.png = png
        return result


class BrowserStep(_Arguments):
    action: Literal["click", "fill", "press", "visible"]
    selector: str = Field(min_length=1, max_length=512)
    value: str = Field(default="", max_length=2048)


class BrowserRequest(_Arguments):
    url: str = Field(min_length=1, max_length=4096)
    extra_origins: list[str] = Field(default_factory=list, max_length=12)
    width: int = Field(default=1280, ge=200, le=2560)
    height: int = Field(default=720, ge=160, le=1600)
    steps: list[BrowserStep] = Field(default_factory=list, max_length=12)
    expected_text: str = Field(default="", max_length=1024)
    screenshot: bool = False
    expected_screenshot: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    share_screenshot: bool = Field(default=False, description="Ask to share a PNG with the vision model.")


async def exercise(page, args):
    for index, step in enumerate(args.steps, 1):
        target = page.locator(step.selector)
        try:
            await target.wait_for(state="visible", timeout=3000)
            box = await target.bounding_box(timeout=2000)
            if not box or not (0 <= box["x"] < args.width and 0 <= box["y"] < args.height):
                return f"Step {index} is outside the viewport."
            if step.action == "fill":
                await target.fill(step.value, timeout=3000)
            elif step.action == "click":
                await target.click(timeout=3000)
            elif step.action == "press":
                await target.press(step.value, timeout=3000)
        except Exception:
            return f"Step {index} could not {step.action} the target."
    if args.expected_text:
        try:
            await page.get_by_text(args.expected_text).first.wait_for(state="visible", timeout=3000)
        except Exception:
            return "Expected text was not visible."
    return ""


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
        context = await browser.new_context(
            service_workers="block", viewport={"width": args.width, "height": args.height},
        )
        await context.route("**/*", intercept)
        await context.route_web_socket("**/*", block_socket)
        context.on("response", log_response)
        page = await context.new_page()
        page.on("console", lambda item: log_error(item.text) if item.type == "error" else None)
        page.on("pageerror", lambda error: log_error(str(error)))
        response = await page.goto(args.url, timeout=10000)
        reason = await exercise(page, args)
        status = "passed" if args.steps or args.expected_text else "observed"
        visual = {"unverified": "Text alone cannot verify colors, spacing or visual alignment."}
        if args.screenshot or args.expected_screenshot or args.share_screenshot:
            data = await page.screenshot(animations="disabled", caret="hide", timeout=5000)
            digest = hashlib.sha256(data).hexdigest()
            visual["screenshot_sha256"] = digest
            if args.expected_screenshot:
                status = "passed"
                if digest != args.expected_screenshot:
                    reason = reason or "The screenshot differs from the approved reference."
            if args.share_screenshot:
                if len(data) <= 1024 * 1024:
                    visual["png"] = base64.b64encode(data).decode()
                else:
                    visual["unverified"] += " Image exceeds the 1 MiB sharing limit."
        root = page.locator("body")
        return {
            **visual,
            "status": "failed" if reason else status, "reason": reason,
            "viewport": [args.width, args.height], "http_status": response.status if response else None,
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
