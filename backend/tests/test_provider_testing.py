import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from coding_agent.feedback.providers import ProviderSet


class TestSelection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = self.root / ".cipher/feedback.toml"
        self.config.parent.mkdir()
        self.result = SimpleNamespace(exit_code=0, stdout="", stderr="", timed_out=False, truncated=False)
        self.commands = []
        self.providers = ProviderSet(self.root, SimpleNamespace(root=self.root), self.approve, self.execute)

    async def approve(self, argv, cwd, definitions):
        self.commands.append((argv, cwd))
        return True

    async def execute(self, argv, cwd):
        return self.result

    async def _run_tests(self, *files, event="edit_batch_completed"):
        selected = [c for c in self.providers.checks(event, frozenset(files)) if c.name.startswith("tests:")]
        self.assertEqual(len(selected), 1)
        return await self.providers.run(selected[0])

    async def test_targeted_selection_widens_when_any_mapping_is_unknown(self):
        (self.root / "pyproject.toml").touch()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_app.py").touch()
        await self._run_tests("app.py")
        self.assertIn("tests/test_app.py", self.commands[0][0])
        await self._run_tests("app.py", "auth.py")
        self.assertNotIn("tests/test_app.py", self.commands[1][0])

    async def test_integration_during_edits_and_full_suite_before_completion(self):
        (self.root / "pyproject.toml").touch()
        (self.root / "tests/integration").mkdir(parents=True)
        self.config.write_text('[tests]\nstrategy="integration"\nfull_suite="always"\n')
        await self._run_tests("app.py")
        await self._run_tests("app.py", event="completion_requested")
        self.assertIn("tests/integration", self.commands[0][0])
        self.assertNotIn("tests/integration", self.commands[1][0])

    async def test_custom_command_respects_nested_package_root_and_empty_output_is_not_success(self):
        (self.root / "package.json").write_text("{}")
        (self.root / "nested").mkdir()
        (self.root / "nested/package.json").write_text("{}")
        self.config.write_text('[tests]\ncommand=["bun", "run", "check"]')
        result = await self._run_tests("nested/app.js")
        self.assertEqual(self.commands, [(("bun", "run", "check"), self.root / "nested")])
        self.assertEqual(result.status, "unknown")

    async def test_pytest_counts_execution_and_names_failures(self):
        (self.root / "pyproject.toml").touch()
        self.result.stdout = "....s [100%]\n4 passed, 1 skipped in 0.08s\n"
        report = await self._run_tests("app.py")
        self.assertEqual(report.status, "passed")
        self.assertIn("4 passed", report.summary)
        self.assertIn("1 skipped", report.summary)
        self.result.stdout = "FAILED tests/test_app.py::test_login - assert 3 == 1\n1 failed, 1 passed in 1.2s\n"
        self.result.exit_code = 1
        report = await self._run_tests("app.py")
        self.assertEqual(report.status, "failed")
        self.assertEqual(report.findings[0].symbol, "test_login")
        self.assertEqual(report.findings[0].path, "tests/test_app.py")

    async def test_python_discovery_and_skipped_only_runs_never_pass(self):
        (self.root / "pyproject.toml").touch()
        for text, code, status in (("no tests ran in 0.01s", 5, "unknown"),
                                   ("1 skipped in 0.07s", 0, "unknown"),
                                   ("ERROR collecting tests/test_bad.py\n1 error in 1.0s", 2, "failed"),
                                   ("0 passed in 1.0s", 0, "unknown"),
                                   ("Ran 3 tests in 0.120s\n\nOK (skipped=1)", 0, "passed")):
            self.result.stdout, self.result.exit_code = text, code
            self.assertEqual((await self._run_tests("app.py")).status, status, text)

    async def test_web_test_summaries_need_real_passes(self):
        (self.root / "package.json").write_text('{"scripts":{"test":"vitest run"}}')
        for text, status in (("Tests: 1 skipped, 2 passed, 3 total", "passed"),
                             ("Tests  2 passed (2)", "passed"),
                             (" 0 pass\n 0 fail\nRan 0 tests across 0 files.", "unknown"),
                             ("# tests 2\n# pass 2\n# fail 0", "passed"),
                             ("No test files found", "unknown"),
                             ("Tests: 1 failed, 1 passed, 2 total", "failed")):
            self.result.stdout = text
            self.assertEqual((await self._run_tests("app.ts")).status, status, text)
        self.assertEqual(self.commands[0][0], ("npm", "run", "test"))

    async def test_bun_failure_retains_assertion_after_large_output(self):
        (self.root / "package.json").write_text("{}")
        (self.root / "bun.lock").touch()
        self.result.stderr = "x" * 40000 + "\nerror: expected 401, received 200\n(fail) login\n 1 pass\n 1 fail\n"
        self.result.exit_code = 1
        self.result.truncated = True
        result = await self._run_tests("app.ts")
        self.assertEqual(self.commands[0][0], ("bun", "test"))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.findings[0].symbol, "login")
        self.assertIn("expected 401", result.findings[0].message)

    async def test_go_tracks_subtests_and_the_package_that_failed(self):
        (self.root / "go.mod").write_text("module sample")
        self.result.stdout = (
            '{"Action":"pass","Package":"a","Test":"TestMap/one"}\n'
            '{"Action":"output","Package":"b","Test":"TestMap/one","Output":"map_test.go:2: got bad key"}\n'
            '{"Action":"fail","Package":"b","Test":"TestMap/one"}\n'
            '{"Action":"fail","Package":"b","Test":"TestMap"}\n'
            '{"Action":"fail","Package":"b"}\n'
        )
        self.result.exit_code = 1
        result = await self._run_tests("map.go")
        self.assertEqual(result.status, "failed")
        finding, = result.findings
        self.assertEqual(finding.symbol, "b.TestMap/one")
        self.assertIn("got bad key", finding.message)
        self.result.exit_code = 0
        self.result.stdout = '{"Action":"pass","Package":"a","Test":"TestMap/one"}\n'
        self.assertEqual((await self._run_tests("map.go")).status, "passed")
        self.result.stdout = '{"Action":"skip","Package":"a"}\n'
        self.assertEqual((await self._run_tests("map.go")).status, "unknown")

    async def test_rust_counts_multiple_binaries_and_retains_failed_startup(self):
        (self.root / "Cargo.toml").touch()
        self.result.stdout = "test result: ok. 0 passed; 0 failed; 2 ignored; 0 measured\n"
        self.assertEqual((await self._run_tests("lib.rs")).status, "unknown")
        self.result.stdout += "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured\n"
        report = await self._run_tests("lib.rs")
        self.assertEqual(report.status, "passed")
        self.assertIn("3 passed, 0 failed, 2 skipped", report.summary)
        self.result.stderr = "error: could not execute process"
        self.result.exit_code = 101
        result = await self._run_tests("lib.rs")
        self.assertEqual(result.status, "failed")
        self.assertIn("could not execute process", result.summary)
        self.result.stdout = "test math::sum ... FAILED\ntest result: FAILED. 1 passed; 1 failed; 0 ignored;"
        self.result.stderr = ""
        result = await self._run_tests("lib.rs")
        self.assertEqual(result.findings[0].symbol, "math::sum")

    async def test_same_revision_fail_then_pass_keeps_failure_and_warns_of_flakiness(self):
        from coding_agent.feedback.engine import FeedbackEngine

        (self.root / "pyproject.toml").touch()
        self.config.write_text("[lint]\nenabled=false\n[build]\nenabled=false")
        engine = FeedbackEngine(self.root, providers=[self.providers])
        self.addAsyncCleanup(engine.close)
        self.result.stdout = "FAILED test_a.py::test_flake - timed out\n1 failed in 0.1s"
        self.result.exit_code = 1
        check, = await engine.dispatch("edit_batch_completed", ["a.py"])
        # Force another run at the same revision, as in an explicit rerun.
        del engine.state.results[check]
        self.result.exit_code = 0
        self.result.stdout = "1 passed in 0.1s"
        await engine.dispatch("edit_batch_completed", ["a.py"])
        self.assertEqual([r.status for _, r in engine.state.history], ["failed", "passed"])
        self.assertIn("flaky", " ".join(engine.notices))
        engine.notices.clear()
        await engine.dispatch("file_changed", ["a.py"])
        self.result.exit_code = 1
        self.result.stdout = "1 failed in 0.1s"
        await engine.dispatch("edit_batch_completed", ["a.py"])
        self.assertFalse(engine.notices)

    async def test_bun_timings_do_not_change_failure_identity(self):
        (self.root / "package.json").write_text("{}")
        (self.root / "bun.lock").touch()
        self.result.exit_code = 1
        for elapsed in ("0.09ms", "1.17s"):
            self.result.stderr = f"(fail) login [admin] [{elapsed}]\n 0 pass\n 1 fail\n"
            result = await self._run_tests("app.ts")
            finding, = result.findings
            self.assertEqual(finding.symbol, "login [admin]")
            self.assertEqual(finding.message, "login [admin]")

    async def test_unittest_failure_has_a_stable_test_name_and_assertion(self):
        (self.root / "pyproject.toml").touch()
        self.config.write_text('[tests]\ncommand=["python", "-m", "unittest"]')
        self.result.exit_code = 1
        self.result.stderr = """F.s
======================================================================
FAIL: test_answer (test_app.Check.test_answer)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "test_app.py", line 5, in test_answer
AssertionError: 41 != 42

----------------------------------------------------------------------
Ran 3 tests in 0.005s

FAILED (failures=1, skipped=1)
"""
        report = await self._run_tests("app.py")
        self.assertEqual(report.summary, "1 passed, 1 failed, 1 skipped.")
        finding, = report.findings
        self.assertEqual(finding.symbol, "test_answer (test_app.Check.test_answer)")
        self.assertEqual(finding.message, "AssertionError: 41 != 42")
        self.result.exit_code = 0
        self.result.stderr = "Ran 1 test in 0.051s\n\nOK (expected failures=1)"
        self.assertEqual((await self._run_tests("app.py")).status, "unknown")
