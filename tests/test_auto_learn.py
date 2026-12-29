#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动学习分流规则的回归测试（完全离线，不访问真实网络）。

覆盖的 bug：旧版本只按「直连 TCP 能连上」学习直连规则，导致
i.redd.it / preview.redd.it 这类 TCP 放行、带 SNI 的 TLS ClientHello
被重置的域名被永久学成 DIRECT。现在 443 端口必须先通过真实 TLS 握手。
"""
import asyncio
import json
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.TemporaryDirectory(prefix="proxy-console-test-")
os.environ["DATA_DIR"] = _TMP.name
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）

ORIGINAL_DIRECT_TLS_OK = main._direct_tls_ok
ORIGINAL_HTTPS_FETCH_SIGNATURE = main._https_fetch_signature
ORIGINAL_PROBE_DIRECT_CONNECTIVITY = main._probe_direct_connectivity


BASE_CONFIG = {
    "proxy_listen": ":19080",
    "web_listen": ":19081",
    "final_outbound": "px",
    "auto_learn": True,
    "follow_default_proxy": True,
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        {"name": "px", "type": "http", "server": "127.0.0.1", "port": 1},
        {"name": "px-b", "type": "http", "server": "127.0.0.1", "port": 2},
        {"name": "px-c", "type": "http", "server": "127.0.0.1", "port": 3},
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


def auto_direct_rule(host, rid="auto-test", value=None):
    return {
        "id": rid, "type": "domain-suffix", "value": value or host,
        "outbound": "DIRECT", "enabled": True, "auto": True, "kind": "direct",
        "fail_count": 0, "success_count": 0, "created_at": 1.0,
    }


def auto_proxy_rule(host, rid="auto-proxy-test", value=None):
    rule = auto_direct_rule(host, rid=rid, value=value)
    rule.update({"outbound": "PROXY", "kind": "proxy"})
    return rule


def http_sig(status=200, location="", content_type="text/html", body_len=1000):
    return {"status": status, "location": location,
            "content_type": content_type, "body_len": body_len}


class AutoLearnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Each case owns its routing config and cooldown history, even after other suites import main.
        state = patch.multiple(main, DATA_DIR=_TMP.name, CONFIG_PATH=os.path.join(_TMP.name, "config.json"),
                               _HEALTH={}, _HEALTH_ID_CACHE={}, _FAILED_OUTBOUNDS={})
        state.start()
        self.addCleanup(state.stop)
        with open(main.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(BASE_CONFIG, f)
        main.C = main.load_config()
        main._direct_tls_ok = ORIGINAL_DIRECT_TLS_OK
        main._https_fetch_signature = ORIGINAL_HTTPS_FETCH_SIGNATURE
        main._probe_direct_connectivity = ORIGINAL_PROBE_DIRECT_CONNECTIVITY
        main.AUTO_DETECT_ATTEMPT_DELAY = 0
        main.AUTO_DIRECT_VERIFIED.clear()
        main.CLIENT_DIRECT_FAILURES.clear()
        # 默认认为本机有网，避免单元测试访问真实 baidu；需要断网的用例再覆盖。
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": True, "at": time.monotonic()})
        main.NODE_STATS.clear()
        main.NOTIFICATIONS.clear()
        main.NOTIFY_DEDUPE.clear()
        main.TRAFFIC.clear()
        main.FAILOVER_TASK = None
        main.FAILOVER_STATE.update({"at_mono": -1e9, "at": 0.0, "ok": False,
                                    "from": "", "to": ""})
        self.connects = []

        async def fake_establish(ob, host, port):
            self.connects.append((ob["name"], host, port))
            return asyncio.StreamReader(), FakeWriter()

        main.establish = fake_establish

    async def test_force_port_skips_learning_but_preserves_manual_direct(self):
        main.C["rules"] = [auto_direct_rule("auto.test"),
                           dict(auto_direct_rule("manual.test"), manual=True)]
        token = main.FORCED.set(True)
        try:
            for host, expected in [("new.test", "px"), ("auto.test", "px"), ("manual.test", "DIRECT")]:
                _, _, ob, err = await main.open_tunnel(host, 80)
                self.assertIsNone(err)
                self.assertEqual(ob["name"], expected)
            self.assertFalse(self.rules_for("new.test"))
        finally:
            main.FORCED.reset(token)

    def test_index_preserves_first_match(self):
        main.C["rules"] = [dict(type="domain", value=str(n), outbound="DIRECT") for n in range(70)]
        main.C["rules"].extend([dict(type="domain-suffix", value="test", outbound="PROXY"),
                                dict(type="domain", value="new.test", outbound="DIRECT")])
        self.assertEqual(main.select_outbound("new.test")[0]["name"], "px")

    def rules_for(self, host):
        return [r for r in main.C["rules"] if r.get("value") == host]

    async def test_high_trust_burst_confirmation_and_recovery(self):
        rule = auto_direct_rule("stable.example")
        rule.update(success_count=1151, fail_count=2)
        main.C["rules"] = [rule]
        self.assertEqual(main.trust_level(rule), 3)
        main.record_direct_rule_failure(rule)
        self.assertEqual(rule["fault_level"], 3)
        self.assertFalse(rule.get("next_probe_at"))
        main.record_direct_rule_success(rule)
        self.assertEqual(rule["consecutive_failures"], 0)
        self.assertEqual(rule["fail_count"], 3)
        self.assertEqual(main.trust_level(rule), 3)
        for _ in range(30):
            main.record_direct_rule_failure(rule)
        self.assertEqual(rule["consecutive_failures"], 1)
        self.assertEqual(rule["fail_count"], 33)
        self.assertEqual(rule["probe_state"], "pending")

        async def only_proxy(ob, host, timeout, label):
            return http_sig() if label == "代理" else None

        main._https_fetch_signature = only_proxy
        await main._review_due_rule(rule, rule["value"])
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["probe_state"], "confirm")
        self.assertEqual(rule["confirm_at"], rule["last_check_at"] + 30)
        rule["confirm_at"] = time.time() - 1
        await main._review_due_rule(rule, rule["value"])
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["fail_count"], 33)
        self.assertAlmostEqual(rule["next_probe_at"] - rule["demoted_at"], 600, delta=1)
        for delay in (1800, 7200, 21600):
            now = rule["next_probe_at"]
            main._review_result(rule, "proxy", now)
            self.assertEqual(rule["next_probe_at"], now + delay)
        main._review_result(rule, "proxy", rule["next_probe_at"])
        self.assertEqual(rule["next_probe_at"], 0)

    async def test_inconclusive_probe_cancels_temporary_proxy(self):
        rule = auto_direct_rule("stable.example")
        rule.update(success_count=10000)
        main.C["rules"] = [rule]
        self.assertEqual(main._review_result(rule, "proxy", 100), "wait")
        self.assertEqual(main._review_result(rule, "invalid", 131), "wait")
        self.assertEqual(rule["confirm_at"], 0)
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(main._review_result(rule, "proxy", 800), "wait")
        self.assertEqual(main._review_result(rule, "direct", 831), "direct")
        self.assertEqual(rule["next_probe_at"], 0)

    async def test_adaptive_tiers_and_trial_extension(self):
        for level, (success, _, limit) in enumerate(main.TRUST_TIERS):
            rule = auto_direct_rule("tiers.example")
            rule.update(success_count=success)
            main.C["rules"] = [rule]
            self.assertEqual(main.trust_level(rule), level)
            for _ in range(limit):
                rule["last_event_at"] = 0
                main.record_direct_rule_failure(rule)
            self.assertEqual(rule["fault_level"], level)
            self.assertEqual(rule["probe_state"], "pending")
            self.assertEqual(rule["kind"], "direct")
        rule = auto_proxy_rule("trial.example")
        main.C["rules"] = [rule]
        main._start_auto_direct_trial(rule, "periodic", "test")
        for i in range(50):
            if i in (5, 15, 25):
                main.record_direct_rule_failure(rule)
            else:
                main.record_direct_rule_success(rule)
        self.assertEqual(rule["direct_trial"]["limit"], 100)
        for _ in range(50):
            main.record_direct_rule_success(rule)
        self.assertEqual(rule["last_direct_trial_result"], "passed")

    async def test_shared_probe_and_partial_proxy_success(self):
        calls = []
        async def fetch(ob, host, timeout, label):
            calls.append(label)
            return http_sig() if label == "代理" and calls.count(label) == 1 else None
        main._https_fetch_signature = fetch
        results = await asyncio.gather(*(main.classify_auto_rule_host("partial.example")
                                         for _ in range(4)))
        self.assertEqual(results, ["unstable"] * 4)
        self.assertEqual(calls.count("代理"), 2)
        self.assertEqual(calls.count("直连"), 3)

    async def test_tcp_ok_but_tls_reset_learns_proxy_not_direct(self):
        async def tls_reset(ob, target, timeout=5.0):
            return False

        main._direct_tls_ok = tls_reset
        r, w, ob, err = await main.open_tunnel("i.redd.it", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        rules = self.rules_for("i.redd.it")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["kind"], "proxy")
        self.assertEqual(rules[0]["outbound"], "PROXY")

    async def test_tls_ok_learns_direct(self):
        async def tls_ok(ob, target, timeout=5.0):
            return True

        main._direct_tls_ok = tls_ok
        r, w, ob, err = await main.open_tunnel("example.com", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "DIRECT")
        rules = self.rules_for("example.com")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["kind"], "direct")
        # 刚验证过的规则在 TTL 内不再重复握手
        self.assertFalse(main.auto_direct_needs_probe(rules[0]))

    async def test_client_reported_direct_failure_learns_proxy_not_direct(self):
        async def tls_ok(ob, target, timeout=5.0):
            return True

        main._direct_tls_ok = tls_ok
        main.CLIENT_DIRECT_FAILURES["avatars.githubusercontent.com"] = (
            time.monotonic() + 3600)
        r, w, ob, err = await main.open_tunnel("avatars.githubusercontent.com", 443)
        self.assertIsNone(err)
        # 浏览器已经报告直连失败：即使后端探测通过，也不能再学成直连
        rules = self.rules_for("avatars.githubusercontent.com")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["kind"], "proxy")
        self.assertEqual(rules[0]["outbound"], "PROXY")

    async def test_client_reported_failure_preserves_existing_auto_direct_rule(self):
        rule = auto_direct_rule("camo.githubusercontent.com")
        main.C["rules"] = [rule]
        main.record_client_direct_failures(["camo.githubusercontent.com"])
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["client_fail_count"], 1)

    async def test_upgraded_manual_rule_is_never_auto_modified(self):
        rule = auto_direct_rule("manual-upgrade.test", rid="auto-upgraded")
        rule.update({"auto": False, "manual": True})
        main.C["rules"] = [rule]

        main.record_client_direct_failures(["manual-upgrade.test"])
        self.assertEqual(rule["outbound"], "DIRECT")
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["fail_count"], 0)

        detect = await main.detect_auto_rules(probe=True, notify=False)
        self.assertEqual(detect["total"], 0)
        self.assertEqual(rule["outbound"], "DIRECT")

        selfcheck = await main.self_check_auto_rules(probe=True)
        self.assertEqual(selfcheck["total"], 0)
        self.assertEqual(main.normalize_auto_rule_metadata(main.C), 0)
        self.assertEqual(rule["outbound"], "DIRECT")
        self.assertEqual(rule["kind"], "direct")

    async def test_stable_direct_rule_ignores_single_client_failure_report(self):
        rule = auto_direct_rule("www.bilibili.com")
        rule["success_count"] = 8
        main.C["rules"] = [rule]
        main.record_client_direct_failures(["www.bilibili.com"])
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["outbound"], "DIRECT")
        # 但这次失败不能白白丢掉：失败次数要更新，供后续“考核”使用
        self.assertEqual(rule["client_fail_count"], 1)
        self.assertEqual(rule["last_fail_kind"], "client")

    async def test_stable_direct_rule_probes_after_repeated_client_failures(self):
        rule = auto_direct_rule("www.bilibili.com")
        rule["success_count"] = 8
        main.C["rules"] = [rule]

        main.record_client_direct_failures(["www.bilibili.com"])
        main.record_client_direct_failures(["www.bilibili.com"])
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["client_fail_count"], 2)

        main.record_client_direct_failures(["www.bilibili.com"])
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["probe_state"], "pending")

    async def test_offline_direct_failure_does_not_learn_proxy(self):
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": False, "at": time.monotonic()})

        async def tls_fail(ob, target, timeout=5.0):
            return False

        main._direct_tls_ok = tls_fail
        r, w, ob, err = await main.open_tunnel("offline.test", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(self.rules_for("offline.test"), [])

    async def test_offline_direct_rule_failure_does_not_demote(self):
        rule = auto_direct_rule("offline-direct.test")
        main.C["rules"] = [rule]
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": False, "at": time.monotonic()})

        async def direct_down(ob, host, port):
            if ob["name"] == "DIRECT":
                raise ConnectionError("network down")
            return asyncio.StreamReader(), FakeWriter()

        main.establish = direct_down
        r, w, ob, err = await main.open_tunnel("offline-direct.test", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["fail_count"], 0)

    async def test_direct_probe_failure_still_uses_configured_proxy(self):
        main.C["rules"] = [{"id": "r1", "type": "domain-suffix",
                            "value": "blocked.test", "outbound": "PROXY",
                            "enabled": True, "auto": False}]
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": False, "at": time.monotonic()})
        calls = []

        async def connect(ob, host, port):
            calls.append((ob["name"], host, port))
            return asyncio.StreamReader(), FakeWriter()

        main.establish = connect
        r, w, ob, err = await main.open_tunnel("blocked.test", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(calls, [("px", "blocked.test", 443)])

    async def test_proxy_success_does_not_wait_for_direct_recheck(self):
        main.DIRECT_CONNECTIVITY.update(checked=True, ok=False, at=time.monotonic() - 300)
        async def unexpected(**kwargs):
            raise AssertionError("正常代理请求不应触发外部直连探测")
        main._probe_direct_connectivity = unexpected
        for outbound, expected in (("PROXY", "px"), ("px-b", "px-b"), ("DIRECT", "DIRECT")):
            main.C["rules"] = [dict(type="domain", value="api.example", outbound=outbound)]
            _, _, ob, err = await main.open_tunnel("api.example", 443)
            self.assertIsNone(err)
            self.assertEqual(ob["name"], expected)
        self.assertEqual(len(self.connects), 3)
        self.assertFalse(main.DIRECT_CONNECTIVITY["ok"])

    async def test_direct_and_proxy_failure_keeps_default_without_retry_storm(self):
        main.DIRECT_CONNECTIVITY.update(checked=True, ok=False, at=time.monotonic())
        main.C["rules"] = [dict(type="domain", value="api.example", outbound="PROXY")]
        async def fail(ob, host, port):
            self.connects.append(ob["name"])
            raise ConnectionError("proxy unavailable")
        main.establish = fail
        _, _, _, err = await main.open_tunnel("api.example", 443)
        self.assertIn("暂不切换", err)
        self.assertEqual(self.connects, ["px"])
        self.assertIsNone(main.FAILOVER_TASK)
        self.assertEqual(main.C["final_outbound"], "px")

    async def test_explicit_direct_never_falls_back_when_direct_probe_failed(self):
        main.DIRECT_CONNECTIVITY.update(checked=True, ok=False, at=time.monotonic())
        main.C["rules"] = [dict(type="domain", value="direct.example", outbound="DIRECT")]
        async def fail(ob, host, port):
            self.connects.append(ob["name"])
            raise ConnectionError("unavailable")
        main.establish = fail
        _, _, _, err = await main.open_tunnel("direct.example", 443)
        self.assertTrue(err)
        self.assertEqual(self.connects, ["DIRECT"])

    async def test_direct_connectivity_probe_is_rate_limited_to_once_per_second(self):
        main.DIRECT_CONNECTIVITY.update(
            {"checked": False, "ok": False, "at": -1e9})
        probes = 0

        async def probe(timeout=2.5):
            nonlocal probes
            probes += 1
            return False

        main._probe_direct_connectivity = probe
        self.assertFalse(await main.direct_internet_ok(force=True))
        self.assertFalse(await main.direct_internet_ok(force=True))
        self.assertEqual(probes, 1)

    async def test_direct_outage_and_recovery_create_notifications(self):
        main.NOTIFICATIONS.clear()
        main.NOTIFY_DEDUPE.clear()
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": True, "at": time.monotonic() - 10,
             "down_since": 0.0})
        online = {"ok": False}

        async def probe(timeout=2.5):
            return online["ok"]

        main._probe_direct_connectivity = probe
        self.assertFalse(await main.direct_internet_ok(force=True))
        down = [n for n in main.NOTIFICATIONS if n["category"] == "network_down"]
        self.assertEqual(len(down), 1)
        self.assertIn("代理继续", down[0]["message"])
        self.assertGreater(down[0]["at"], 0)

        main.DIRECT_CONNECTIVITY["at"] = time.monotonic() - 10
        online["ok"] = True
        self.assertTrue(await main.direct_internet_ok(force=True))
        up = [n for n in main.NOTIFICATIONS if n["category"] == "network_up"]
        self.assertEqual(len(up), 1)
        self.assertIn("恢复", up[0]["title"])

    async def test_failover_combines_failure_and_switch_notification(self):
        self._seed_speeds()

        async def probe(ob, target, timeout=4.0):
            return ob["name"] == "px-b", {"ok": ob["name"] == "px-b"}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy(
            "px", "example.com", 443, "ConnectionError: boom")
        categories = [n["category"] for n in main.NOTIFICATIONS]
        self.assertEqual(categories, ["default_switch"])
        self.assertIn("连接失败", main.NOTIFICATIONS[0]["message"])
        titles = [n["title"] for n in main.NOTIFICATIONS]
        self.assertTrue(any("px → px-b" in title for title in titles))

    async def test_failover_without_candidates_records_notification(self):
        main.C["outbounds"] = [
            ob for ob in main.C["outbounds"] if ob["name"] in ("DIRECT", "px")
        ]

        async def probe(ob, target, timeout=4.0):
            return False, {"ok": False}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy(
            "px", "example.com", 443, "ConnectionError: boom")
        self.assertTrue(any(
            n["category"] == "default_unavailable" and "没有其他代理节点" in n["message"]
            for n in main.NOTIFICATIONS))

    async def test_failover_all_candidates_fail_records_notification(self):
        self._seed_speeds()

        async def probe(ob, target, timeout=4.0):
            return False, {"ok": False}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy(
            "px", "example.com", 443, "ConnectionError: boom")
        self.assertTrue(any(
            n["category"] == "default_switch_failed"
            for n in main.NOTIFICATIONS))

    async def test_self_check_restores_browser_demoted_rule_when_direct_works(self):
        rule = auto_direct_rule("data.bilibili.com")
        rule.update({"outbound": "PROXY", "kind": "proxy",
                     "remark": "自动降级：浏览器直连失败，已改走默认代理出口",
                     "success_count": 8, "demoted_at": time.time()})
        main.C["rules"] = [rule]

        async def fetch(ob, host, timeout=5.0, label=""):
            return http_sig()

        main._https_fetch_signature = fetch
        summary = await main.self_check_auto_rules(probe=True)
        self.assertEqual(summary["repaired"], 1)
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["outbound"], "DIRECT")
        self.assertEqual(rule["remark"], main.AUTO_SELF_CHECK_REMARK)
        self.assertNotIn("demoted_at", rule)

    async def test_self_check_keeps_proxy_when_direct_still_fails(self):
        rule = auto_direct_rule("blocked.bilibili.com")
        rule.update({"outbound": "PROXY", "kind": "proxy",
                     "remark": "自动降级：浏览器直连失败，已改走默认代理出口",
                     "success_count": 3, "demoted_at": time.time()})
        main.C["rules"] = [rule]

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return None
            return http_sig()

        main._https_fetch_signature = fetch
        summary = await main.self_check_auto_rules(probe=True)
        self.assertEqual(summary["repaired"], 0)
        self.assertEqual(summary["kept_proxy"], 1)
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["outbound"], "PROXY")

    async def test_self_check_keeps_proxy_when_direct_result_differs_from_proxy(self):
        rule = auto_proxy_rule("portal.example")
        rule.update({"remark": "自动降级：浏览器直连失败，已改走默认代理出口",
                     "success_count": 3, "demoted_at": time.time()})
        main.C["rules"] = [rule]

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig(status=302,
                                location="https://portal.example/back-soon",
                                body_len=500)
            return http_sig(status=200, body_len=50000)

        main._https_fetch_signature = fetch
        summary = await main.self_check_auto_rules(probe=True)
        self.assertEqual(summary["repaired"], 0)
        self.assertEqual(rule["kind"], "proxy")

    async def test_detect_switches_both_directions_and_notifies_changed_first(self):
        direct_up = auto_direct_rule("direct-up.test", rid="d-up")
        direct_down = auto_direct_rule("direct-down.test", rid="d-down")
        proxy_to_direct = auto_proxy_rule("proxy-direct.test", rid="p-direct")
        proxy_blocked = auto_proxy_rule("proxy-blocked.test", rid="p-blocked")
        proxy_ok = auto_proxy_rule("proxy-ok.test", rid="p-ok")
        disabled = auto_direct_rule("disabled.test", rid="d-off")
        disabled["enabled"] = False
        manual = auto_proxy_rule("manual.test", rid="p-manual")
        manual["manual"] = True
        unsupported = auto_proxy_rule("10.0.0.1", rid="p-ip")
        unsupported["type"] = "ip-cidr"
        unsupported["value"] = "10.0.0.1/32"
        main.C["rules"] = [direct_up, direct_down, proxy_to_direct,
                           proxy_blocked, proxy_ok, disabled, manual,
                           unsupported]

        direct_hosts = {"direct-up.test", "proxy-direct.test"}
        proxy_hosts = {"direct-up.test", "direct-down.test",
                       "proxy-direct.test", "proxy-ok.test"}

        async def fetch(ob, host, timeout=5.0, label=""):
            is_direct = (ob.get("type") or "direct") == "direct"
            ok = host in (direct_hosts if is_direct else proxy_hosts)
            return http_sig() if ok else None

        main._https_fetch_signature = fetch
        summary = await main.detect_auto_rules(probe=True, notify=True)

        self.assertEqual(summary["total"], 8)
        self.assertEqual(summary["checked"], 5)
        self.assertEqual(summary["skipped"], 3)
        self.assertEqual(summary["changed"], 2)
        self.assertEqual(summary["invalid"], 1)
        self.assertEqual(summary["valid"], 4)

        self.assertEqual(direct_up["kind"], "direct")
        self.assertEqual(direct_up["last_check_result"], "ok")
        self.assertEqual(direct_down["kind"], "proxy")
        self.assertEqual(direct_down["outbound"], "PROXY")
        self.assertEqual(direct_down["remark"], main.AUTO_DETECT_REMARK_PROXY)
        self.assertEqual(direct_down["last_check_result"], "direct_to_proxy")
        self.assertEqual(proxy_to_direct["kind"], "direct")
        self.assertEqual(proxy_to_direct["outbound"], "DIRECT")
        self.assertEqual(proxy_to_direct["remark"], main.AUTO_DETECT_REMARK_DIRECT)
        self.assertEqual(proxy_to_direct["last_check_result"], "proxy_to_direct")
        self.assertNotIn("demoted_at", proxy_to_direct)
        self.assertEqual(proxy_blocked["kind"], "proxy")
        self.assertEqual(proxy_blocked["last_check_result"], "invalid")
        self.assertEqual(proxy_ok["kind"], "proxy")
        self.assertEqual(proxy_ok["last_check_result"], "ok")
        self.assertEqual(disabled["kind"], "direct")
        self.assertEqual(manual["kind"], "proxy")
        self.assertEqual(unsupported["kind"], "proxy")

        notices = [n for n in main.NOTIFICATIONS
                   if n["category"] == "auto_detect"]
        self.assertEqual(len(notices), 1)
        notice = notices[0]
        self.assertIn("2 条规则已切换出口", notice["title"])
        message = notice["message"]
        # 已切换的规则优先展示，且直连→代理排在代理→直连之前。
        self.assertIn("【已切换出口｜优先展示】", message)
        self.assertLess(message.index("直连 → 代理：direct-down.test"),
                        message.index("代理 → 直连：proxy-direct.test"))
        self.assertLess(message.index("代理 → 直连：proxy-direct.test"),
                        message.index("【检测无效｜直连与代理均不可用】"))
        self.assertIn("proxy-blocked.test", message)
        self.assertIn("直连 无响应/", message)
        self.assertIn("代理 200/", message)

    async def test_detect_does_not_promote_when_direct_page_differs_from_proxy(self):
        # 现象同 yandex.com：直连能完成 TLS 并返回 302 到地区门户页，代理返回正常页面。
        rule = auto_proxy_rule("portal.example")
        main.C["rules"] = [rule]

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig(status=302,
                                location="https://portal.example/portal/back-soon",
                                body_len=500)
            return http_sig(status=200, body_len=50000)

        main._https_fetch_signature = fetch
        summary = await main.detect_auto_rules(probe=True, notify=True)
        self.assertEqual(summary["changed"], 0)
        self.assertEqual(summary["invalid"], 0)
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["last_check_result"], "unstable")

    async def test_detect_requires_consecutive_direct_successes(self):
        # 现象同 x.com：直连偶尔能完成握手/响应，但随后又超时。
        rule = auto_proxy_rule("flaky.example")
        main.C["rules"] = [rule]
        direct_calls = []

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                direct_calls.append(host)
                # 第一次成功，后续失败：不能因此把代理规则改成直连。
                return http_sig() if len(direct_calls) == 1 else None
            return http_sig()

        main._https_fetch_signature = fetch
        summary = await main.detect_auto_rules(probe=True, notify=True)
        self.assertGreaterEqual(len(direct_calls), 2)
        self.assertEqual(summary["changed"], 0)
        self.assertEqual(rule["kind"], "proxy")

    async def test_detection_notification_can_undo_rule_switches(self):
        direct_down = auto_direct_rule("direct-down.test", rid="d-down")
        direct_down.update({"remark": "原备注", "success_count": 4})
        proxy_up = auto_proxy_rule("proxy-direct.test", rid="p-direct")
        main.C["rules"] = [direct_down, proxy_up]

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig() if host == "proxy-direct.test" else None
            return http_sig()

        main._https_fetch_signature = fetch
        summary = await main.detect_auto_rules(probe=True, notify=True)
        self.assertEqual(summary["changed"], 2)
        self.assertEqual(direct_down["kind"], "proxy")
        self.assertEqual(proxy_up["kind"], "direct")

        notice = next(n for n in main.NOTIFICATIONS
                      if n["category"] == "auto_detect")
        payload = main.notification_payload()
        item = next(n for n in payload["notifications"]
                    if n["id"] == notice["id"])
        self.assertTrue(item["can_undo"])
        self.assertNotIn("undo", item)

        result = await main.undo_notification(notice["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["changed"], 2)
        self.assertEqual(direct_down["kind"], "direct")
        self.assertEqual(direct_down["outbound"], "DIRECT")
        self.assertEqual(direct_down["remark"], "原备注")
        self.assertEqual(direct_down["success_count"], 4)
        self.assertNotIn("demoted_at", direct_down)
        self.assertNotIn("last_check_result", direct_down)
        self.assertEqual(proxy_up["kind"], "proxy")
        self.assertEqual(proxy_up["outbound"], "PROXY")
        self.assertNotIn("remark", proxy_up)
        self.assertNotIn("self_check_at", proxy_up)
        self.assertTrue(notice["undone"])
        self.assertFalse(next(
            n for n in main.notification_payload()["notifications"]
            if n["id"] == notice["id"])["can_undo"])
        again = await main.undo_notification(notice["id"])
        self.assertFalse(again["ok"])
        self.assertIn("已经撤回", again["error"])

    async def test_detection_undo_skips_rule_changed_after_detection(self):
        rule = auto_proxy_rule("manual-later.test", rid="p-later")
        main.C["rules"] = [rule]

        async def fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig()
            return http_sig()

        main._https_fetch_signature = fetch
        await main.detect_auto_rules(probe=True, notify=True)
        self.assertEqual(rule["kind"], "direct")
        notice = next(n for n in main.NOTIFICATIONS
                      if n["category"] == "auto_detect")
        # 用户随后把规则手动改到别的节点：撤回不能覆盖这个修改。
        rule.update({"outbound": "px-b", "kind": "proxy", "manual": True})
        result = await main.undo_notification(notice["id"])
        self.assertFalse(result["ok"])
        self.assertIn("无法撤回", result["error"])
        self.assertEqual(rule["outbound"], "px-b")
        self.assertTrue(rule["manual"])
        self.assertFalse(notice["undone"])

    async def test_notification_undo_metadata_survives_reload(self):
        rule = auto_proxy_rule("reload-undo.test", rid="p-reload")
        main.C["rules"] = [rule]

        async def fetch(ob, host, timeout=5.0, label=""):
            return http_sig()

        main._https_fetch_signature = fetch
        await main.detect_auto_rules(probe=True, notify=True)
        notice_id = next(n["id"] for n in main.NOTIFICATIONS
                         if n["category"] == "auto_detect")
        main.NOTIFICATIONS.clear()
        main.load_notifications()
        loaded = next(n for n in main.NOTIFICATIONS if n["id"] == notice_id)
        self.assertEqual(loaded["undo"]["type"], "auto_detect")
        self.assertEqual(len(loaded["undo"]["changes"]), 1)
        result = await main.undo_notification(notice_id)
        self.assertTrue(result["ok"])
        self.assertEqual(rule["kind"], "proxy")
        self.assertTrue(loaded["undone"])

    async def test_detect_offline_notifies_and_keeps_rules(self):
        rule = auto_direct_rule("offline-check.test")
        main.C["rules"] = [rule]
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": False, "at": time.monotonic()})

        async def fetch(ob, host, timeout=5.0, label=""):
            raise AssertionError("断网时不应发起探测")

        main._https_fetch_signature = fetch
        summary = await main.detect_auto_rules(probe=True, notify=True)
        self.assertTrue(summary["offline"])
        self.assertEqual(summary["checked"], 0)
        self.assertEqual(rule["kind"], "direct")
        notices = [n for n in main.NOTIFICATIONS
                   if n["category"] == "auto_detect"]
        self.assertEqual(len(notices), 1)
        self.assertIn("跳过", notices[0]["title"])
        self.assertIn("网络不可用", notices[0]["message"])

    async def test_load_config_normalizes_auto_rule_kind_from_outbound(self):
        cfg = dict(BASE_CONFIG)
        cfg["rules"] = [{
            "id": "auto-mismatch", "type": "domain-suffix",
            "value": "mismatch.test", "outbound": "DIRECT", "enabled": True,
            "auto": True, "kind": "proxy",
        }]
        with open(os.path.join(_TMP.name, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        loaded = main.load_config()
        rule = next(r for r in loaded["rules"] if r["id"] == "auto-mismatch")
        self.assertEqual(rule["kind"], "direct")

    async def test_direct_tls_probe_verifies_certificate(self):
        seen = []

        class Conn:
            async def write(self, data):
                pass

            async def read_headers(self, limit=65536):
                return (b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n",
                        b"ok")

            async def close(self):
                pass

        async def fake_open(ob, host, port, timeout, verify=False):
            seen.append((host, port, verify))
            return Conn()

        original = main._open_https_tunnel
        main._open_https_tunnel = fake_open
        try:
            ok = await main._direct_tls_ok(
                {"name": "DIRECT", "type": "direct"}, "example.com", timeout=1.0)
        finally:
            main._open_https_tunnel = original
        self.assertTrue(ok)
        self.assertEqual(seen, [("example.com", 443, True)])

    async def test_direct_probe_rejects_403_and_404_when_proxy_responds_normally(self):
        status = {"direct": 403, "proxy": 200}

        async def fake_fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig(status=status["direct"], body_len=300)
            return http_sig(status=status["proxy"],
                            body_len=300 if status["proxy"] >= 400 else 2000)

        main._https_fetch_signature = fake_fetch
        direct = {"name": "DIRECT", "type": "direct"}
        self.assertFalse(await main._direct_tls_ok(direct, "b111.net", timeout=1.0))
        status["direct"] = 404
        self.assertFalse(await main._direct_tls_ok(direct, "www.b111.net", timeout=1.0))
        # 直连和代理都是同样的 403 时不能证明直连被拦截，仍算直连可用
        status.update({"direct": 403, "proxy": 403})
        self.assertTrue(await main._direct_tls_ok(direct, "normal-403.test", timeout=1.0))
        status["direct"] = 200
        self.assertTrue(await main._direct_tls_ok(direct, "b111.net", timeout=1.0))

    async def test_direct_403_learns_proxy_instead_of_direct(self):
        async def fake_fetch(ob, host, timeout=5.0, label=""):
            if (ob.get("type") or "direct") == "direct":
                return http_sig(status=403, body_len=300)
            return http_sig(status=200, body_len=2000)

        main._https_fetch_signature = fake_fetch
        r, w, ob, err = await main.open_tunnel("b111.net", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        rules = self.rules_for("b111.net")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["kind"], "proxy")
        self.assertEqual(rules[0]["outbound"], "PROXY")

    async def test_old_bad_direct_rule_uses_temporary_proxy(self):
        rule = auto_direct_rule("bad.test")
        main.C["rules"] = [rule]

        async def tls_reset(ob, target, timeout=5.0):
            return False

        main._direct_tls_ok = tls_reset
        r, w, ob, err = await main.open_tunnel("bad.test", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["kind"], "direct")
        self.assertEqual(rule["consecutive_failures"], 1)

    async def test_direct_rule_tls_probe_is_cached(self):
        rule = auto_direct_rule("good.test")
        main.C["rules"] = [rule]
        probes = 0

        async def tls_ok(ob, target, timeout=5.0):
            nonlocal probes
            probes += 1
            return True

        main._direct_tls_ok = tls_ok
        for _ in range(3):
            r, w, ob, err = await main.open_tunnel("good.test", 443)
            self.assertIsNone(err)
            self.assertEqual(ob["name"], "DIRECT")
        self.assertEqual(probes, 1)

    async def test_tcp_failure_still_waits_for_threshold(self):
        rule = auto_direct_rule("tcpfail.test")
        main.C["rules"] = [rule]

        async def fake_establish(ob, host, port):
            if ob["name"] == "DIRECT":
                raise ConnectionError("boom")
            self.connects.append((ob["name"], host, port))
            return asyncio.StreamReader(), FakeWriter()

        main.establish = fake_establish
        r, w, ob, err = await main.open_tunnel("tcpfail.test", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["fail_count"], 1)
        self.assertEqual(rule["kind"], "direct")  # 3 次以内仍保留直连，便于观察线路

    def _seed_speeds(self):
        main.NODE_STATS.update({
            "px-b": {"last_kbps": 9000.0, "best_kbps": 9000.0,
                     "last_ok_at": 100.0, "last_fail_at": 0.0},
            "px-c": {"last_kbps": 100.0, "best_kbps": 100.0,
                     "last_ok_at": 100.0, "last_fail_at": 0.0},
        })

    async def test_failover_switches_to_fastest_reachable_candidate(self):
        self._seed_speeds()
        tested = []

        async def probe(ob, target, timeout=4.0):
            tested.append(ob["name"])
            return ob["name"] == "px-b", {"ok": ob["name"] == "px-b"}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy("px", "example.com", 443, "test")
        self.assertEqual(main.C["final_outbound"], "px-b")
        # 先用同一目标复测旧默认，再按历史速度测试候选
        self.assertEqual(tested, ["px", "px-b"])
        with open(os.path.join(_TMP.name, "config.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["final_outbound"], "px-b")

    async def test_default_switch_notification_can_be_undone(self):
        self._seed_speeds()

        async def probe(ob, target, timeout=4.0):
            return ob["name"] == "px-b", {"ok": ob["name"] == "px-b"}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy("px", "example.com", 443, "test")
        self.assertEqual(main.C["final_outbound"], "px-b")
        notice = next(n for n in main.NOTIFICATIONS
                      if n["category"] == "default_switch")
        self.assertTrue(notice["undo"])
        self.assertTrue(next(
            n for n in main.notification_payload()["notifications"]
            if n["id"] == notice["id"])["can_undo"])

        result = await main.undo_notification(notice["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["changed"], 1)
        self.assertEqual(main.C["final_outbound"], "px")
        self.assertTrue(notice["undone"])
        with open(os.path.join(_TMP.name, "config.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["final_outbound"], "px")

    async def test_failover_keeps_default_when_retest_recovers(self):
        tested = []

        async def probe(ob, target, timeout=4.0):
            tested.append(ob["name"])
            return True, {"ok": True}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy("px", "example.com", 443, "test")
        self.assertEqual(main.C["final_outbound"], "px")
        self.assertEqual(tested, ["px"])

    async def test_failover_tries_next_candidate(self):
        self._seed_speeds()
        tested = []

        async def probe(ob, target, timeout=4.0):
            tested.append(ob["name"])
            ok = ob["name"] == "px-c"
            return ok, {"ok": ok}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy("px", "example.com", 443, "test")
        self.assertEqual(main.C["final_outbound"], "px-c")
        self.assertEqual(tested, ["px", "px-b", "px-c"])

    async def test_failover_keeps_default_when_no_candidate(self):
        self._seed_speeds()

        async def probe(ob, target, timeout=4.0):
            return False, {"ok": False, "error": "down"}

        main._quick_probe_outbound = probe
        await main._failover_default_proxy("px", "example.com", 443, "test")
        self.assertEqual(main.C["final_outbound"], "px")
        self.assertFalse(main.FAILOVER_STATE["ok"])

    async def test_proxy_rule_failure_schedules_failover(self):
        main.C["rules"] = [{"id": "r1", "type": "domain-suffix",
                            "value": "blocked.test", "outbound": "PROXY",
                            "enabled": True, "auto": False}]
        scheduled = []
        original = main.schedule_default_proxy_failover
        main.schedule_default_proxy_failover = lambda *a: scheduled.append(a[0]["name"])

        async def dead(ob, host, port):
            raise ConnectionError("dead")

        main.establish = dead
        try:
            r, w, ob, err = await main.open_tunnel("blocked.test", 443)
        finally:
            main.schedule_default_proxy_failover = original
        self.assertIsNotNone(err)
        self.assertEqual(scheduled, ["px"])

    async def test_custom_rule_failure_does_not_use_global_failover(self):
        main.C["rules"] = [{"id": "c1", "type": "domain-suffix",
                            "value": "custom.test", "outbound": "px-b",
                            "enabled": True, "auto": False}]
        main.find_outbound("px-b")["auto_switch"] = False
        scheduled = []
        original = main.schedule_default_proxy_failover
        main.schedule_default_proxy_failover = lambda *a: scheduled.append(a[0]["name"])

        async def dead(ob, host, port):
            raise ConnectionError("custom dead")

        main.establish = dead
        try:
            r, w, ob, err = await main.open_tunnel("custom.test", 443)
        finally:
            main.schedule_default_proxy_failover = original
        self.assertIsNotNone(err)
        self.assertEqual(ob["name"], "px-b")
        self.assertEqual(scheduled, [])       # 自定义规则不走全局故障切换
        titles = [n["title"] for n in main.NOTIFICATIONS]
        self.assertTrue(any("不可用" in title for title in titles))
        self.assertTrue(any("丢弃" in title for title in titles))

    async def test_custom_rule_failure_auto_switches_when_enabled(self):
        main.C["rules"] = [{"id": "c1", "type": "domain-suffix",
                            "value": "custom.test", "outbound": "px-b",
                            "enabled": True, "auto": False}]
        main.find_outbound("px-b")["auto_switch"] = True
        main.find_outbound("px-b")["quota_mb"] = -1
        scheduled = []
        original = main.schedule_default_proxy_failover
        main.schedule_default_proxy_failover = lambda *a: scheduled.append(a[0]["name"])

        async def flaky(ob, host, port):
            if ob["name"] == "px-b":
                raise ConnectionError("custom dead")
            return asyncio.StreamReader(), FakeWriter()

        main.establish = flaky
        try:
            r, w, ob, err = await main.open_tunnel("custom.test", 443)
        finally:
            main.schedule_default_proxy_failover = original
        self.assertIsNone(err)
        self.assertIn(ob["name"], ("px", "px-c"))
        self.assertEqual(scheduled, [])
        titles = [n["title"] for n in main.NOTIFICATIONS]
        self.assertTrue(any("自动切换" in title for title in titles))

    async def test_custom_rule_quota_exceeded_falls_back(self):
        main.C["rules"] = [{"id": "c1", "type": "domain-suffix",
                            "value": "custom.test", "outbound": "px-b",
                            "enabled": True, "auto": False}]
        pxb = main.find_outbound("px-b")
        pxb.update({"quota_mb": 1, "quota_period": "day",
                    "quota_up": True, "quota_down": True, "auto_switch": True})
        main.add_traffic("px-b", "rx", 2 * 1024 * 1024, kind="proxy")

        async def ok(ob, host, port):
            return asyncio.StreamReader(), FakeWriter()

        main.establish = ok
        r, w, ob, err = await main.open_tunnel("custom.test", 443)
        self.assertIsNone(err)
        self.assertNotEqual(ob["name"], "px-b")
        titles = [n["title"] for n in main.NOTIFICATIONS]
        self.assertTrue(any("上限" in title for title in titles))
        self.assertTrue(any("自动切换" in title for title in titles))

    async def test_custom_rule_quota_exceeded_drops_when_auto_switch_off(self):
        main.C["rules"] = [{"id": "c1", "type": "domain-suffix",
                            "value": "custom.test", "outbound": "px-b",
                            "enabled": True, "auto": False}]
        pxb = main.find_outbound("px-b")
        pxb.update({"quota_mb": 1, "quota_period": "day",
                    "quota_up": True, "quota_down": True, "auto_switch": False})
        main.add_traffic("px-b", "rx", 2 * 1024 * 1024, kind="proxy")

        async def ok(ob, host, port):
            return asyncio.StreamReader(), FakeWriter()

        main.establish = ok
        r, w, ob, err = await main.open_tunnel("custom.test", 443)
        self.assertIsNotNone(err)
        self.assertEqual(ob["name"], "px-b")
        titles = [n["title"] for n in main.NOTIFICATIONS]
        self.assertTrue(any("停止代理" in title or "丢弃" in title for title in titles))

    async def test_custom_name_equal_default_does_not_trigger_global_failover(self):
        main.C["rules"] = [{"id": "c1", "type": "domain-suffix",
                            "value": "same.test", "outbound": "px",
                            "enabled": True, "auto": False}]
        main.find_outbound("px")["auto_switch"] = False
        main.find_outbound("px")["quota_mb"] = -1
        scheduled = []
        original = main.schedule_default_proxy_failover
        main.schedule_default_proxy_failover = lambda *a: scheduled.append(a[0]["name"])

        async def dead(ob, host, port):
            raise ConnectionError("same node dead")

        main.establish = dead
        try:
            r, w, ob, err = await main.open_tunnel("same.test", 443)
        finally:
            main.schedule_default_proxy_failover = original
        self.assertIsNotNone(err)
        self.assertEqual(scheduled, [])

    async def test_proxy_fallback_failure_schedules_failover(self):
        scheduled = []
        original = main.schedule_default_proxy_failover
        main.schedule_default_proxy_failover = lambda *a: scheduled.append(a[0]["name"])

        async def dead(ob, host, port):
            raise ConnectionError("dead")

        main.establish = dead
        try:
            r, w, ob, err = await main._proxy_fallback(
                main.find_direct_outbound(), "x.test", 443, "direct failed")
        finally:
            main.schedule_default_proxy_failover = original
        self.assertIsNotNone(err)
        self.assertEqual(scheduled, ["px"])

    def test_speed_history_merge_and_ranking(self):
        main.NODE_STATS.clear()
        main.record_speed_results([
            {"name": "px", "ok": True, "kbps": 123.4, "latency_ms": 50, "at": 1000},
            {"name": "px-b", "ok": True, "kbps": 9000, "latency_ms": 80, "at": 1000},
            {"name": "px-c", "ok": True, "kbps": 100, "latency_ms": 30, "at": 1000},
        ])
        # 更旧的结果不能覆盖更新的成功速度
        main.record_speed_results([{"name": "px", "ok": True, "kbps": 50, "at": 900}])
        self.assertEqual(main.NODE_STATS["px"]["last_kbps"], 123.4)
        self.assertEqual(main.NODE_STATS["px"]["best_kbps"], 123.4)
        names = [ob["name"] for ob in main.rank_failover_candidates(exclude="px")]
        self.assertEqual(names, ["px-b", "px-c"])
        # 前端 Date.now() 毫秒时间戳要归一化成秒
        main.record_speed_results([{"name": "px", "ok": True, "kbps": 200,
                                    "at": 1_700_000_000_000}])
        self.assertAlmostEqual(main.NODE_STATS["px"]["last_ok_at"], 1_700_000_000.0)

    async def test_probe_detects_real_tls_reset(self):
        """本地模拟「TCP 可连、收到 ClientHello 后 RST」的墙。"""
        async def handler(reader, writer):
            try:
                await reader.read(4096)
            except Exception:
                pass
            sock = writer.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                struct.pack("ii", 1, 0))
            writer.transport.abort()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            async def fake_establish(ob, host, p):
                return await asyncio.open_connection("127.0.0.1", port)

            main.establish = fake_establish
            ok = await main._direct_tls_ok(
                {"name": "DIRECT", "type": "direct"}, "blocked.example", timeout=3.0)
            self.assertFalse(ok)
        finally:
            server.close()
            await server.wait_closed()


class FollowDefaultProxyTests(unittest.TestCase):
    """follow_default_proxy=true 时，规则的代理出口应统一存 PROXY 别名。

    旧版本会把当时默认代理的具体节点名写进规则；开启跟随后这些名字在运行时
    会被忽略，存储值和实际出口脱节，还会让「删除被引用节点」被校验拦下。
    """

    def setUp(self):
        self.path = main.CONFIG_PATH
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(BASE_CONFIG, f)

    def write_config(self, cfg):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def read_rules(self):
        with open(self.path, encoding="utf-8") as f:
            return {r["id"]: r["outbound"] for r in json.load(f)["rules"]}

    def test_load_keeps_legacy_proxy_names_as_custom_nodes(self):
        cfg = json.loads(json.dumps(BASE_CONFIG))
        cfg["outbounds"].append({"name": "direct-lan", "type": "direct"})
        cfg["rules"] = [
            {"id": "r-proxy", "type": "domain-suffix", "value": "a.test",
             "outbound": "px-b", "enabled": True},
            {"id": "r-direct-node", "type": "domain-suffix", "value": "b.test",
             "outbound": "direct-lan", "enabled": True},
            {"id": "r-alias", "type": "domain-suffix", "value": "c.test",
             "outbound": "PROXY", "enabled": True},
            {"id": "r-dangling", "type": "domain-suffix", "value": "d.test",
             "outbound": "gone-node", "enabled": True},
        ]
        self.write_config(cfg)

        loaded = main.load_config()
        outs = {r["id"]: r["outbound"] for r in loaded["rules"]}
        # 具名出口现在表示「固定使用这个节点」，不再改写为 PROXY
        self.assertEqual(outs["r-proxy"], "px-b")
        self.assertEqual(outs["r-direct-node"], "direct-lan")
        self.assertEqual(outs["r-alias"], "PROXY")
        self.assertEqual(outs["r-dangling"], "gone-node")

        # 加载时不再改写规则，也不应该偷偷写回配置文件
        self.assertEqual(self.read_rules()["r-proxy"], "px-b")
        self.assertEqual(self.read_rules()["r-dangling"], "gone-node")

    def test_load_keeps_node_names_when_follow_disabled(self):
        cfg = json.loads(json.dumps(BASE_CONFIG))
        cfg["follow_default_proxy"] = False
        cfg["rules"] = [{"id": "r", "type": "domain-suffix", "value": "a.test",
                         "outbound": "px-b", "enabled": True}]
        self.write_config(cfg)

        loaded = main.load_config()
        self.assertEqual(loaded["rules"][0]["outbound"], "px-b")
        self.assertEqual(self.read_rules()["r"], "px-b")

    def test_validate_rejects_dangling_name_in_both_modes(self):
        cfg = json.loads(json.dumps(BASE_CONFIG))
        cfg["rules"] = [{"id": "r", "type": "domain-suffix", "value": "a.test",
                         "outbound": "gone-node", "enabled": True}]
        self.assertIn("指向了不存在的节点", main.validate_config(cfg))

        cfg["follow_default_proxy"] = False
        self.assertIn("指向了不存在的节点", main.validate_config(cfg))


if __name__ == "__main__":
    unittest.main(verbosity=2)
