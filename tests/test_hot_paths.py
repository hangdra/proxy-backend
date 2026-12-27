"""Offline regression tests for connection accounting and dashboard polling."""
import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_temp = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _temp.name
import main


class Rules(list):
    scans = 0

    def __iter__(self):
        self.scans += 1
        return super().__iter__()


class HotPaths(unittest.TestCase):
    def setUp(self):
        self.rules = Rules(dict(id=str(i), auto=True, type="domain", value=f"{i}.test")
                           for i in range(100))
        state = patch.multiple(main, C=dict(rules=self.rules), _route_index=None,
                               TRAFFIC={}, TRAFFIC_SERIES={}, TRAFFIC_DIRTY=False,
                               RULE_TRAFFIC_DIRTY=set(), _HEALTH={}, _HEALTH_ID_CACHE={})
        state.start()
        self.addCleanup(state.stop)

    def test_accounting_reuses_route_index(self):
        old = self.rules[-1]
        list(main.route_candidates("99.test"))
        for i in range(100):
            self.assertEqual(main.record_rule_traffic(old, 100+i), i % 30 == 0)
        self.assertEqual(self.rules.scans, 1)
        main.C["rules"] = [dict(r) for r in self.rules]
        self.assertIs(main._find_rule(old), main.C["rules"][-1])
        main.C["rules"].pop()
        self.assertIsNone(main._find_rule(old))

    def test_first_duplicate_and_identity_fallback(self):
        self.rules[-1]["id"] = "0"
        self.rules[1].pop("id")
        self.assertIs(main._find_rule(self.rules[-1]), self.rules[0])
        self.assertIs(main._find_rule(self.rules[1]), self.rules[1])
        self.rules.reverse()
        main.bump_config_rev()
        self.assertIs(main._find_rule(dict(id="0")), self.rules[0])

    def test_lazy_series_and_daily_expiry(self):
        now = 1800000000
        with patch.object(main, "_traffic_new_series", wraps=main._traffic_new_series) as new:
            for i in range(100):
                main.add_traffic("A", "rx", 42, "proxy", now)
            self.assertEqual(new.call_count, 1)
        self.assertEqual(main.TRAFFIC_SERIES["proxy"]["rx"], 4200)
        rec = main.TRAFFIC["A"]
        daily = rec["daily"]
        main.TRAFFIC_DIRTY = False
        main.traffic_tick(now)
        self.assertIs(rec["daily"], daily)
        daily["2000-01-01"] = [1, 0]
        main.traffic_tick(now+5)
        self.assertEqual(rec["daily"], {main._traffic_day(now): [4200, 0]})

    def test_local_midnight_and_clock_rollback(self):
        midnight = datetime.datetime(2026, 12, 27).timestamp()
        main._traffic_day.cache_clear()
        for delta in (-0.8, -0.1, 0, 0.1, -0.5):
            main.add_traffic("A", "rx", 1, "proxy", midnight + delta)
        self.assertEqual(main.TRAFFIC["A"]["daily"],
                         {"2026-12-26": [3, 0], "2026-12-27": [2, 0]})
        self.assertEqual(main._traffic_day.cache_info().misses, 3)

    def test_status_matches_full_health_and_counts(self):
        self.rules[0]["kind"] = "direct"
        self.rules[1]["auto"] = False
        self.rules[2]["kind"] = "unknown"
        self.assertEqual(main._status_rule_counts(), dict(auto_rules=99, auto_proxy_rules=97,
                                                         auto_direct_rules=1))
        self.assertEqual(self.rules.scans, 1)
        nodes = [dict(name=n, type="socks5", host="localhost", port=1234) for n in "AB"]
        main.C["outbounds"] = nodes
        main._HEALTH[main._health_id(nodes[0])] = dict(disabled_at=10)
        main._HEALTH[main._health_id(nodes[1])] = dict(failed_at=20)
        expected = main._health_list(30)
        self.assertEqual(len(expected["invalid"]), 1)
        with patch.object(main, "_health_id", wraps=main._health_id) as identify:
            for _ in range(5):
                result = main._health_list(30, invalid_only=True)
                self.assertEqual(result["invalid"], expected["invalid"])
                self.assertEqual(result["candidates"], [])
            self.assertEqual(identify.call_count, 2)
            nodes[0] = dict(nodes[0], port=5432)
            self.assertFalse(main._health_list(30, invalid_only=True)["invalid"])
