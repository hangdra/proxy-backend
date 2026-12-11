#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""默认代理故障自动切换开关的回归测试（完全离线，不访问真实网络）。

覆盖：
- 旧配置缺少 auto_failover 时默认开启；
- 显式关闭会被 load_config 保留；
- 关闭后不再调度探测任务，也不会改写 final_outbound；
- 探测进行中关闭开关时，切换前会放弃；
- 配置校验只接受布尔值。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.TemporaryDirectory(prefix="proxy-console-failover-test-")
os.environ["DATA_DIR"] = _TMP.name
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）

# 与 test_auto_learn 共用 main.DATA_DIR，避免两个测试模块各用一份临时目录。
CONFIG_PATH = os.path.join(main.DATA_DIR, "config.json")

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
    ],
    "rules": [],
    "bypass_domains": ["localhost", "127.0.0.1"],
    "test_target": "1.1.1.1:443",
    "web_username": "",
    "web_password": "",
}


class FailoverToggleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(BASE_CONFIG, f)
        main.C = main.load_config()
        main.FAILOVER_TASK = None
        main.FAILOVER_STATE.update({"at_mono": -1e9, "at": 0.0, "ok": False,
                                    "from": "", "to": ""})

    def test_missing_field_defaults_to_enabled(self):
        self.assertIs(main.DEFAULT_CONFIG["auto_failover"], True)
        self.assertIs(main.C["auto_failover"], True)

    def test_explicit_false_is_preserved(self):
        cfg = dict(BASE_CONFIG, auto_failover=False)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        self.assertIs(main.load_config()["auto_failover"], False)

    def test_validate_rejects_non_boolean(self):
        cfg = json.loads(json.dumps(main.DEFAULT_CONFIG))
        cfg["auto_failover"] = 1
        self.assertEqual(main.validate_config(cfg), "auto_failover 必须是布尔值")

    async def test_disabled_does_not_schedule_probe_task(self):
        main.C["auto_failover"] = False
        main.schedule_default_proxy_failover(
            {"name": "px"}, "example.com", 443, OSError("boom"))
        self.assertIsNone(main.FAILOVER_TASK)

    async def test_enabled_schedules_probe_task(self):
        started = asyncio.Event()

        async def fake_failover(*args, **kwargs):
            started.set()

        original = main._failover_default_proxy
        main._failover_default_proxy = fake_failover
        try:
            main.schedule_default_proxy_failover(
                {"name": "px"}, "example.com", 443, OSError("boom"))
            task = main.FAILOVER_TASK
            self.assertIsNotNone(task)
            await asyncio.wait_for(started.wait(), 1)
            await task
        finally:
            main._failover_default_proxy = original
            main.FAILOVER_TASK = None

    async def test_inflight_failover_stops_when_disabled(self):
        main.C["auto_failover"] = False
        probed = []

        async def fake_probe(*args, **kwargs):
            probed.append(1)
            return False, {"ok": False}

        original = main._quick_probe_outbound
        main._quick_probe_outbound = fake_probe
        try:
            await main._failover_default_proxy(
                "px", "example.com", 443, "boom")
        finally:
            main._quick_probe_outbound = original
        self.assertEqual(probed, [])
        self.assertEqual(main.C["final_outbound"], "px")

    def test_switch_refused_when_disabled(self):
        main.C["auto_failover"] = False
        ok = main._switch_default_proxy(
            "px", "px-b", {"host": "example.com", "port": 443})
        self.assertFalse(ok)
        self.assertEqual(main.C["final_outbound"], "px")


if __name__ == "__main__":
    unittest.main()
