from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.context.project import ProjectContext
from coding_agent.replay import replay
from coding_agent.socraticode import configure
from coding_agent.tools import WorkspaceTools
from test_context_session import SessionCase, answer


class SearchSessionTests(SessionCase):
    async def test_replay_uses_private_placeholders_and_never_restarts_the_server(self):
        self.root = self.root.resolve()
        tools = configure(WorkspaceTools(self.root), {
            "CIPHER_SOCRATICODE_ROOT": str(self.root),
            "CIPHER_SOCRATICODE_NODE": "/installed/node",
            "CIPHER_SOCRATICODE_SERVER": "/installed/dist/index.js",
            "CIPHER_SOCRATICODE_MODEL": "local",
            "CIPHER_SOCRATICODE_DIMENSIONS": "768",
        })
        self.model.request.side_effect = [
            ModelResponse([ToolCallPart("codebase_status", {})]), answer("private index status")
        ]
        self.session = AgentSession(
            self.model, tools, self.events.append, project=ProjectContext(self.root, self.limits),
            limits=self.limits, observe=lambda kind, data: self.tape.append({"kind": kind, "data": data}),
        )
        with patch.object(tools, "_run", AsyncMock(return_value="private index status")) as run:
            await self.session.handle({"type": "prompt", "text": "check status"})
            await self.decision("codebase_status", approved=True)
            await self.session._task
            await self.session.close()
            self.assertNotIn("private index status", str(self.tape))
            self.assertNotIn("/installed", str(self.tape))
            self.assertIn("private index status", str(self.events))
            await replay(self.tape)
            run.assert_awaited_once()
