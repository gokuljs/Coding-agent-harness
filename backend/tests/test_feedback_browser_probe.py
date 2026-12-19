import os
import unittest
from unittest.mock import patch

from coding_agent.feedback.providers.browser_probe import probe


class BrowserProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_browser_is_not_a_success(self):
        # No invocation can launch a Chromium channel with this name.
        result = await probe(channel="cipher-no-such-browser")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("png_bytes", result)

    async def test_rejected_sandbox_reports_the_cause_without_browser_logs(self):
        failure = RuntimeError("Target page has been closed\n[err] No usable sandbox!\nprivate-log-canary")
        with patch("coding_agent.feedback.providers.browser_probe.chromium", side_effect=failure):
            result = await probe()
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("sandbox", result["reason"])
        self.assertNotIn("private-log-canary", str(result))

    @unittest.skipUnless(os.environ.get("CIPHER_BROWSER_SMOKE") == "1", "Run with CIPHER_BROWSER_SMOKE=1")
    async def test_headless_browser_interaction_and_capture(self):
        result = await probe()
        self.assertEqual(result["status"], "passed", result)
        self.assertGreater(result["png_bytes"], 50)
