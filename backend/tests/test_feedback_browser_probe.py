import os
import unittest

from coding_agent.feedback.providers.browser_probe import probe


class BrowserProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_browser_is_not_a_success(self):
        # No invocation can launch a Chromium channel with this name.
        result = await probe(channel="cipher-no-such-browser")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("png_bytes", result)

    @unittest.skipUnless(os.environ.get("CIPHER_BROWSER_SMOKE") == "1", "Run with CIPHER_BROWSER_SMOKE=1")
    async def test_headless_browser_interaction_and_capture(self):
        result = await probe()
        self.assertEqual(result["status"], "passed", result)
        self.assertGreater(result["png_bytes"], 50)
