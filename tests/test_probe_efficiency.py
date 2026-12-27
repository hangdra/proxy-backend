"""分流和主动探测回归测试。仅使用模拟出口与临时数据。"""
import asyncio
import os
import socket
import ssl
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main


def auto(host, **extra):
    rule = dict(id=host, value=host, type="domain-suffix", auto=True,
                outbound="PROXY", kind="proxy", last_traffic_at=time.time())
    return dict(rule, **extra)


class EfficiencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg = dict(rules=[], bypass_domains=[], final_outbound="px",
                   outbounds=[dict(type="direct", name="DIRECT"), dict(type="http", name="px")])
        config = patch.multiple(main, C=cfg, DATA_DIR=temp.name, SUCCESS_DIRTY=set(),
                                AUTO_RULE_PERIODIC_SUMMARY=None, _route_index=None,
                                AUTO_DETECT_ATTEMPT_DELAY=0)
        config.start()
        self.addCleanup(config.stop)

    def test_domain_skips_cidrs_and_ip_respects_order(self):
        cidrs = [dict(type="ip-cidr", value="10.0.0.0/8", outbound="PROXY") for _ in range(3000)]
        final = dict(type="final", outbound="DIRECT")
        main.C["rules"] = cidrs + [final]
        with patch.object(main.ipaddress, "ip_address", wraps=main.ipaddress.ip_address) as parse, \
                patch.object(main, "rule_match", wraps=main.rule_match) as match:
            for _ in range(500):
                self.assertIs(main.select_outbound("example.test")[1]["rule"], final)
            self.assertEqual(parse.call_count, 500)
            self.assertEqual(match.call_count, 500)
            self.assertIs(main.select_outbound("10.1.1.1")[1]["rule"], cidrs[0])
            self.assertIs(main.select_outbound("11.1.1.1")[1]["rule"], final)
            self.assertEqual(parse.call_count, 502)
        main.C["rules"].insert(0, dict(type="domain-keyword", value="10.", outbound="DIRECT"))
        self.assertIs(main.select_outbound("10.1.1.1")[1]["rule"], main.C["rules"][0])

    def test_bypass_and_small_list(self):
        entries = ["*.example.test", "10.0.0.0/8", "[::1]"]
        main.C["bypass_domains"] = entries
        main.C["rules"] = [dict(type="ip-cidr", value="2001:db8::/32", outbound="PROXY")]
        for host in ["EXAMPLE.TEST.", "a.example.test", "[::1]", "10.1.1.1"]:
            self.assertEqual(main.select_outbound(host)[1]["reason"], "bypass")
        entries[1] = "192.168.0.0/16"
        self.assertEqual(main.select_outbound("10.1.1.1")[1]["reason"], "fallback")
        self.assertEqual(main.select_outbound("[2001:db8::1]")[1]["reason"], "rule")

    async def test_foreground_waiters_share_result_and_failure_kind(self):
        release = asyncio.Event()

        async def fetch(*args, **kwargs):
            await release.wait()
            return {"status": 429}

        async def one():
            ok = await main._shared_direct_check(main.C["outbounds"][0], "site.test")
            return ok, main._probe_failure.get()

        with patch.object(main, "_https_fetch_signature", side_effect=fetch) as probe:
            tasks = [asyncio.create_task(one()) for _ in range(12)]
            await asyncio.sleep(0)
            tasks[0].cancel()
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertIsInstance(results[0], asyncio.CancelledError)
            self.assertEqual(results[1:], [(False, "limited")] * 11)
            self.assertEqual(probe.await_count, 1)
            self.assertFalse(main._direct_checks)

    async def test_periodic_skip_survives_restart_without_connectivity_probe(self):
        now = time.time()
        rule = auto("recent.test")
        main.C["rules"] = [rule]
        with patch.object(main, "direct_internet_ok", return_value=True) as online, \
                patch.object(main, "classify_auto_rule_host", return_value="proxy") as classify:
            await main.auto_rule_periodic_self_check(now=now, notify=False)
            main.save_counters(main.DATA_DIR, [rule])
            reloaded = auto("recent.test")
            main.C["rules"] = [reloaded]
            main.restore_counters(main.DATA_DIR, [reloaded])
            again = await main.auto_rule_periodic_self_check(now=now+3600, notify=False)
            self.assertEqual(again["skipped_reasons"]["recently_checked"], 1)
            self.assertEqual(again["next_in"], 23*3600)
            online.assert_awaited_once()
            classify.assert_awaited_once()
            await main.auto_rule_periodic_self_check(now=now+86400, notify=False)
            self.assertEqual(classify.await_count, 2)

    async def test_no_stale_periodic_switch(self):
        rule = auto("site.test")
        main.C["rules"] = [rule]

        async def change(*args, **kwargs):
            rule["next_probe_at"] = time.time()+30
            return "direct"

        with patch.object(main, "direct_internet_ok", return_value=True), \
                patch.object(main, "classify_auto_rule_host", side_effect=change):
            await main.auto_rule_periodic_self_check(notify=False)
        self.assertEqual(rule["kind"], "proxy")
        self.assertNotIn("last_periodic_check_at", rule)

    async def test_conservative_retry_stop(self):
        for code, expected in [(429, "limited"), (503, "server")]:
            with patch.object(main, "_https_fetch_signature", return_value={"status": code}) as fetch:
                self.assertEqual(await main._compare_routes("busy.test", 4), expected)
                self.assertEqual(fetch.await_count, 1)

    async def test_slow_proxy_reserves_last_direct_sample(self):
        for first, last, expected in [(None, 200, "unstable"), (403, 200, "unstable"),
                                      (None, None, "proxy"), (404, 403, "proxy")]:
            with self.subTest(first=first, last=last):
                events = []
                async def fetch(ob, host, timeout, label):
                    if label == "代理":
                        await asyncio.sleep(0)
                        events.append("proxy")
                        return {"status": 200}
                    events.append("direct")
                    code = last if events.count("direct") == 3 else first
                    return {"status": code} if code else None

                with patch.object(main, "_https_fetch_signature", side_effect=fetch):
                    result = await asyncio.wait_for(main._compare_routes("slow.test", 4), 1)
                self.assertEqual(events, ["direct", "direct", "proxy", "proxy", "direct"])
                self.assertEqual(result, expected)

    async def test_proxy_stop_cancels_reserved_direct(self):
        for code, expected in [(429, "limited"), (502, "server")]:
            events = []
            async def fetch(ob, host, timeout, label):
                events.append(label)
                return {"status": code} if label == "代理" else None

            with patch.object(main, "_https_fetch_signature", side_effect=fetch):
                self.assertEqual(await asyncio.wait_for(main._compare_routes("busy.test", 4), 1),
                                 expected)
            self.assertEqual(events, ["直连", "直连", "代理"])

    async def test_normal_direct_does_not_wait_for_proxy(self):
        done = asyncio.Event()
        calls = []
        async def fetch(ob, host, timeout, label):
            calls.append(label)
            if label == "代理":
                await done.wait()
            elif calls.count(label) == 3:
                done.set()
            return {"status": 200}

        with patch.object(main, "_https_fetch_signature", side_effect=fetch):
            self.assertEqual(await asyncio.wait_for(main._compare_routes("ok.test", 4), 1), "direct")
        self.assertEqual(calls.count("直连"), 3)
        self.assertEqual(calls.count("代理"), 2)

    async def test_fast_proxy_keeps_direct_spacing(self):
        proxy_done = asyncio.Event()
        calls = []
        async def fetch(ob, host, timeout, label):
            calls.append(label)
            if label == "代理":
                if calls.count(label) == 2:
                    proxy_done.set()
                return {"status": 200}
            if calls.count(label) == 2:
                await proxy_done.wait()
            return None

        with patch.object(main, "_https_fetch_signature", side_effect=fetch), \
                patch.object(main, "AUTO_DETECT_ATTEMPT_DELAY", 0.01), \
                patch.object(main.asyncio, "wait_for", wraps=asyncio.wait_for) as wait:
            self.assertEqual(await main._compare_routes("fast.test", 4), "proxy")
            self.assertEqual(wait.await_count, 3)

    async def test_shared_diagnostics_and_notification(self):
        original = main._https_fetch_signature
        errors = [socket.gaierror("private"), asyncio.TimeoutError(), ConnectionResetError()]
        async def fetch(ob, host, timeout, label):
            if label == "代理":
                return {"status": 200}
            return await original(ob, host, timeout, label)

        reports = [{}, {}]
        host = "detail.test"
        with patch.object(main, "_open_https_tunnel", side_effect=errors) as tunnel, \
                patch.object(main, "_https_fetch_signature", side_effect=fetch) as samples:
            results = await asyncio.gather(*(main.classify_auto_rule_host(host, details=d)
                                             for d in reports))
        self.assertEqual(results, ["proxy", "proxy"])
        self.assertEqual(tunnel.await_count, 3)
        self.assertEqual(samples.await_count, 5)
        self.assertEqual(reports[0], reports[1])
        message = main._auto_detect_notification_message(dict(
            checked=1, changed=1, direct_to_proxy=[dict(value=host, detail=reports[0][host])]))
        for output in ("DNS解析失败", "超时", "连接重置", "代理 200/", "ms"):
            self.assertIn(output, message)
        self.assertNotIn("private", message)
        self.assertEqual(main._sample_error_name(ssl.SSLError()), "TLS失败")
        self.assertEqual(main._sample_error_name(ConnectionRefusedError()), "连接被拒绝")

    async def test_manual_scope_and_progress(self):
        main.C["rules"] = [auto("active.test"), auto("old.test", last_traffic_at=1)]
        progress = {}
        with patch.object(main, "direct_internet_ok", return_value=True), \
                patch.object(main, "save_config"), \
                patch.object(main, "classify_auto_rule_host", return_value="proxy") as probe:
            await main.detect_auto_rules(notify=False, recent_only=True, progress=progress)
            self.assertEqual(progress, {"done": 1, "total": 1})
            self.assertEqual(probe.await_args.args[0], "active.test")
            await main.detect_auto_rules(notify=False, progress=progress)
            self.assertEqual(progress, {"done": 2, "total": 2})

    async def test_batch_deduplicates_across_slots(self):
        hosts = ["first.test", "other.test", "first.test"]
        with patch.object(main, "classify_auto_rule_host", side_effect=["direct", "proxy"]) as check:
            results = await main._classify_batch([({}, h) for h in hosts], 4, 1)
        self.assertEqual(results, ["direct", "proxy", "direct"])
        self.assertEqual(check.await_count, 2)

    async def test_location_duplicate(self):
        with patch.object(main, "lookup_host_location", return_value={"country":"test"}) as lookup:
            rows = await main._geolocate_hosts_async(["x.test", "x.test"])
        lookup.assert_called_once_with("x.test")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], rows[1])

    async def test_manual_route_blocks_background_probe(self):
        main.C["rules"] = [dict(type="domain-suffix", value="example.test", outbound="PROXY"),
                           auto("app.example.test")]
        with patch.object(main, "direct_internet_ok", return_value=True) as online:
            for job in (main.auto_rule_periodic_self_check, main.detect_auto_rules):
                summary = await job(notify=False)
                self.assertEqual(summary["skipped_reasons"]["manual"], 1)
            online.assert_not_awaited()

    def test_geolocation_skips_local_ips(self):
        with patch.object(main, "GEO_CACHE", {}), patch.object(main, "_geolocate_ip") as lookup:
            for ip in ["127.0.0.1", "192.168.1.1", "::1", "fe80::1"]:
                self.assertIsNone(main.lookup_host_location(ip))
            lookup.assert_not_called()

    async def test_detection_api_scope(self):
        for query, expected in [("", False), ("?scope=recent", True), ("?scope=all", False),
                                ("?scope=unknown", None)]:
            reader = asyncio.StreamReader()
            reader.feed_data(f"POST /api/auto-rules/detect{query} HTTP/1.1\r\n\r\n".encode())
            reader.feed_eof()
            with patch.object(main, "start_auto_rule_detection", return_value=True) as start, \
                    patch.object(main, "send_json") as send:
                await main.handle_web(reader, unittest.mock.Mock())
                if expected is None:
                    start.assert_not_called()
                    self.assertEqual(send.await_args.args[2], 400)
                else:
                    start.assert_called_once_with(recent_only=expected)

    async def test_startup_only_schedules_one_periodic_pass(self):
        with patch.object(main, "self_check_auto_rules") as old, \
                patch.object(main, "auto_rule_periodic_self_check", return_value={"next_in": 3600}) as daily, \
                patch.object(asyncio, "sleep", side_effect=[None, asyncio.CancelledError()]) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await main.auto_rule_self_check_task()
            old.assert_not_awaited()
            daily.assert_awaited_once()
            self.assertEqual([a.args[0] for a in sleep.await_args_list], [3, 3600])
