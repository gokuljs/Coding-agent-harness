from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from coding_agent.context.compaction import trim_results
from coding_agent.replay import replay
from test_context_session import SessionCase, answer


class TrimTests(SessionCase):
    async def test_manual_trim_preserves_pairs_errors_and_latest_results(self):
        self.start(answer("done"))
        self.session._history.append(ModelRequest.user_text_prompt("review"))
        for name, content, outcome in [
            ("bash", "x" * 5000, "success"), ("bash", "error" * 500, "failed"),
            ("read", "same" * 1000, "success"), ("read", "same" * 1000, "success"),
            ("grep", "latest" * 400, "success"),
        ]:
            call = ToolCallPart(name, {})
            self.session._history.extend([
                ModelResponse([call]), ModelRequest([ToolReturnPart(name, content, call.tool_call_id, outcome=outcome)])
            ])
        old = list(self.session._history)
        await self.send(type="command", name="microcompact")
        new = self.session._history
        self.assertLess(len(new[3].parts[0].content), 1500)
        self.assertIn("Identical", new[7].parts[0].content)
        self.assertIs(new[5], old[5])
        self.assertEqual(old[-4:], new[-4:])
        self.assertEqual(new, trim_results(new))
        for index in range(2, len(new), 2):
            self.assertEqual(new[index].parts[0].tool_call_id, new[index + 1].parts[0].tool_call_id)
        self.model.request.assert_not_awaited()
        self.assertEqual(self.project.memory.pending_count, 0)
        await self.send(type="prompt", text="continue")
        await self.session.close()
        await replay(self.tape)

    def test_thresholds_use_available_input_exactly(self):
        from coding_agent.context.compaction import threshold

        self.assertIsNone(threshold(7199, 12000))
        self.assertEqual(threshold(7200, 12000), "microcompact")
        self.assertEqual(threshold(9599, 12000), "microcompact")
        self.assertEqual(threshold(9600, 12000), "compact")
        self.assertIsNone(threshold(100000, None))

    async def test_trim_after_tools_without_an_extra_model_call(self):
        from pydantic_ai.usage import RequestUsage
        from coding_agent.context.limits import ModelLimits

        self.limits = ModelLimits("test", 16000, 4000)
        (self.root / "source").write_text("hello" * 300)
        self.start(ModelResponse(
            [ToolCallPart("read", {"path": "source"}) for _ in range(2)],
            usage=RequestUsage(input_tokens=6600, output_tokens=50),
        ), answer("done"))
        await self.send(type="prompt", text="Read twice")
        self.assertEqual(self.model.request.await_count, 2)
        pair = self.model.request.await_args.args[0][-1].parts
        self.assertIn("Identical", pair[0].content)
        self.assertIn("hello", pair[1].content)
        self.assertIn("Trimmed older tool output", str(self.events))
        await self.session.close()
        await replay(self.tape)


class SummaryTests(SessionCase):
    def test_invalid_or_incomplete_summary_is_rejected(self):
        from coding_agent.context.compaction import parse_summary

        for result in ("", "{}", "[]", '{"objective":"continue"}', SUMMARY.replace('"fix bug"', '""')):
            with self.assertRaises(ValueError):
                parse_summary(result)

    def test_large_result_is_shortened_without_losing_latest_user_or_call(self):
        from coding_agent.context.compaction import parse_summary, summary_candidates

        self.start()
        user = ModelRequest.user_text_prompt("Skip the deploy")
        call = ModelResponse([ToolCallPart("read", {}, "id")])
        result = ModelRequest([ToolReturnPart("read", "x" * 10000, "id")])
        history = [*self.session._history, user, call, result]
        candidate = list(summary_candidates(history, parse_summary(SUMMARY)))[-1]
        self.assertIs(candidate[-3], user)
        self.assertIs(candidate[-2], call)
        self.assertEqual(candidate[-1].parts[0].tool_call_id, "id")
        self.assertLess(len(candidate[-1].parts[0].content), 1100)
        self.assertEqual(len(result.parts[0].content), 10000)


SUMMARY = (
    '{"objective":"fix bug","user_corrections":[],"completed_work":["checked files"],'
    '"changed_files":[],"decisions":[],"open_tasks":["test"],"failures":[],'
    '"verification":["passed"],"next_steps":["finish"]}'
)


class ManualCompactionTests(SessionCase):
    async def test_memory_is_queued_before_summary_then_announced_when_idle(self):
        from test_context_session import MEMORIES

        self.start(answer("earlier " * 1000), answer(MEMORIES), answer(SUMMARY), answer("continued"))
        await self.send(type="prompt", text="fix bug")
        await self.send(type="command", name="compact")
        ordinary, extract, summary = self.model.request.await_args_list
        self.assertTrue(ordinary.args[1])
        self.assertIn("Extract lasting", str(extract.args[0]))
        self.assertIn("Summarize this", str(summary.args[0]))
        self.assertFalse(extract.args[1] or summary.args[1])
        self.assertEqual(self.project.memory.pending_count, 1)
        self.assertFalse((self.root / ".cipher").exists())
        self.assertEqual(self.events[-2]["phase"], "idle")
        self.assertIn("1 memory suggestion pending", self.events[-1]["text"])
        self.assertNotIn("approval_required", str(self.events))
        self.assertIn("Conversation summary", str(self.session._history))
        await self.send(type="prompt", text="continue")
        self.assertNotIn("checked files", str(self.tape))
        await self.session.close()
        await replay(self.tape)

    async def test_extraction_failure_is_independent_of_summary_success(self):
        self.start(answer("progress " * 1000), answer("bad"), answer(SUMMARY))
        await self.send(type="prompt", text="fix bug")
        await self.send(type="command", name="compact")
        self.assertIn("Conversation summary", str(self.session._history))
        self.assertIn("No new memories", str(self.events))
        self.assertNotIn("approval_required", str(self.events))

    async def test_malformed_or_oversized_summary_keeps_original(self):
        self.start(answer("done"), answer("[]"), answer("invalid"), answer("[]"),
                   answer(SUMMARY.replace("fix bug", "large" * 1000)))
        await self.send(type="prompt", text="fix bug")
        original = self.session._history.copy()
        for _ in range(2):
            await self.send(type="command", name="compact")
            self.assertEqual(original, self.session._history)
            self.assertIn("Kept the original", str(self.events))


