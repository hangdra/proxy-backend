#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出站节点流量统计的离线回归测试。

覆盖：
- 代理 / DIRECT 流量分开累计，页面总流量互不包含；
- 1 分钟时间桶：只把已经走完的分钟放进图表，当前分钟不计入折线；
- 节点最近 5 分钟均速；
- traffic_stats.json 的保存 / 加载，以及重启后接续同一个分钟桶不重复计量；
- 旧版只有节点累计的文件可以平滑迁移到代理 / 直连总流量。
"""
import datetime
from unittest.mock import patch
import json
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="proxy-console-traffic-test-")
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）


CONFIG = {
    "proxy_listen": ":19092",
    "web_listen": ":19093",
    "final_outbound": "px",
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        {"name": "px", "type": "http", "server": "127.0.0.1", "port": 1},
    ],
    "rules": [],
}


class TrafficStatsTest(unittest.TestCase):
    def setUp(self):
        self._cfg = main.C
        main.C = dict(CONFIG)
        main.TRAFFIC.clear()
        main.TRAFFIC_SERIES = {kind: main._traffic_new_series()
                               for kind in main.TRAFFIC_KINDS}
        # 12:00:10 开始，分钟桶是 12:00:00
        self.t0 = int(datetime.datetime(2026, 12, 12, 12, 0, 10).timestamp())
        self.minute = int(self.t0 // 60) * 60
        main.TRAFFIC_SINCE = float(self.t0)

    def tearDown(self):
        main.C = self._cfg
        main.TRAFFIC.clear()
        main.TRAFFIC_SERIES = {kind: main._traffic_new_series()
                               for kind in main.TRAFFIC_KINDS}

    def _add(self, name, direction, count, kind, at):
        main.add_traffic(name, direction, count, kind, at=at)

    def test_proxy_and_direct_are_separate(self):
        self._add("px", "rx", 600, "proxy", self.t0)
        self._add("px", "tx", 120, "proxy", self.t0)
        self._add("DIRECT", "rx", 1200, "direct", self.t0)
        self._add("DIRECT", "tx", 240, "direct", self.t0)

        main.traffic_tick(now=self.minute + 61)
        snap = main.traffic_snapshot(now=self.minute + 61)

        self.assertEqual(snap["proxy"]["total_rx"], 600)
        self.assertEqual(snap["proxy"]["total_tx"], 120)
        self.assertEqual(snap["direct"]["total_rx"], 1200)
        self.assertEqual(snap["direct"]["total_tx"], 240)
        self.assertEqual(snap["nodes"]["px"]["total_rx"], 600)
        self.assertEqual(snap["nodes"]["DIRECT"]["total_rx"], 1200)
        self.assertTrue(snap["nodes"]["DIRECT"]["direct"])
        # 4 条独立的 1 分钟速度：代理下载 / 代理上传 / 直连下载 / 直连上传
        self.assertEqual(len(snap["series"]), 1)
        start, pd, pu, dd, du = snap["series"][0]
        self.assertEqual(start, self.minute)
        self.assertAlmostEqual(pd, 600 / 60.0)
        self.assertAlmostEqual(pu, 120 / 60.0)
        self.assertAlmostEqual(dd, 1200 / 60.0)
        self.assertAlmostEqual(du, 240 / 60.0)

    def test_current_minute_is_not_in_chart(self):
        self._add("px", "rx", 600, "proxy", self.t0)
        snap = main.traffic_snapshot(now=self.t0 + 5)
        self.assertEqual(snap["series"], [])
        self.assertEqual(snap["proxy"]["total_rx"], 600)

        main.traffic_tick(now=self.minute + 61)
        snap2 = main.traffic_snapshot(now=self.minute + 61)
        self.assertEqual(len(snap2["series"]), 1)
        self.assertAlmostEqual(snap2["series"][0][1], 10.0)

    def test_node_recent_average_speed(self):
        self._add("px", "rx", 900, "proxy", self.t0)
        main.traffic_tick(now=self.t0 + 5)
        self._add("px", "rx", 300, "proxy", self.t0 + 10)
        main.traffic_tick(now=self.t0 + 10)

        snap = main.traffic_snapshot(now=self.t0 + 15)
        node = snap["nodes"]["px"]
        self.assertEqual(node["recent_rx_bytes"], 1200)
        self.assertAlmostEqual(node["recent_rx_bps"], 1200 / 15, places=3)
        self.assertAlmostEqual(snap["proxy"]["recent_rx_bps"], 1200 / 15, places=3)
        # 直连没流量
        self.assertEqual(snap["direct"]["recent_rx_bps"], 0.0)

    def test_series_unions_proxy_and_direct_minutes(self):
        self._add("px", "rx", 600, "proxy", self.t0)
        self._add("DIRECT", "rx", 1200, "direct", self.t0 + 60)
        main.traffic_tick(now=self.t0 + 130)
        snap = main.traffic_snapshot(now=self.t0 + 130)
        self.assertEqual(len(snap["series"]), 2)
        first, second = snap["series"]
        self.assertEqual(first[0], self.minute)
        self.assertAlmostEqual(first[1], 10.0)
        self.assertEqual(first[3], 0.0)          # 这一分钟没有直连流量
        self.assertEqual(second[0], self.minute + 60)
        self.assertEqual(second[1], 0.0)         # 这一分钟没有代理流量
        self.assertAlmostEqual(second[3], 20.0)

    def test_quota_periods_and_direction_selection(self):
        px = main.C["outbounds"][1]
        px.update({"quota_mb": 10, "quota_period": "day",
                   "quota_up": True, "quota_down": True})
        day = self.t0
        prev_day = day - 86400
        old_day = day - 10 * 86400
        main.add_traffic("px", "rx", 6 * 1024 * 1024, "proxy", at=day)
        main.add_traffic("px", "tx", 2 * 1024 * 1024, "proxy", at=day)
        main.add_traffic("px", "rx", 20 * 1024 * 1024, "proxy", at=prev_day)
        main.add_traffic("px", "rx", 30 * 1024 * 1024, "proxy", at=old_day)
        rec = main.TRAFFIC["px"]

        st = main.node_quota_status(px, now=day + 1, rec=rec)
        self.assertEqual(st["used"], 8 * 1024 * 1024)   # 今天只算 6+2
        self.assertFalse(st["exceeded"])

        px["quota_mb"] = 5
        st = main.node_quota_status(px, now=day + 1, rec=rec)
        self.assertTrue(st["exceeded"])

        px["quota_down"] = False       # 只把上传计入上限
        px["quota_up"] = True
        px["quota_mb"] = 10
        st = main.node_quota_status(px, now=day + 1, rec=rec)
        self.assertEqual(st["used"], 2 * 1024 * 1024)

        px["quota_period"] = "week"
        st = main.node_quota_status(px, now=day + 1, rec=rec)
        self.assertEqual(st["used"], 2 * 1024 * 1024)   # 今天 + 昨天，上传都计入

        px["quota_period"] = "month"
        px["quota_down"] = True
        st = main.node_quota_status(px, now=day + 1, rec=rec)
        self.assertGreaterEqual(st["used"], 28 * 1024 * 1024)  # 今天 + 昨天 + 10 天前

        px["quota_period"] = "forever"
        st = main.node_quota_status(px, now=day + 1, rec=rec)
        self.assertGreaterEqual(st["used"], 58 * 1024 * 1024)

        excluded, status = main.quota_exceeded_for(px, now=day + 1)
        self.assertTrue(excluded)
        self.assertEqual(status["period"], "forever")

    def test_nodes_without_traffic_are_included(self):
        main.C["outbounds"].append({
            "name": "idle", "type": "http", "server": "127.0.0.1", "port": 9,
            "quota_mb": 10, "quota_period": "day",
            "quota_up": True, "quota_down": True, "auto_switch": True,
        })
        snap = main.traffic_snapshot(now=self.t0)
        self.assertIn("idle", snap["nodes"])
        idle = snap["nodes"]["idle"]
        self.assertFalse(idle["has_data"])
        self.assertEqual(idle["total_rx"], 0)
        self.assertEqual(idle["quota"]["limit_mb"], 10)
        self.assertFalse(idle["quota"]["exceeded"])

    def test_quota_unlimited_returns_none(self):
        px = main.C["outbounds"][1]
        px["quota_mb"] = -1
        self.assertIsNone(main.node_quota_status(px, now=self.t0))

    def test_save_and_load_keeps_daily_usage(self):
        px = main.C["outbounds"][1]
        px.update({"quota_mb": 100, "quota_period": "month"})
        main.add_traffic("px", "rx", 1024 * 1024, "proxy", at=self.t0)
        main.save_traffic_stats()
        main.TRAFFIC.clear()
        main.TRAFFIC_SERIES = {kind: main._traffic_new_series()
                               for kind in main.TRAFFIC_KINDS}
        main.load_traffic_stats()
        rec = main.TRAFFIC["px"]
        day = main._traffic_day(self.t0)
        self.assertEqual(rec["daily"][day][0], 1024 * 1024)
        st = main.node_quota_status(px, now=self.t0 + 1, rec=rec)
        self.assertEqual(st["used"], 1024 * 1024)

    def test_save_and_load_roundtrip(self):
        self._add("px", "rx", 1234, "proxy", self.t0)
        self._add("px", "tx", 4321, "proxy", self.t0)
        self._add("DIRECT", "rx", 500, "direct", self.t0)
        main.traffic_tick(now=self.minute + 61)
        main.save_traffic_stats()

        self.assertTrue(os.path.exists(main.TRAFFIC_STATS_PATH))
        with open(main.TRAFFIC_STATS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        self.assertEqual(raw["version"], 2)
        self.assertEqual(raw["global"]["proxy"]["rx"], 1234)
        self.assertEqual(raw["global"]["direct"]["rx"], 500)

        main.TRAFFIC.clear()
        main.TRAFFIC_SERIES = {kind: main._traffic_new_series()
                               for kind in main.TRAFFIC_KINDS}
        main.TRAFFIC_SINCE = float(self.t0)
        with patch.object(main.time, "time", return_value=self.minute + 61):
            main.load_traffic_stats()
        snap = main.traffic_snapshot(now=self.minute + 61)
        self.assertEqual(snap["proxy"]["total_rx"], 1234)
        self.assertEqual(snap["proxy"]["total_tx"], 4321)
        self.assertEqual(snap["direct"]["total_rx"], 500)
        self.assertEqual(len(snap["series"]), 1)

        # 重启后仍在同一个分钟里：继续累加，不重复计算已经保存的桶
        self._add("px", "rx", 100, "proxy", self.minute + 30)
        snap2 = main.traffic_snapshot(now=self.minute + 31)
        self.assertEqual(snap2["proxy"]["total_rx"], 1334)
        self.assertEqual(len(snap2["series"]), 0)  # 当前分钟还没走完，不进图表

    def test_v1_file_migrates_totals(self):
        now = self.minute + 10
        payload = {
            "version": 1,
            "nodes": {
                "px": {"rx": 10, "tx": 1, "first_at": now - 100, "last_at": now},
                "DIRECT": {"rx": 20, "tx": 2, "first_at": now - 100, "last_at": now},
            },
        }
        with open(main.TRAFFIC_STATS_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        main.TRAFFIC.clear()
        main.TRAFFIC_SERIES = {kind: main._traffic_new_series()
                               for kind in main.TRAFFIC_KINDS}
        main.load_traffic_stats()
        snap = main.traffic_snapshot(now=now)
        self.assertEqual(snap["proxy"]["total_rx"], 10)
        self.assertEqual(snap["proxy"]["total_tx"], 1)
        self.assertEqual(snap["direct"]["total_rx"], 20)
        self.assertEqual(snap["direct"]["total_tx"], 2)
        self.assertEqual(snap["series"], [])


if __name__ == "__main__":
    unittest.main()


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self._cfg = main.C
        main.C = dict(CONFIG)
        main.C.update({"notify_email_enabled": False, "smtp_host": "",
                       "smtp_port": 587, "smtp_tls": True, "smtp_user": "",
                       "smtp_password": "", "notify_email_from": "",
                       "notify_email_to": ""})
        main.NOTIFICATIONS.clear()
        main.NOTIFY_DEDUPE.clear()

    def tearDown(self):
        main.C = self._cfg
        main.NOTIFICATIONS.clear()
        main.NOTIFY_DEDUPE.clear()

    def test_add_dedupe_mark_read_and_clear(self):
        r1 = main.add_notification("warning", "test", "测试告警", "第一条",
                                   node="px", dedupe_key="k1", cooldown=999)
        self.assertIsNotNone(r1)
        r2 = main.add_notification("warning", "test", "重复告警", "第二条",
                                    node="px", dedupe_key="k1", cooldown=999)
        self.assertIsNone(r2)
        self.assertEqual(main.unread_notification_count(), 1)
        self.assertEqual(main.notification_payload()["unread"], 1)

        self.assertTrue(main.mark_notifications_read())
        self.assertEqual(main.unread_notification_count(), 0)
        self.assertFalse(main.mark_notifications_read())

        main.clear_notifications()
        self.assertEqual(main.NOTIFICATIONS, [])
        self.assertEqual(main.notification_payload()["notifications"], [])

    def test_email_disabled_has_no_settings(self):
        self.assertIsNone(main._notification_email_settings())

    def test_validate_email_settings(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg.update({"test_target": "1.1.1.1:443", "notify_email_enabled": True,
                    "smtp_host": "", "smtp_port": 587, "smtp_tls": True,
                    "smtp_user": "", "smtp_password": "",
                    "notify_email_from": "", "notify_email_to": ""})
        self.assertIn("SMTP 服务器", main.validate_config(cfg))
        cfg["smtp_host"] = "smtp.example.com"
        self.assertIn("收件邮箱", main.validate_config(cfg))
        cfg["notify_email_to"] = "a@example.com"
        self.assertIsNone(main.validate_config(cfg))
