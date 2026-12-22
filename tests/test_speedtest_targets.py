#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「测试延迟」多目标的回归测试（完全离线，不访问真实网络）。

覆盖：
- test_target 里每行一个目标时，每个目标都会得到结果；
- 只有第一个 HTTP(S) 目标做真实下载测速，其余目标只做连通性探测；
- 卡片展示用的 latency_ms / status 来自第一个目标；
- 任一目标失败时整体 ok 为 false，但每个目标的结果仍然保留。
"""
import asyncio
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="proxy-console-speedtest-test-")
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）

BASE_CONFIG = {
    "proxy_listen": ":19082",
    "web_listen": ":19083",
    "final_outbound": "px",
    "auto_learn": False,
    "follow_default_proxy": True,
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        {"name": "px", "type": "http", "server": "127.0.0.1", "port": 1},
    ],
    "rules": [],
}


class SpeedTestTargetsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._cfg = dict(main.C)
        self._stats = dict(main.NODE_STATS)
        main.C.clear()
        main.C.update({**BASE_CONFIG,
                       "test_target": "https://a.test/\nb.test:8443"})
        main.NODE_STATS.clear()
        self.speed_calls = []
        self.tcp_calls = []

        async def fake_speed(ob, target, *args, **kwargs):
            self.speed_calls.append(target["host"])
            return {"ok": True, "status": 200, "latency_ms": 42,
                    "bytes": 2048, "seconds": 0.1, "kbps": 20480.0, "error": ""}

        async def fake_connect(ob, target, managed):
            self.tcp_calls.append(target["host"])
            return {"target": target["host"], "ok": True,
                    "latency_ms": 11,
                    "http_status": None}

        self._orig_speed = main._speed_probe
        self._orig_connect = main._test_one_target
        main._speed_probe = fake_speed
        main._test_one_target = fake_connect

    def tearDown(self):
        main._speed_probe = self._orig_speed
        main._test_one_target = self._orig_connect
        main.C.clear()
        main.C.update(self._cfg)
        main.NODE_STATS.clear()
        main.NODE_STATS.update(self._stats)

    async def test_every_target_is_probed(self):
        out = await main.run_speed_test(["px"])
        item = out["results"][0]

        self.assertEqual(out["targets"], ["https://a.test/", "b.test:8443"])
        self.assertEqual(len(item["targets"]), 2)
        self.assertEqual([t["target"] for t in item["targets"]],
                         ["https://a.test/", "b.test:8443"])
        # 只有第一个 HTTP(S) 目标走真实下载测速
        self.assertEqual(self.speed_calls, ["a.test"])
        self.assertEqual(self.tcp_calls, ["b.test"])
        self.assertEqual(item["targets"][0]["latency_ms"], 42)
        self.assertEqual(item["targets"][0]["status"], 200)
        self.assertEqual(item["targets"][1]["latency_ms"], 11)
        self.assertIsNone(item["targets"][1]["status"])
        self.assertIsNone(item["targets"][1]["scheme"])
        # 卡片直接显示第一个目标
        self.assertEqual(item["latency_ms"], 42)
        self.assertEqual(item["status"], 200)
        self.assertTrue(item["ok"])
        self.assertEqual(item["kbps"], 20480.0)

    async def test_tcp_selection_skips_unchecked_download(self):
        out = await main.run_speed_test(["px"], ["b.test:8443"])
        self.assertEqual(out["targets"], ["b.test:8443"])
        self.assertEqual(self.tcp_calls, ["b.test"])
        self.assertEqual(self.speed_calls, [])
        self.assertEqual(out["results"][0]["latency_ms"], 11)
        self.assertEqual(len(main.speed_target_lines()), 2)

    async def test_selected_http_becomes_download_target(self):
        main.C["test_target"] += "\nhttps://c.test/"
        out = await main.run_speed_test(["px"], ["https://c.test/"])
        self.assertEqual(out["target"], "https://c.test/")
        self.assertEqual(self.speed_calls, ["c.test"])
        self.assertEqual(self.tcp_calls, [])

    async def test_invalid_selection_does_not_probe(self):
        for targets in ([], ["https://unknown.test/"]):
            out = await main.run_speed_test(["px"], targets)
            self.assertFalse(out["ok"])
        self.assertFalse(self.speed_calls or self.tcp_calls)

    async def test_disconnect_cancels_probe_without_history(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def hanging_probe(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        main._speed_probe = hanging_probe
        reader = asyncio.StreamReader()
        task = asyncio.create_task(main.speed_test_until_disconnect(
            reader, ["px"], ["https://a.test/"]))
        await asyncio.wait_for(started.wait(), 1)
        reader.feed_eof()
        self.assertIsNone(await asyncio.wait_for(task, 1))
        self.assertTrue(cancelled.is_set())
        self.assertFalse(main.NODE_STATS)

    async def test_failed_target_keeps_other_results(self):
        async def fake_connect(ob, target, managed):
            return {"target": target["host"], "ok": False,
                    "latency_ms": 6000, "error": "连接超时"}

        main._test_one_target = fake_connect
        item = (await main.run_speed_test(["px"]))["results"][0]

        self.assertFalse(item["ok"])
        self.assertEqual(len(item["targets"]), 2)
        self.assertTrue(item["targets"][0]["ok"])
        self.assertFalse(item["targets"][1]["ok"])
        self.assertEqual(item["latency_ms"], 42)
        self.assertIn("连接超时", item["error"])


if __name__ == "__main__":
    unittest.main()
