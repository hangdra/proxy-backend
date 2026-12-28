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
from unittest.mock import patch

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
        self.enterContext(patch.object(main, "_HEALTH", {}))
        self.enterContext(patch.object(main, "_FAILED_OUTBOUNDS", {}))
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

    def action_fixture(self, mode="sync"):
        main._ACTION_TARGETS.clear()
        rules = [dict(id=str(i), type="domain", value=f"{i}.example", outbound="px",
                      action_mode=mode, action_group="g", action_name="办公", enabled=True)
                 for i in range(8)]
        main.C["rules"] = rules
        main.C["outbounds"].append(dict(main.find_outbound("px"), name="backup"))
        main.bump_config_rev()
        return rules

    async def test_action_sync_checks_every_member_before_commit(self):
        rules = self.action_fixture()
        seen = []
        async def connect(ob, host, port):
            seen.append((ob["name"], host))
            if ob["name"] == "px" or (ob["name"] == "px-same" and host == "7.example"):
                raise ConnectionError()
            return None, FakeWriter()
        with patch.object(main, "establish", connect):
            result = await main.open_tunnel("0.example", 443)
        self.assertEqual(result[2]["name"], "backup")
        self.assertEqual({r["outbound"] for r in main.load_config()["rules"]}, {"backup"})
        self.assertTrue(all(("backup", r["value"]) in seen for r in rules))
        self.assertEqual([n["category"] for n in main.NOTIFICATIONS], ["action_switch"])

    async def test_action_split_four_and_four(self):
        main.C["failover_cooldown_minutes"] = 1
        rules = self.action_fixture()
        async def connect(ob, host, port):
            if ob["name"] != ("px-same" if int(host[0]) < 4 else "backup"):
                raise ConnectionError()
            return None, FakeWriter()
        with patch.object(main, "establish", connect):
            self.assertIsNone((await main.open_tunnel("0.example", 443))[3])
            # backup failed on the first request. No immediate reuse for another domain.
            self.assertIsNotNone((await main.open_tunnel("7.example", 443))[3])
            with patch.object(main.time, "time", return_value=time.time() + 61):
                self.assertIsNone((await main.open_tunnel("7.example", 443))[3])
        self.assertEqual({r["outbound"] for r in rules}, {"px"})
        main.load_notifications()
        self.assertEqual([n["level"] for n in main.NOTIFICATIONS], ["error"])

    async def test_action_idle_recent_then_reunite(self):
        rules = self.action_fixture("idle")
        async def connect(ob, host, port):
            if ob["name"] == "px" and host == "0.example":
                raise ConnectionError()
            return None, FakeWriter()
        with patch.object(main, "establish", connect):
            await main.open_tunnel("0.example", 443)
            self.assertEqual([r["outbound"] for r in rules], ["px-same"] + ["px"]*7)
            with patch.object(main, "_action_probe") as probe:
                await main.check_idle_actions()
                probe.assert_not_called()
            self.assertGreater(main.load_config()["rules"][0]["last_traffic_at"], time.time()-60)
            rules[0]["last_traffic_at"] = time.time() - 8*3600
            await main.check_idle_actions()
        self.assertEqual({r["outbound"] for r in rules}, {"px-same"})

    async def test_action_idle_no_common_or_new_request(self):
        rules = self.action_fixture("idle")
        rules[0]["outbound"] = "px-same"
        with patch.object(main, "_action_probe", return_value=False) as probe:
            await main.check_idle_actions()
            self.assertEqual({c.args[0]["name"] for c in probe.call_args_list}, {"px", "px-same"})
        async def interrupt(*args):
            rules[-1]["last_traffic_at"] = time.time()
            return True
        with patch.object(main, "_action_probe", interrupt):
            await main.check_idle_actions()
        self.assertEqual([r["outbound"] for r in rules], ["px-same"] + ["px"]*7)
        self.assertFalse(main.NOTIFICATIONS)

    async def test_action_save_failure_rolls_back(self):
        rules = self.action_fixture("idle")
        rules[0]["outbound"] = "px-same"
        with patch.object(main, "_action_probe", return_value=True), patch.object(main, "save_config", side_effect=OSError):
            await main.check_idle_actions()
        self.assertEqual([r["outbound"] for r in rules], ["px-same"] + ["px"]*7)
        self.assertEqual(main.NOTIFICATIONS[-1]["level"], "error")

    async def test_action_stale_probe_cannot_replace_user_edit(self):
        rules = self.action_fixture()
        async def edit(*args):
            rules[0]["outbound"] = "backup"
            main.bump_config_rev()
            return True
        with patch.object(main, "_action_probe", edit), patch.object(
                main, "_connect_candidate", return_value=(None, FakeWriter())):
            await main._run_action(rules, main.find_outbound("px"), ("0.example", 443))
        self.assertEqual([r["outbound"] for r in rules], ["backup"] + ["px"]*7)
        self.assertFalse(main.NOTIFICATIONS)

    async def test_action_parallel_failure_only_one_commit(self):
        rules = self.action_fixture()
        async def connect(ob, host, port):
            if ob["name"] == "px":
                raise ConnectionError()
            await asyncio.sleep(0)
            return None, FakeWriter()
        with patch.object(main, "establish", connect), patch.object(main, "save_config") as save:
            results = await asyncio.gather(*(main.open_tunnel(r["value"], 443) for r in rules))
        self.assertTrue(all(result[3] is None for result in results))
        save.assert_called_once()
        self.assertEqual({r["outbound"] for r in rules}, {"px-same"})
        self.assertEqual(len(main.NOTIFICATIONS), 1)

    def test_action_validation(self):
        rules = self.action_fixture()
        self.assertIsNone(main.validate_config(main.C))
        for value in (0, -1, True, 1.5, "60"):
            self.assertIsNotNone(main.validate_config(dict(main.C, action_idle_minutes=value)))
            for key in main.FAILOVER_SETTINGS:
                self.assertIsNotNone(main.validate_config({**main.C, key: value}))
        rules[0]["action_mode"] = "idle"
        self.assertIsNotNone(main.validate_config(main.C))
        rules[0].update(action_mode="sync", outbound="DIRECT")
        self.assertIsNotNone(main.validate_config(main.C))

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
