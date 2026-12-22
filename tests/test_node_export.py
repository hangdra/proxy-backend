#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""节点导出 / 导入回环的离线回归测试。

覆盖：
- 导出的 sing-box 出站 JSON 能被节点导入解析；
- 导回当前列表时，同一节点会被识别为重复（分享链接与出站 JSON 指纹一致）；
- Hysteria v1 节点导出后再导入，连接参数不丢失；
- DIRECT 直连节点不参与导出。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="proxy-console-export-test-"))
sys.path.insert(0, REPO)

import main  # noqa: E402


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


class NodeExportTests(unittest.TestCase):
    def setUp(self):
        self._cfg = main.C
        self._rev = main.CONFIG_REV
        self.outbounds = [
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
            {"name": "ss-node", "type": "singbox",
             "config": "ss://YWVzLTI1Ni1nY206cGFzc0AxLjIuMy40OjQ0Mw==#ss-node"},
            {"name": "vless-node", "type": "singbox",
             "config": "vless://11111111-2222-3333-4444-555555555555@1.2.3.4:443"
                       "?security=tls&sni=example.com#vless-node"},
            {"name": "http-node", "type": "http", "server": "127.0.0.1",
             "port": 8080, "username": "u", "password": "p"},
            {"name": "socks-node", "type": "socks5", "server": "10.0.0.1", "port": 1080},
            {"name": "hy-node", "type": "hysteria", "server": "5.6.7.8", "port": 443,
             "auth": "secret", "sni": "hy.example", "insecure": True,
             "obfs": "salamander", "protocol": "wechat-video", "alpn": "h3",
             "up_mbps": 10, "down_mbps": 50},
        ]
        main.C = make_config([dict(ob) for ob in self.outbounds])

    def tearDown(self):
        main.C = self._cfg
        main.CONFIG_REV = self._rev

    def export_nodes(self):
        out = []
        for ob in self.outbounds:
            try:
                out.append(main.node_to_export_outbound(ob))
            except ValueError:
                pass
        return out

    def test_direct_is_not_exported(self):
        with self.assertRaises(ValueError):
            main.node_to_export_outbound(self.outbounds[0])

    def test_exported_json_is_accepted_by_import(self):
        text = json.dumps(self.export_nodes(), ensure_ascii=False, indent=2)
        result = asyncio.run(main.parse_node_import(text))
        self.assertEqual(result["count"], 5)
        self.assertEqual(result["duplicates"], 5)
        self.assertEqual(result["errors"], [])
        for item in result["nodes"]:
            self.assertTrue(item["duplicate"])

    def test_exported_json_can_be_imported_into_empty_list(self):
        main.C = make_config([
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        ])
        text = json.dumps(self.export_nodes(), ensure_ascii=False, indent=2)
        result = asyncio.run(main.parse_node_import(text))
        self.assertEqual(result["count"], 5)
        self.assertEqual(result["duplicates"], 0)
        self.assertEqual(result["errors"], [])

        # 导入后的节点再次走导出 / 导入回环，仍然能被判定为重复
        imported = [dict(item["node"]) for item in result["nodes"]]
        main.C = make_config([
            {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        ] + imported)
        again = asyncio.run(main.parse_node_import(text))
        self.assertEqual(again["count"], 5)
        self.assertEqual(again["duplicates"], 5)

    def test_hysteria_fields_survive_roundtrip(self):
        out = main.node_to_export_outbound(self.outbounds[-1])
        self.assertEqual(out["tag"], "hy-node")
        node = main._node_from_outbound_json(out)
        self.assertEqual(node["type"], "hysteria")
        for key in ("server", "port", "auth", "sni", "insecure", "obfs",
                    "protocol", "alpn", "up_mbps", "down_mbps"):
            original = self.outbounds[-1][key]
            self.assertEqual(node[key], original, key)

    def test_share_link_and_outbound_json_share_fingerprint(self):
        node = dict(self.outbounds[1])
        out = main.node_to_export_outbound(node)
        json_node = main._node_from_outbound_json(out)
        json_node["name"] = node["name"]
        self.assertEqual(main.node_content_fingerprint(node),
                         main.node_content_fingerprint(json_node))


if __name__ == "__main__":
    unittest.main()
