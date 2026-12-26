"""Sandbox activity uses the same privacy rules as other local output."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from coding_agent import worker
from coding_agent.microvm import MicroVMTools


class WorkerActivity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.tools = MicroVMTools(root, "eu-west-1", "image", "version")
        self.addAsyncCleanup(self.tools.close)

    def test_activity_masks_credentials_before_display(self):
        session = worker.create_session(object(), self.tools, self.fail, activity=worker._sandbox_activity)
        self.addAsyncCleanup(session.close)
        with patch.object(worker, "_emit") as emit:
            self.tools.activity("Upload", "password=private")
        emit.assert_called_once_with({"type": "sandbox_activity", "label": "Upload", "text": "password=[redacted]"})

    async def test_guest_cleanup_still_runs_without_an_activity_callback(self):
        session = worker.create_session(object(), self.tools, self.fail)
        self.addAsyncCleanup(session.close)
        with patch.object(self.tools, "end_task", new_callable=AsyncMock) as finish:
            await session._end_task()
        finish.assert_awaited_once_with(set())
