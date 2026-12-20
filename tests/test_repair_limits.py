from unittest import TestCase

from coding_agent.feedback.repairs import RepairLedger, RepairLimit
from coding_agent.feedback.state import Finding


class RepairTests(TestCase):
    def setUp(self):
        self.ledger = RepairLedger()
        self.first = Finding("auth.py", "expected 401", "assert", symbol="test_login")

    def test_a_handoff_is_free_and_a_new_failure_in_the_fix_keeps_the_count(self):
        login = self.ledger.scope()
        login.observe("tests", [self.first])
        self.assertEqual(login.attempts, 0)
        for expected in (1, 2):
            worker = login.child()
            self.assertEqual(worker.attempts, expected - 1)
            worker.reserve(3)
            worker.reserve(3)
            worker.observe("tests", [Finding("auth.py", "new message", "assert", symbol="test_login")])
            self.assertEqual(worker.attempts, expected)
        regression = Finding("session.py", "new problem", "type")
        worker.observe("lint", [regression])
        worker = self.ledger.scope()
        worker.observe("lint", [regression])
        self.assertEqual(worker.attempts, 2)
        worker.reserve(3)
        with self.assertRaises(RepairLimit):
            login.child().reserve(3)

    def test_independent_tests_in_a_package_and_cancelled_reservations(self):
        left, right = self.ledger.scope(), self.ledger.scope()
        left.observe("tests", [self.first])
        right.observe("tests", [Finding("auth.py", "bad logout", "assert", symbol="test_logout")])
        other = left.child()
        self.assertTrue(left.reserve(1))
        with self.assertRaises(RepairLimit):
            other.reserve(1)
        left.end_batch(changed=False)
        self.assertTrue(other.reserve(1))
        self.assertEqual(right.attempts, 0)
        self.assertTrue(right.reserve(1))
