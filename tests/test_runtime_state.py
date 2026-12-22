import tempfile
import unittest
from unittest.mock import patch

from runtime_state import RecentRoutes, save_counters, restore_counters


class RuntimeTests(unittest.TestCase):
    def test_restore_only_same_rule_and_trial(self):
        rule = dict(auto=True, id="a", type="domain", value="site.test", created_at=42,
                    success_count=28, last_traffic_at=123,
                    direct_trial=dict(token="trial", attempts=3, successes=3))
        with tempfile.TemporaryDirectory() as directory:
            save_counters(directory, [rule])
            same = dict(rule, success_count=0, direct_trial=dict(token="trial"))
            changed = dict(same, value="other.test", direct_trial={})
            new_trial = dict(same, direct_trial=dict(token="new"))
            restore_counters(directory, [same, changed, new_trial])
            self.assertEqual(same["success_count"], 28)
            self.assertEqual(same["direct_trial"]["attempts"], 3)
            self.assertEqual(changed["success_count"], 0)
            self.assertNotIn("attempts", new_trial["direct_trial"])

    def test_pending_confirmation_survives_restart(self):
        base = dict(auto=True, id="stable", type="domain", value="stable.test")
        saved = dict(base, success_count=1151, fail_count=7, fault_level=3,
                     recent_results="11100", consecutive_failures=2,
                     confirm_at=12345, next_probe_at=12345, probe_state="confirm")
        with tempfile.TemporaryDirectory() as directory:
            save_counters(directory, [saved])
            restore_counters(directory, [base])
        self.assertEqual(base, saved)

    def test_records_are_bounded_and_expire(self):
        recent = RecentRoutes(capacity=1, ttl=300)
        with patch("runtime_state.time.monotonic", return_value=100):
            for host in ["a", "b"]:
                recent.record(host, {"name":"proxy"}, {"auto": True}, False)
            self.assertIsNone(recent.lookup("a"))
            self.assertEqual(recent.lookup("b")["source"], "auto")
        with patch("runtime_state.time.monotonic", return_value=400):
            self.assertIsNone(recent.lookup("b"))
