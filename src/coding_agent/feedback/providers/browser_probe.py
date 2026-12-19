"""Test Chromium where it will actually run, with no external page or persisted image."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path


@asynccontextmanager
async def chromium(channel=None):
    from playwright.async_api import async_playwright

    if os.geteuid() == 0:
        raise PermissionError("Run Chromium as the unprivileged application user.")
    async with async_playwright() as driver:
        if channel is None:
            channel = "chromium"
            if sys.platform == "darwin" and not Path(driver.chromium.executable_path).is_file():
                channel = "chrome"
        browser = await driver.chromium.launch(
            channel=channel, headless=True, chromium_sandbox=True, timeout=15000,
        )
        try:
            yield browser
        finally:
            await browser.close()


async def probe(*, channel=None):
    try:
        async with asyncio.timeout(25), chromium(channel) as browser:
            page = await browser.new_page(viewport={"width": 320, "height": 200})
            await page.set_content("<button onclick=\"this.textContent='done'\">start</button>")
            await page.get_by_role("button", name="start").click(timeout=3000)
            await page.get_by_text("done").wait_for(timeout=3000)
            data = await page.screenshot()
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("Expected a PNG screenshot.")
            return {"status": "passed", "png_bytes": len(data), "version": browser.version}
    except Exception as error:
        if "No usable sandbox!" in str(error):
            return {"status": "unavailable", "reason": "Chromium requires a working browser sandbox."}
        return {"status": "unavailable", "reason": str(error).split("\n", 1)[0][:240] or type(error).__name__}


if __name__ == "__main__":
    result = asyncio.run(probe())
    print(json.dumps(result))
    raise SystemExit(0 if result["status"] == "passed" else 1)
