#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""节点分组与自动切换只限同分组的离线回归测试。"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="proxy-console-group-test-"))
sys.path.insert(0, REPO)

import main  # noqa: E402


class FakeWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    def write(self, data):
        pass

    async def drain(self):
        pass


def base_config():
    return {
        "proxy_listen": ":19090",
        "web_listen": ":19091",
        "final_outbound": "px",
        "auto_learn": True,
        "follow_default_proxy": True,
        "auto_failover": True,
        "outbounds": [
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
            {"name": "px", "type": "http", "server": "127.0.0.1", "port": 1},
            {"name": "px-same", "type": "http", "server": "127.0.0.1", "port": 2},
            {"name": "px-other", "type": "http", "server": "127.0.0.1", "port": 3, "group": 2},
        ],
        "rules": [],
        "bypass_domains": ["localhost", "127.0.0.1"],
        "test_target": "1.1.1.1:443",
        "web_username": "",
        "web_password": "",
    }


class NodeGroupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main.NODE_STATS.clear()
        main.NOTIFICATIONS.clear()
        main.NOTIFY_DEDUPE.clear()
        main.DIRECT_CONNECTIVITY.update(
            {"checked": True, "ok": True, "at": time.monotonic()})
        main.FAILOVER_STATE.update({"at_mono": -1e9, "at": 0.0, "ok": False,
                                    "from": "", "to": ""})
        with open(main.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(base_config(), f)
        main.C = main.load_config()

    def test_missing_group_defaults_to_one_and_existing_group_is_kept(self):
        cfg = base_config()
        for ob in cfg["outbounds"]:
            ob.pop("group", None)
        cfg["outbounds"][2]["group"] = 3
        with open(main.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        loaded = main.load_config()
        groups = {ob["name"]: ob["group"] for ob in loaded["outbounds"]}
        self.assertEqual(groups["px"], 1)
        self.assertEqual(groups["px-same"], 3)
        self.assertEqual(groups["px-other"], 1)

    def test_normalize_group_tolerates_bad_values(self):
        self.assertEqual(main.node_group({}), 1)
        self.assertEqual(main.node_group({"group": "4"}), 4)
        self.assertEqual(main.node_group({"group": 0}), 1)
        self.assertEqual(main.node_group({"group": True}), 1)
        self.assertEqual(main.node_group({"group": "abc"}), 1)

    def test_group_names_default_and_normalization(self):
        self.assertEqual(main.DEFAULT_CONFIG["group_names"], {})
        self.assertEqual(main.C.get("group_names"), {})
        cfg = base_config()
        cfg["group_names"] = {"1": "香港", "2": "2", "0": "非法", "x": "非法",
                              "3": "", "4": 123}
        with open(main.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        loaded = main.load_config()
        self.assertEqual(loaded["group_names"], {"1": "香港"})

    def test_validate_group_names(self):
        cfg = base_config()
        cfg["group_names"] = {"1": "香港"}
        self.assertIsNone(main.validate_config(cfg))
        cfg["group_names"] = ["bad"]
        self.assertIn("group_names", main.validate_config(cfg))
        cfg["group_names"] = {"x": "香港"}
        self.assertIn("分组名称", main.validate_config(cfg))
        cfg["group_names"] = {"1": 123}
        self.assertIn("分组名称", main.validate_config(cfg))
        cfg["group_names"] = {"1": "x" * (main.MAX_GROUP_NAME_LEN + 1)}
        self.assertIn("分组名称", main.validate_config(cfg))

    def test_validate_rejects_invalid_group(self):
        for bad in (0, -1, "2", True, 1.5):
            cfg = base_config()
            cfg["outbounds"][1]["group"] = bad
            self.assertIn("分组序号", main.validate_config(cfg))

    def test_rank_failover_only_same_group(self):
        names = [ob["name"] for ob in main.rank_failover_candidates(exclude="px")]
        self.assertEqual(names, ["px-same"])
        names = [ob["name"] for ob in main.rank_failover_candidates(exclude="px-other")]
        self.assertEqual(names, [])
        # 显式指定分组时同样按分组过滤
        names = [ob["name"] for ob in main.rank_failover_candidates(exclude="px-other", group=1)]
        self.assertEqual(sorted(names), ["px", "px-same"])

    def test_fallback_candidates_only_same_group(self):
        names = [ob["name"] for ob in main._fallback_proxy_candidates("px-other")]
        self.assertEqual(names, [])
        names = [ob["name"] for ob in main._fallback_proxy_candidates("px-same")]
        # px 是默认代理且同属第 1 组，可以被列为备用；跨组的 px-other 不行
        self.assertEqual(names, ["px"])

    def test_switch_refuses_cross_group(self):
        target = {"host": "example.com", "port": 443}
        self.assertFalse(main._switch_default_proxy("px", "px-other", target))
        self.assertEqual(main.C["final_outbound"], "px")
        self.assertTrue(main._switch_default_proxy("px", "px-same", target))
        self.assertEqual(main.C["final_outbound"], "px-same")

    async def test_custom_rule_failover_stays_in_same_group(self):
        main.C["rules"] = [{
            "id": "c1", "type": "domain-suffix", "value": "custom.test",
            "outbound": "px-same", "enabled": True, "auto": False,
        }]
        attempted = []

        async def flaky(ob, host, port):
            attempted.append(ob["name"])
            if ob["name"] == "px-same":
                raise ConnectionError("custom dead")
            return asyncio.StreamReader(), FakeWriter()

        original = main.establish
        main.establish = flaky
        try:
            r, w, ob, err = await main.open_tunnel("custom.test", 443)
        finally:
            main.establish = original
        self.assertIsNone(err)
        self.assertEqual(ob["name"], "px")
        self.assertNotIn("px-other", attempted)
        self.assertEqual(main.C["rules"][0]["outbound"], "px")
        main.C = main.load_config()
        self.assertEqual(main.select_outbound("custom.test")[0]["name"], "px")

    async def test_manual_switch_prefers_fast_peer_and_preserves_other_rules(self):
        main.C["outbounds"].append(dict(main.find_outbound("px"), name="fast"))
        main.NODE_STATS["fast"] = {"last_kbps": 1000}
        rule = dict(type="domain-suffix", value="custom.test", outbound="px-same")
        other = dict(rule, value="other.test")
        main.C["rules"] = [rule, other]
        original = main.establish

        async def flaky(ob, host, port):
            if ob["name"] == "px-same":
                raise ConnectionError("dead")
            return asyncio.StreamReader(), FakeWriter()

        main.establish = flaky
        try:
            result = await main.open_tunnel("custom.test", 443)
        finally:
            main.establish = original
        self.assertEqual(result[2]["name"], "fast")
        self.assertFalse(main._save_manual_failover(
            rule, main.find_outbound("px-same"), main.find_outbound("px")))
        self.assertEqual(rule["outbound"], "fast")
        self.assertEqual(other["outbound"], "px-same")
        self.assertEqual(main.C["final_outbound"], "px")

    async def test_custom_rule_without_same_group_peer_drops_with_error(self):
        main.C["rules"] = [{
            "id": "c1", "type": "domain-suffix", "value": "custom.test",
            "outbound": "px-other", "enabled": True, "auto": False,
        }]
        attempted = []

        async def dead(ob, host, port):
            attempted.append(ob["name"])
            raise ConnectionError("custom dead")

        original = main.establish
        main.establish = dead
        try:
            r, w, ob, err = await main.open_tunnel("custom.test", 443)
        finally:
            main.establish = original
        self.assertIsNotNone(err)
        self.assertEqual(attempted, ["px-other"])
        self.assertIn("同分组", err)
        texts = [n["title"] + " " + n["message"] for n in main.NOTIFICATIONS]
        joined = "\n".join(texts)
        self.assertIn("没有其他可用代理", joined)
        self.assertIn("第 2 组", joined)
        self.assertIn("ConnectionError", joined)
        self.assertIn("丢弃", joined)


if __name__ == "__main__":
    unittest.main()