class AutomaticCompactionTests(SessionCase):
    async def test_one_large_result_crosses_both_thresholds_and_queued_work_finishes_first(self):
        from pydantic_ai.usage import RequestUsage
        from coding_agent.context.limits import ModelLimits
        from test_context_session import MEMORIES

        self.limits = ModelLimits("test", 16000, 4000)
        (self.root / "source").write_text("hello" * 2100)
        self.start(ModelResponse(
            [ToolCallPart("read", {"path": "source"}, "only-read")],
            usage=RequestUsage(input_tokens=6500, output_tokens=50),
        ), answer(MEMORIES), answer(SUMMARY), answer("first"), answer("second"))
        await self.session.handle({"type": "prompt", "text": "read source"})
        await self.send(type="prompt", text="next")
        self.assertEqual(self.model.request.await_count, 5)
        self.assertNotIn("Trimmed older", str(self.events))
        self.assertIn("Conversation summarized", str(self.events))
        self.assertEqual(sum(e.get("phase") == "started" for e in self.events), 1)
        self.assertEqual(self.model.request.await_args_list[3].args[0][-1].parts[0].tool_call_id, "only-read")
        self.assertEqual(self.events[-3]["text"], "second")
        self.assertEqual(self.events[-2]["phase"], "idle")
        self.assertIn("1 memory suggestion pending", self.events[-1]["text"])
        await self.session.close()
        await replay(self.tape)

    async def test_budget_accepts_exact_fit_but_stops_oversized_input(self):
        from coding_agent.context.limits import ModelLimits

        self.start()
        self.session._history.append(ModelRequest.user_text_prompt("hello"))
        limit = self.session._meter.snapshot(self.session._prepare())["used"]
        self.limits = ModelLimits("test", input_cap=limit)
        self.start(answer("ok"))
        await self.send(type="prompt", text="hello")
        self.model.request.assert_awaited_once()
        self.model.reset_mock()
        self.start()
        await self.send(type="prompt", text="hello" * 20)
        self.model.request.assert_not_awaited()
        self.assertIn("Input exceeds", str(self.events))


class ConcurrentCompactionTests(SessionCase):
    async def test_manual_compaction_notifies_after_waiting_prompts(self):
        import asyncio
        from test_context_session import MEMORIES

        self.start(answer("first " * 1500))
        await self.send(type="prompt", text="initial")
        entered, release = asyncio.Event(), asyncio.Event()
        outputs = iter([MEMORIES, SUMMARY, "second", "third"])

        async def delayed(messages, tools):
            entered.set()
            await release.wait()
            return answer(next(outputs))

        self.model.request.side_effect = delayed
        await self.session.handle({"type": "command", "name": "compact"})
        await asyncio.wait_for(entered.wait(), 2)
        await self.session.handle({"type": "prompt", "text": "next"})
        await self.session.handle({"type": "prompt", "text": "also"})
        release.set()
        await asyncio.wait_for(self.session._task, 2)
        self.assertEqual(self.events[-3].get("text"), "third")
        self.assertIn("1 memory suggestion", self.events[-1]["text"])
        await self.session.close()
        await replay(self.tape)

    async def test_steering_during_automatic_compaction_replays_at_the_safe_point(self):
        import asyncio
        from pydantic_ai.usage import RequestUsage
        from coding_agent.context.limits import ModelLimits

        self.limits = ModelLimits("test", 16000, 4000)
        (self.root / "source").write_text("hello" * 2100)
        self.start()
        entered, release = asyncio.Event(), asyncio.Event()
        outputs = iter([ModelResponse(
            [ToolCallPart("read", {"path": "source"})],
            usage=RequestUsage(input_tokens=6500, output_tokens=50),
        ), answer("[]"), answer(SUMMARY), answer("done")])

        async def delayed(messages, tools):
            if not tools:
                entered.set()
                await release.wait()
            return next(outputs)

        self.model.request.side_effect = delayed
        await self.session.handle({"type": "prompt", "text": "initial"})
        await asyncio.wait_for(entered.wait(), 2)
        await self.session.handle({"type": "steer", "text": "Keep my edits"})
        release.set()
        await asyncio.wait_for(self.session._task, 2)
        self.assertEqual(self.model.request.await_args.args[0][-1].parts[0].content, "Keep my edits")
        await self.session.close()
        await replay(self.tape)
