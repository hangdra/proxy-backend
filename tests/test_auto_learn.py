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
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.TemporaryDirectory(prefix="proxy-console-test-")
os.environ["DATA_DIR"] = _TMP.name
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）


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


class AutoLearnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with open(os.path.join(_TMP.name, "config.json"), "w", encoding="utf-8") as f:
            json.dump(BASE_CONFIG, f)
        main.C = main.load_config()
        main.AUTO_DIRECT_VERIFIED.clear()
        main.NODE_STATS.clear()
        main.FAILOVER_TASK = None
        main.FAILOVER_STATE.update({"at_mono": -1e9, "at": 0.0, "ok": False,
                                    "from": "", "to": ""})
        self.connects = []

        async def fake_establish(ob, host, port):
            self.connects.append((ob["name"], host, port))
            return asyncio.StreamReader(), FakeWriter()

        main.establish = fake_establish

    def rules_for(self, host):
        return [r for r in main.C["rules"] if r.get("value") == host]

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

    async def test_old_bad_direct_rule_is_demoted_on_use(self):
        rule = auto_direct_rule("bad.test")
        main.C["rules"] = [rule]

        async def tls_reset(ob, target, timeout=5.0):
            return False

        main._direct_tls_ok = tls_reset
        r, w, ob, err = await main.open_tunnel("bad.test", 443)
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["outbound"], "PROXY")
        self.assertIn("降级", rule["remark"])
        self.assertEqual(main.auto_rule_count("direct"), 0)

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

    def test_load_normalizes_legacy_proxy_names(self):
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
        self.assertEqual(outs["r-proxy"], "PROXY")
        self.assertEqual(outs["r-direct-node"], "direct-lan")  # 指定直连节点保持原样
        self.assertEqual(outs["r-alias"], "PROXY")
        self.assertEqual(outs["r-dangling"], "PROXY")          # 跟随模式下解析结果就是默认出口

        # 归一化结果必须立即落盘，否则运行中的进程下次保存又会写回具名节点
        self.assertEqual(self.read_rules()["r-proxy"], "PROXY")
        self.assertEqual(self.read_rules()["r-dangling"], "PROXY")

    def test_load_keeps_node_names_when_follow_disabled(self):
        cfg = json.loads(json.dumps(BASE_CONFIG))
        cfg["follow_default_proxy"] = False
        cfg["rules"] = [{"id": "r", "type": "domain-suffix", "value": "a.test",
                         "outbound": "px-b", "enabled": True}]
        self.write_config(cfg)

        loaded = main.load_config()
        self.assertEqual(loaded["rules"][0]["outbound"], "px-b")
        self.assertEqual(self.read_rules()["r"], "px-b")

    def test_validate_tolerates_dangling_name_only_when_following(self):
        cfg = json.loads(json.dumps(BASE_CONFIG))
        cfg["rules"] = [{"id": "r", "type": "domain-suffix", "value": "a.test",
                         "outbound": "gone-node", "enabled": True}]
        self.assertIsNone(main.validate_config(cfg))

        cfg["follow_default_proxy"] = False
        self.assertIn("指向了不存在的节点", main.validate_config(cfg))


if __name__ == "__main__":
    unittest.main(verbosity=2)
