import asyncio
import unittest
from collections import Counter

from coding_agent.roles import BUILTINS, Role
from coding_agent.scheduler import Assignment, Scheduler, TaskResult, TransientError


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.roles = {role.name: role for role in BUILTINS}

    async def test_validates_the_whole_batch_before_starting(self):
        ran = []

        async def run(task, prerequisites):
            ran.append(task.id)
            return TaskResult()

        scheduler = Scheduler(self.roles, run)
        a = Assignment("a", "explorer", "inspect")
        for items in (
            [], [a, a], [a, Assignment("b", "unknown", "inspect")],
            [a, Assignment("b", "integration-agent", "force merge")],
            [a, Assignment("b", "explorer", "inspect", ("missing",))],
            [Assignment("a", "explorer", "inspect", ("b",)), Assignment("b", "explorer", "inspect", ("a",))],
            [a, Assignment("bad id", "planner", "inspect")],
            [a, Assignment("b", "planner", "inspect", depends_on="a")],
            [a, Assignment("b", "planner", "inspect", findings="note")],
            [a, Assignment("b", "planner", "inspect", depends_on=None)],
        ):
            with self.subTest(items=items), self.assertRaises(ValueError):
                await scheduler.batch(items)
        self.assertEqual(ran, [])
        await scheduler.batch([Assignment("merge", "integration-agent", "Resolve conflict")], conflict=True)
        self.assertEqual(ran, ["merge"])

    async def test_dependencies_get_the_opaque_results_and_the_parent_waits(self):
        patch = object()
        slow = asyncio.Event()
        dependent_started = asyncio.Event()
        ran = []

        async def run(task, prerequisites):
            ran.append(task.id)
            if task.id == "slow":
                await slow.wait()
            if task.id == "write":
                return TaskResult(summary="Edited", patch=patch, revision="17")
            if task.id == "read":
                dependent_started.set()
                self.assertEqual(len(prerequisites), 1)
                self.assertIs(prerequisites[0].patch, patch)
                self.assertEqual(prerequisites[0].revision, "17")
            if task.id == "fail":
                raise ValueError("private details")
            return TaskResult()

        scheduler = Scheduler(self.roles, run, self.events.append)
        async with asyncio.timeout(2):
            batch = asyncio.create_task(scheduler.batch([
                Assignment("read", "reviewer", "review", ("write",)),
                Assignment("slow", "planner", "plan"),
                Assignment("write", "implementer", "edit"),
                Assignment("fail", "researcher", "investigate"),
                Assignment("blocked", "planner", "plan", ("fail",)),
                Assignment("indirect", "reviewer", "review", ("blocked",)),
            ]))
            await dependent_started.wait()
            self.assertFalse(batch.done())
            slow.set()
            results = await batch
        self.assertEqual([r.id for r in results], ["read", "slow", "write", "fail", "blocked", "indirect"])
        self.assertEqual([r.status for r in results],
                         ["completed", "completed", "completed", "failed", "blocked", "blocked"])
        self.assertIn("fail", results[4].summary)
        self.assertCountEqual(ran, ["read", "slow", "write", "fail"])
        self.assertNotIn("private details", str(self.events))
        self.assertNotIn("patch", self.events[-1])

    async def test_full_tree_yields_slots_and_runs_oldest_ready_first(self):
        filled = asyncio.Event()
        order = []
        active = set()
        peak = 0

        def emit(event):
            nonlocal peak
            if event["status"] == "running":
                active.add(event["id"])
                order.append(event["id"])
            else:
                active.discard(event["id"])
            peak = max(peak, len(active))

        async def run(task, prerequisites):
            if task.role == "implementer":
                if len(active) == 8:
                    filled.set()
                await filled.wait()
                child = Assignment("d" + task.id, "debugger", "reproduce")
            elif task.role == "debugger":
                child = Assignment("e" + task.id, "explorer", "inspect")
            else:
                return TaskResult(summary=str(task.depth))
            result, = await scheduler.batch([child], parent_id=task.id)
            return TaskResult(result.status, result.summary)

        scheduler = Scheduler(self.roles, run, emit)
        roots = [Assignment(str(i), "implementer", "fix") for i in range(8)]
        async with asyncio.timeout(3):
            results = await scheduler.batch([*roots, Assignment("ninth", "explorer", "inspect")])
        self.assertEqual(peak, 8)
        self.assertEqual(active, set())
        self.assertEqual(order[:9], [*(str(i) for i in range(8)), "ninth"])
        self.assertEqual([r.summary for r in results], ["3"] * 8 + ["1"])

    async def test_role_edges_and_depth_are_independent_limits(self):
        self.roles["recursive"] = Role("recursive", "test", frozenset({"delegate"}), frozenset({"recursive"}))
        observed = []

        async def run(task, prerequisites):
            observed.append((task.role, task.depth))
            with self.assertRaises(ValueError):
                await scheduler.batch([Assignment("forbidden", "implementer", "edit")], parent_id=task.id)
            child = Assignment(str(task.depth + 1), "recursive", "descend")
            if task.depth == 3:
                with self.assertRaisesRegex(ValueError, "depth"):
                    await scheduler.batch([child], parent_id=task.id)
                return TaskResult()
            result, = await scheduler.batch([child], parent_id=task.id)
            return result

        scheduler = Scheduler(self.roles, run, max_active=1)
        async with asyncio.timeout(2):
            result, = await scheduler.batch([Assignment("1", "recursive", "descend")])
        self.assertEqual(result.status, "completed")
        self.assertEqual(observed, [("recursive", 1), ("recursive", 2), ("recursive", 3)])

    async def test_only_explicitly_safe_retries_rejoin_the_ready_queue(self):
        attempts = Counter()
        order = []

        async def run(task, prerequisites):
            attempts[task.id] += 1
            order.append(task.id)
            if task.id == "deny":
                raise PermissionError()
            if task.id == "unknown":
                raise TimeoutError()
            if task.id == "recover" and attempts[task.id] == 3:
                return TaskResult()
            raise TransientError()

        scheduler = Scheduler(self.roles, run, self.events.append, max_active=1)
        results = await scheduler.batch([Assignment(name, "researcher", "investigate")
                                         for name in ("recover", "deny", "unknown", "temporary")])
        self.assertEqual(order[:4], ["recover", "deny", "unknown", "temporary"])
        self.assertEqual(attempts, {"recover": 3, "deny": 1, "unknown": 1, "temporary": 3})
        self.assertEqual([r.status for r in results], ["completed", "denied", "failed", "failed"])
        self.assertEqual(max(e["retries"] for e in self.events), 2)
        self.assertEqual(Counter(e["reason"] for e in self.events if e["reason"]),
                         {"retry": 4, "slots": 4, "denied": 1})

    async def test_slot_reuse_cannot_inflate_visible_active_count(self):
        async def run(task, prerequisites):
            await asyncio.sleep(0)
            return TaskResult()

        scheduler = Scheduler(self.roles, run, self.events.append, max_active=1)
        await scheduler.batch([Assignment(f"read{i}", "explorer", "inspect") for i in range(3)])
        running = set()
        for event in self.events:
            if event["status"] == "running":
                running.add(event["id"])
            else:
                running.discard(event["id"])
            self.assertLessEqual(len(running), 1)

    async def test_cancellation_discards_earlier_patches_and_ignores_late_success(self):
        ready = asyncio.Event()

        def emit(event):
            if event["id"] == "early" and event["status"] == "completed":
                ready.set()

        async def run(task, prerequisites):
            if task.id == "slow":
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    pass
            return TaskResult(patch="should not escape")

        scheduler = Scheduler(self.roles, run, emit)
        async with asyncio.timeout(2):
            work = asyncio.create_task(scheduler.batch([Assignment(key, "implementer", "fix")
                                                        for key in ("early", "slow")]))
            await ready.wait()
            await scheduler.cancel()
            results = await work
        self.assertTrue(all(result.patch is None for result in results))

    async def test_steering_restarts_only_affected_work_and_ignores_stale_results(self):
        independent = asyncio.Event()
        started = asyncio.Event()
        attempts = Counter()

        async def run(task, prerequisites):
            attempts[task.id] += 1
            if task.id == "other":
                await independent.wait()
            elif task.id == "source":
                return TaskResult(summary=task.assignment, patch=str(attempts[task.id]))
            elif attempts["dependent"] == 1:
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    return TaskResult(patch="late")
            else:
                independent.set()
                return TaskResult(patch=prerequisites[0].patch)
            return TaskResult()

        scheduler = Scheduler(self.roles, run, self.events.append)
        async with asyncio.timeout(2):
            work = asyncio.create_task(scheduler.batch([
                Assignment("source", "implementer", "first"),
                Assignment("dependent", "test-engineer", "test", ("source",)),
                Assignment("other", "explorer", "inspect"),
            ]))
            await started.wait()
            self.assertTrue(scheduler.steer("source", "second"))
            results = await work
        self.assertIn("second", results[0].summary)
        self.assertEqual(results[1].patch, "2")
        self.assertEqual(attempts, {"source": 2, "dependent": 2, "other": 1})
        self.assertFalse(scheduler.steer("source", "too late"))

    async def test_steering_parent_stops_descendants_before_reusing_ids(self):
        started = asyncio.Event()
        stopped = asyncio.Event()
        calls = Counter()

        async def run(task, prerequisites):
            calls[task.id] += 1
            if task.id == "root":
                child = Assignment("helper", "explorer", task.assignment)
                result, = await scheduler.batch([child], parent_id=task.id)
                return result
            if calls[task.id] == 1:
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()
            return TaskResult(summary=task.assignment if stopped.is_set() else "premature")

        scheduler = Scheduler(self.roles, run, max_active=1)
        async with asyncio.timeout(2):
            work = asyncio.create_task(scheduler.batch([Assignment("root", "planner", "old")]))
            await started.wait()
            self.assertTrue(scheduler.steer("root", "corrected"))
            result, = await work
        self.assertIn("corrected", result.summary)
        self.assertEqual(calls, {"helper": 2, "root": 2})

    async def test_cancel_covers_waiting_active_and_queued_descendants(self):
        started = asyncio.Event()
        stopped = asyncio.Event()
        ran = []

        async def run(task, prerequisites):
            ran.append(task.id)
            if task.id == "root":
                await scheduler.batch([Assignment("active", "explorer", "inspect"),
                                       Assignment("queued", "explorer", "inspect")], parent_id=task.id)
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        scheduler = Scheduler(self.roles, run, self.events.append, max_active=1)
        async with asyncio.timeout(2):
            work = asyncio.create_task(scheduler.batch([Assignment("root", "planner", "plan")]))
            await started.wait()
            await scheduler.cancel()
            result, = await work
        self.assertTrue(stopped.is_set())
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(ran, ["root", "active"])
        self.assertCountEqual([e["id"] for e in self.events if e["status"] == "cancelled"],
                              ["root", "queued", "active"])
