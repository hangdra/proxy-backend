#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每 24 小时自动规则巡检、直连试用和 50 次调用回滚的离线回归测试。"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="proxy-console-periodic-test-"))
sys.path.insert(0, REPO)

import main  # noqa: E402


BASE_CONFIG = {
    "proxy_listen": ":19082",
    "web_listen": ":19083",
    "final_outbound": "px",
    "auto_learn": True,
    "follow_default_proxy": True,
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        {"name": "px", "type": "http", "server": "127.0.0.1", "port": 1},
    ],
    "rules": [],
    "bypass_domains": ["localhost", "127.0.0.1"],
    "test_target": "1.1.1.1:443",
    "web_username": "",
    "web_password": "",
}


class FakeWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    def write(self, data):
        pass

    async def drain(self):
        pass


def proxy_rule(host, rid=None, **extra):
    rule = {
        "id": rid or f"auto-{host}",
        "type": "domain-suffix",
        "value": host,
        "outbound": "PROXY",
        "enabled": True,
        "auto": True,
        "kind": "proxy",
        "fail_count": 0,
        "success_count": 0,
        "created_at": time.time() - 600,
        "remark": main.AUTO_RULE_REMARK,
    }
    rule.update(extra)
    return rule


def http_sig(status=200, location="", content_type="text/html", body_len=1000):
    return {"status": status, "location": location,
            "content_type": content_type, "body_len": body_len}


class PeriodicAutoCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with open(main.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(BASE_CONFIG, f)
        main.C = main.load_config()
        main.AUTO_DETECT_ATTEMPT_DELAY = 0
        main.AUTO_DIRECT_VERIFIED.clear()
        main.CLIENT_DIRECT_FAILURES.clear()
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": True, "at": time.monotonic(), "down_since": 0.0})
        main.NODE_STATS.clear()
        main.NOTIFICATIONS.clear()
        main.NOTIFY_DEDUPE.clear()
        main.SUCCESS_DIRTY.clear()
        main.RULE_TRAFFIC_DIRTY.clear()
        main.AUTO_RULE_PERIODIC_SUMMARY = None

        async def fetch(ob, host, timeout=5.0, label=""):
            return http_sig()

        main._https_fetch_signature = fetch
        self.connects = []

        async def establish(ob, host, port):
            self.connects.append((ob["name"], host, port))
            return asyncio.StreamReader(), FakeWriter()

        main.establish = establish

    async def switch_one(self, host="example.com", rule=None):
        rule = rule or proxy_rule(host, last_traffic_at=time.time() - 60)
        main.C["rules"] = [rule]
        summary = await main.auto_rule_periodic_self_check(probe=True, notify=True)
        self.assertEqual(summary["switched"], 1)
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["outbound"], "DIRECT")
        self.assertEqual(rule["direct_trial"]["attempts"], 0)
        self.assertEqual(rule["direct_trial"]["limit"], 50)
        return rule

    async def test_only_recent_traffic_auto_proxy_rules_are_checked(self):
        now = time.time()
        recent = proxy_rule("recent.example", "p-recent",
                            last_traffic_at=now - 3600)
        old = proxy_rule("old.example", "p-old", last_traffic_at=now - 3 * 86400 - 60)
        direct = proxy_rule("direct.example", "d-recent",
                            last_traffic_at=now, outbound="DIRECT", kind="direct")
        disabled = proxy_rule("disabled.example", "p-disabled",
                              last_traffic_at=now, enabled=False)
        manual = proxy_rule("manual.example", "p-manual",
                            last_traffic_at=now, manual=True)
        unsupported = proxy_rule("10.0.0.1/32", "p-ip", type="ip-cidr",
                                 last_traffic_at=now)
        bypass = proxy_rule("localhost", "p-bypass", last_traffic_at=now)
        main.C["rules"] = [recent, old, direct, disabled, manual,
                           unsupported, bypass]

        summary = await main.auto_rule_periodic_self_check(probe=True, notify=True)

        self.assertEqual(summary["total"], 7)
        self.assertEqual(summary["candidates"], 1)
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["switched"], 1)
        self.assertEqual(summary["switched_rules"][0]["value"], "recent.example")
        self.assertEqual(summary["skipped_reasons"]["direct"], 1)
        self.assertEqual(summary["skipped_reasons"]["disabled"], 1)
        self.assertEqual(summary["skipped_reasons"]["manual"], 1)
        self.assertEqual(summary["skipped_reasons"]["unsupported"], 1)
        self.assertEqual(summary["skipped_reasons"]["bypass"], 1)
        self.assertEqual(summary["skipped_reasons"]["no_recent_traffic"], 1)

        self.assertEqual(recent["kind"], "direct")
        self.assertEqual(recent["direct_trial"]["source"], "periodic")
        self.assertEqual(recent["last_periodic_check_result"], "proxy_to_direct")
        self.assertEqual(old["kind"], "proxy")
        self.assertEqual(direct["kind"], "direct")
        self.assertEqual(disabled["kind"], "proxy")
        self.assertEqual(manual["kind"], "proxy")
        self.assertEqual(unsupported["kind"], "proxy")
        self.assertEqual(bypass["kind"], "proxy")

        notice = next(n for n in main.NOTIFICATIONS
                      if n["category"] == "auto_self_check")
        self.assertIn("recent.example", notice["message"])
        self.assertIn("50", notice["title"])
        self.assertIn("代理 → 直连", notice["message"])

    async def test_direct_response_differing_from_proxy_keeps_proxy(self):
        rule = proxy_rule("portal.example", "p-portal", last_traffic_at=time.time())

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig(status=302, location="https://portal.example/blocked",
                                body_len=300)
            return http_sig(status=200, body_len=50000)

        main._https_fetch_signature = fetch
        main.C["rules"] = [rule]
        summary = await main.auto_rule_periodic_self_check(probe=True, notify=True)

        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["switched"], 0)
        self.assertEqual(summary["kept_proxy"], 1)
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["outbound"], "PROXY")
        self.assertNotIn("direct_trial", rule)

    async def test_confirmed_failure_rolls_back_and_notifies(self):
        rule = await self.switch_one("fail.example", proxy_rule(
            "fail.example", "p-fail", fail_count=2,
            last_traffic_at=time.time() - 60))
        original_remark = main.AUTO_RULE_REMARK
        switched_notices = len(main.NOTIFICATIONS)

        async def fail_direct_ok_proxy(ob, host, port):
            self.connects.append((ob["name"], host, port))
            if ob["name"] == "DIRECT":
                raise ConnectionError("direct reset")
            return asyncio.StreamReader(), FakeWriter()

        main.establish = fail_direct_ok_proxy
        r, w, ob, err = await main.open_tunnel("fail.example", 443)

        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["fail_count"], 3)
        self.assertEqual(rule["direct_trial"]["attempts"], 1)
        self.assertEqual(len(main.NOTIFICATIONS), switched_notices)
        async def only_proxy(ob, host, timeout, **kwargs):
            return {"status": 200} if ob["name"] == "px" else None
        main._https_fetch_signature = only_proxy
        main._schedule_probe(rule, time.time())
        await main._review_due_rule(rule, rule["value"])
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["outbound"], "PROXY")
        self.assertEqual(rule["fail_count"], 3)
        self.assertEqual(rule["remark"], original_remark)
        self.assertNotIn("direct_trial", rule)
        self.assertEqual(rule["last_direct_trial_rollback_attempt"], 1)
        self.assertEqual(rule["last_fail_kind"], "connect")
        self.assertEqual(self.connects[-1][0], "px")

        rollbacks = [n for n in main.NOTIFICATIONS
                     if n["category"] == "auto_self_check"
                     and "回滚" in n["title"]]
        self.assertEqual(len(rollbacks), 1)
        self.assertIn("fail.example", rollbacks[0]["title"])
        self.assertIn("第 1 次消费者调用失败", rollbacks[0]["message"])
        self.assertEqual(len(main.NOTIFICATIONS), switched_notices + 1)

    async def test_tls_failure_during_trial_keeps_trial(self):
        rule = await self.switch_one("tlsfail.example")
        main.AUTO_DIRECT_VERIFIED.clear()

        async def tls_fail(ob, target, timeout=5.0):
            return False

        main._direct_tls_ok = tls_fail
        r, w, ob, err = await main.open_tunnel("tlsfail.example", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["direct_trial"]["attempts"], 1)
        self.assertEqual(rule["last_fail_kind"], "tls")

    async def test_fifty_successful_consumer_calls_complete_trial(self):
        rule = proxy_rule("fifty.example", "p-fifty", success_count=5,
                          last_traffic_at=time.time() - 60)
        rule = await self.switch_one("fifty.example", rule)

        for i in range(49):
            r, w, ob, err = await main.open_tunnel("fifty.example", 443)
            self.assertIsNone(err)
            self.assertEqual(ob["name"], "DIRECT")
            self.assertEqual(rule["direct_trial"]["attempts"], i + 1)
        self.assertEqual(rule["kind"], "direct")
        self.assertIn("direct_trial", rule)

        r, w, ob, err = await main.open_tunnel("fifty.example", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "DIRECT")
        self.assertNotIn("direct_trial", rule)
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["outbound"], "DIRECT")
        self.assertEqual(rule["success_count"], 55)
        self.assertEqual(rule["last_direct_trial_result"], "passed")
        self.assertEqual(rule["remark"], main.AUTO_RULE_PERIODIC_REMARK_CONFIRMED)
        self.assertTrue(any(
            n["category"] == "auto_self_check" and "试用通过" in n["title"]
            for n in main.NOTIFICATIONS))

    async def test_offline_failure_pauses_trial(self):
        rule = await self.switch_one("offline-trial.example")
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": False, "at": time.monotonic()})

        async def direct_down(ob, host, port):
            if ob["name"] == "DIRECT":
                raise ConnectionError("network down")
            return asyncio.StreamReader(), FakeWriter()

        main.establish = direct_down
        r, w, ob, err = await main.open_tunnel("offline-trial.example", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["direct_trial"]["attempts"], 0)

    async def test_consumer_traffic_timestamp_enables_next_check(self):
        rule = proxy_rule("traffic.example", "p-traffic")
        self.assertNotIn("last_traffic_at", rule)
        main.C["rules"] = [rule]

        r, w, ob, err = await main.open_tunnel("traffic.example", 80)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertIn("last_traffic_at", rule)
        self.assertTrue(main.auto_rule_has_recent_traffic(rule))

        rule["last_traffic_at"] = time.time() - 3 * 86400 - 1
        self.assertFalse(main.auto_rule_has_recent_traffic(rule))

    async def test_browser_failure_during_trial_keeps_trial(self):
        rule = await self.switch_one("browser-fail.example")
        changed = main.record_client_direct_failures(["browser-fail.example"])
        self.assertEqual(changed, [])
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["client_fail_count"], 1)

    async def test_auto_detect_undo_also_clears_direct_trial(self):
        rule = proxy_rule("undo-trial.example", "p-undo-trial",
                          last_traffic_at=time.time())
        main.C["rules"] = [rule]
        summary = await main.detect_auto_rules(probe=True, notify=True)
        self.assertEqual(summary["changed"], 1)
        self.assertEqual(rule["kind"], "direct")
        self.assertIn("direct_trial", rule)
        notice = next(n for n in main.NOTIFICATIONS
                      if n["category"] == "auto_detect")
        result = await main.undo_notification(notice["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["outbound"], "PROXY")
        self.assertNotIn("direct_trial", rule)

    async def test_upgrading_trial_rule_to_manual_clears_trial_state(self):
        rule = await self.switch_one("manual-upgrade.example")
        rule["auto"] = False
        rule["manual"] = True
        self.assertGreaterEqual(main.normalize_auto_rule_metadata(main.C), 1)
        self.assertNotIn("direct_trial", rule)
        # 用户接管后，即使之后有连接失败也不能再按巡检试用的规则自动回滚。
        self.assertEqual(rule["outbound"], "DIRECT")
        main.record_client_direct_failures(["manual-upgrade.example"])
        self.assertEqual(rule["outbound"], "DIRECT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
