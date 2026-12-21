#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""节点国家 / 地区定位与自动补全的回归测试（离线，不访问真实网络）。

覆盖：
- 旧节点缺字段时 normalize_node_location 补齐四个字段（DIRECT 记为 本地 / 直连）；
- 按中文国家名反推国家代码；
- 从 sing-box 分享链接里取出服务器主机名；
- apply_node_location 默认只补空字段，不覆盖用户手填内容；
- 自动定位任务为缺少国家 / 地区的节点回填并持久化，已有的国家不会被覆盖；
- validate_config 校验位置字段类型。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="proxy-console-geo-test-"))
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）

CONFIG_PATH = os.path.join(main.DATA_DIR, "config.json")


def make_config(outbounds):
    return {
        "proxy_listen": ":19092",
        "web_listen": ":19093",
        "final_outbound": "px",
        "auto_learn": False,
        "follow_default_proxy": True,
        "outbounds": outbounds,
        "rules": [],
        "bypass_domains": list(main.DEFAULT_BYPASS_DOMAINS),
        "test_target": main.DEFAULT_TEST_TARGET,
        "web_username": "",
        "web_password": "",
    }


class NodeLocationTests(unittest.TestCase):
    def setUp(self):
        self._cfg = main.C
        self._rev = main.CONFIG_REV
        main.C = make_config([
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
            {"name": "px", "type": "http", "server": "8.8.8.8", "port": 8080},
        ])
        for ob in main.C["outbounds"]:
            main.normalize_node_quota(ob)
            main.normalize_node_location(ob)

    def tearDown(self):
        main.C = self._cfg
        main.CONFIG_REV = self._rev

    def test_normalize_adds_fields_and_infers_country_code(self):
        ob = {"name": "us", "type": "http", "server": "1.2.3.4", "port": 80,
              "country": "美国"}
        main.normalize_node_location(ob)
        self.assertEqual(ob["country"], "美国")
        self.assertEqual(ob["country_code"], "US")
        self.assertEqual(ob["region"], "")
        self.assertEqual(ob["city"], "")
        self.assertFalse(main.node_location_complete(ob))

    def test_direct_gets_local_defaults(self):
        direct = main.C["outbounds"][0]
        self.assertEqual(direct["country"], "本地")
        self.assertEqual(direct["region"], "直连")
        self.assertEqual(direct["country_code"], "")
        self.assertTrue(main.node_location_complete(direct))

    def test_country_code_uppercased(self):
        ob = {"name": "n", "type": "socks5", "server": "1.1.1.1", "port": 1080,
              "country": "日本", "country_code": "jp", "region": "Tokyo"}
        main.normalize_node_location(ob)
        self.assertEqual(ob["country_code"], "JP")
        self.assertTrue(main.node_location_complete(ob))

    def test_region_name_mapping(self):
        self.assertEqual(main._zh_region_name("US", "CA", "California"), "加利福尼亚州")
        self.assertEqual(main._zh_region_name("JP", "Tokyo", "Tokyo"), "Tokyo")
        self.assertEqual(main._zh_country_name("US", "United States"), "美国")
        self.assertEqual(main._zh_country_name("ZZ", "Nowhere"), "Nowhere")

    def test_singbox_host_from_share_link(self):
        # ss://base64(method:password)@host:port#name
        import base64
        cred = base64.b64encode(b"aes-256-gcm:secret").decode()
        link = f"ss://{cred}@203.0.113.9:19999#demo"
        ob = {"name": "sb", "type": "singbox", "config": link}
        self.assertEqual(main.node_location_host(ob), "203.0.113.9")
        self.assertEqual(main.node_location_host({"type": "http", "server": "h.example"}), "h.example")
        self.assertEqual(main.node_location_host({"type": "direct"}), "")

    def test_apply_location_only_fills_empty(self):
        ob = {"name": "n", "type": "http", "server": "1.1.1.1",
              "country": "自己填的国家", "country_code": "", "region": "", "city": ""}
        geo = {"country": "美国", "country_code": "US", "region": "加利福尼亚州", "city": "San Jose"}
        self.assertTrue(main.apply_node_location(ob, geo))
        self.assertEqual(ob["country"], "自己填的国家")
        self.assertEqual(ob["country_code"], "US")
        self.assertEqual(ob["region"], "加利福尼亚州")
        self.assertEqual(ob["city"], "San Jose")
        # 已填满的字段不再变化
        self.assertFalse(main.apply_node_location(ob, {
            "country": "日本", "country_code": "JP", "region": "Tokyo", "city": "Tokyo"
        }))
        self.assertTrue(main.apply_node_location(ob, {
            "country": "日本", "country_code": "JP", "region": "Tokyo", "city": "Tokyo"
        }, overwrite=True))
        self.assertEqual(ob["country"], "日本")

    def test_geolocate_ip_maps_provider_response(self):
        data = {"success": True, "country": "United States", "country_code": "US",
                "region": "California", "region_code": "CA", "city": "San Jose"}
        with mock.patch.object(main, "_geo_http_json", return_value=data):
            geo = main._geolocate_ip("8.8.8.8")
        self.assertEqual(geo, {"country": "美国", "country_code": "US",
                               "region": "加利福尼亚州", "city": "San Jose"})

    def test_geolocate_ip_falls_back_to_ipapi(self):
        calls = []

        def fake(url):
            calls.append(url)
            if "ipwho.is" in url:
                raise OSError("blocked")
            return {"country_code": "US", "country_name": "United States",
                    "region": "California", "region_code": "CA", "city": "San Jose"}

        with mock.patch.object(main, "_geo_http_json", side_effect=fake):
            geo = main._geolocate_ip("8.8.8.8")
        self.assertEqual(geo["country"], "美国")
        self.assertEqual(len(calls), 2)

    def test_lookup_host_location_resolves_and_caches(self):
        main.GEO_CACHE.clear()
        first = {"country": "美国", "country_code": "US", "region": "加利福尼亚州", "city": "San Jose"}
        with mock.patch.object(main, "_resolve_host_ips", return_value=["8.8.8.8"]), \
                mock.patch.object(main, "_geolocate_ip", return_value=first) as geo:
            a = main.lookup_host_location("example.test")
            b = main.lookup_host_location("example.test")
        self.assertEqual(a["host"], "example.test")
        self.assertEqual(a["country"], "美国")
        self.assertIs(a, b)
        self.assertEqual(geo.call_count, 1)

    def test_validate_config_checks_location_types(self):
        cfg = make_config([
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
            {"name": "px", "type": "http", "server": "1.2.3.4", "port": 8080,
             "country": ["美国"], "region": "加州"},
        ])
        self.assertIn("必须是字符串", main.validate_config(cfg) or "")
        cfg["outbounds"][1]["country"] = "美国"
        self.assertIsNone(main.validate_config(cfg))


class NodeLocationRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._cfg = main.C
        self._rev = main.CONFIG_REV
        main.C = make_config([
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
            {"name": "px", "type": "http", "server": "8.8.8.8", "port": 8080,
             "country": "", "country_code": "", "region": "", "city": ""},
            {"name": "filled", "type": "socks5", "server": "1.1.1.1", "port": 1080,
             "country": "日本", "country_code": "JP", "region": "Tokyo", "city": "Tokyo"},
        ])
        for ob in main.C["outbounds"]:
            main.normalize_node_quota(ob)
            main.normalize_node_location(ob)

    def tearDown(self):
        main.C = self._cfg
        main.CONFIG_REV = self._rev
        main.GEO_CACHE.clear()

    async def test_refresh_fills_missing_fields_and_persists(self):
        geo = {"country": "美国", "country_code": "US",
               "region": "加利福尼亚州", "city": "San Jose"}
        with mock.patch.object(main, "lookup_host_location", return_value=geo) as look:
            changed = await main._refresh_node_locations()
        self.assertEqual(changed, 1)
        self.assertEqual(look.call_count, 1)
        px = main.C["outbounds"][1]
        self.assertEqual((px["country"], px["country_code"], px["region"], px["city"]),
                         ("美国", "US", "加利福尼亚州", "San Jose"))
        self.assertEqual(main.C["outbounds"][2]["country"], "日本")
        with open(CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["outbounds"][1]["country"], "美国")

    async def test_refresh_is_noop_when_all_complete(self):
        for ob in main.C["outbounds"][1:]:
            ob["country"], ob["region"] = "美国", "加利福尼亚州"
        with mock.patch.object(main, "lookup_host_location") as look:
            changed = await main._refresh_node_locations()
        self.assertEqual(changed, 0)
        self.assertEqual(look.call_count, 0)

    async def test_refresh_does_not_overwrite_manual(self):
        px = main.C["outbounds"][1]
        px["country"] = "加拿大"
        geo = {"country": "美国", "country_code": "US",
               "region": "加利福尼亚州", "city": "San Jose"}
        with mock.patch.object(main, "lookup_host_location", return_value=geo):
            await main._refresh_node_locations()
        self.assertEqual(px["country"], "加拿大")       # 手填的国家保留
        self.assertEqual(px["region"], "加利福尼亚州")   # 空白的州补上
        self.assertEqual(px["country_code"], "US")

    async def test_geolocate_hosts_async_shapes_results(self):
        geo = {"country": "美国", "country_code": "US",
               "region": "加利福尼亚州", "city": "San Jose",
               "host": "8.8.8.8"}
        with mock.patch.object(main, "lookup_host_location", return_value=geo):
            results = await main._geolocate_hosts_async(["8.8.8.8", ""])
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[0]["country"], "美国")
        self.assertFalse(results[1]["ok"])


if __name__ == "__main__":
    unittest.main()
