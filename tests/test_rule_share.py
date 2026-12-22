#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享分流规则接口的回归测试（完全离线，不访问真实网络）。

覆盖：
- 只返回 direct / proxy 两部分，绕过列表归入 direct；
- 停用规则不共享，同一匹配项不会同时出现在两部分；
- 密码可以从 query / Bearer / X-Share-Token 传入；
- 带密码的接口不受控制台 Basic 认证影响；
- If-None-Match 命中时返回 304。
"""
import json
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.TemporaryDirectory(prefix="proxy-console-share-test-")
os.environ["DATA_DIR"] = _TMP.name
sys.path.insert(0, REPO)

import main  # noqa: E402  （必须先设置 DATA_DIR，再导入）

# 与其他测试模块共用 main.DATA_DIR，避免各用一份临时目录。
CONFIG_PATH = os.path.join(main.DATA_DIR, "config.json")

TOKEN = "share-secret-0123456789"

BASE_CONFIG = {
    "proxy_listen": ":19080",
    "web_listen": ":19081",
    "final_outbound": "px",
    "auto_learn": True,
    "follow_default_proxy": True,
    "auto_failover": True,
    "rule_share_enabled": True,
    "rule_share_token": TOKEN,
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0},
        {"name": "px", "type": "http", "server": "127.0.0.1", "port": 1},
    ],
    "rules": [
        {"id": "r1", "type": "domain-suffix", "value": "example.com",
         "outbound": "PROXY", "enabled": True},
        {"id": "r2", "type": "domain", "value": "direct.test",
         "outbound": "DIRECT", "enabled": True},
        {"id": "r3", "type": "ip-cidr", "value": "8.8.8.0/24",
         "outbound": "PROXY", "enabled": True},
        {"id": "r4", "type": "domain-keyword", "value": "ads",
         "outbound": "DIRECT", "enabled": True},
        {"id": "r5", "type": "domain-suffix", "value": "disabled.test",
         "outbound": "PROXY", "enabled": False},
    ],
    # example.com 同时出现在绕过列表与代理规则里，直连优先且只保留一条。
    "bypass_domains": ["localhost", "127.0.0.1", "10.0.0.0/8", "example.com"],
    "test_target": "1.1.1.1:443",
    "web_username": "",
    "web_password": "",
}


class FakeReader:
    def __init__(self, data):
        self.data = data

    async def readuntil(self, separator):
        idx = self.data.index(separator) + len(separator)
        chunk, self.data = self.data[:idx], self.data[idx:]
        return chunk

    async def readexactly(self, n):
        chunk, self.data = self.data[:n], self.data[n:]
        return chunk


class FakeWriter:
    def __init__(self, peer="127.0.0.1"):
        self.data = b""
        self.closed = False
        self.peer = peer

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    def get_extra_info(self, name):
        if name == "peername":
            return (self.peer, 12345)
        return None


def http_request(path, method="GET", headers=None):
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1"]
    for key, value in (headers or {}).items():
        lines.append(f"{key}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def parse_response(raw):
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    return status, headers, body


class RuleShareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(BASE_CONFIG, f)
        main.C = main.load_config()
        main.CONFIG_REV = 7
        main.CLIENT_EVENTS.clear()
        main.SHARE_FAILS.clear()
        main.CLIENT_DIRECT_FAILURES.clear()

    async def request(self, path, method="GET", headers=None, peer="127.0.0.1"):
        writer = FakeWriter(peer=peer)
        reader = FakeReader(http_request(path, method, headers))
        await main.handle_web(reader, writer)
        return parse_response(writer.data)

    async def test_v2_events_idempotent_and_policy_ordered(self):
        rule = dict(id="stable", type="domain", value="stable.test", outbound="DIRECT",
                    auto=True, kind="direct", success_count=1000)
        main.C["rules"].append(rule)
        headers = {"X-Share-Token": TOKEN, "X-Client-Proxy-Hosts": "stable.test"}
        for event in ["a", "a", "b"]:
            headers["X-Client-Event-Ids"] = event
            status, _, _ = await self.request("/api/client/events", "POST", headers)
            self.assertEqual(status, 200)
        self.assertEqual(rule["fail_count"], 2)
        _, _, body = await self.request("/api/rule-share", headers={
            "X-Rule-Version": "2", "X-Share-Token": TOKEN})
        policy = json.loads(body)["policy"]
        self.assertTrue(policy[0]["direct"])
        self.assertNotIn("stable.test", [r["value"] for r in policy])

    async def test_events_learn_only_recent_forced_connections(self):
        main.FORCED_SUCCESSES["new.example"] = main.time.monotonic() + 60
        status, _, _ = await self.request("/api/client/events", "POST", {
            "X-Share-Token": TOKEN, "X-Client-Proxy-Hosts": "new.example,other.example",
            "X-Client-Event-Ids": "a,b"})
        self.assertEqual(status, 200)
        self.assertEqual(main.select_outbound("new.example")[0]["name"], "px")
        self.assertEqual(main.select_outbound("other.example")[1]["reason"], "fallback")

    async def test_status_requires_token_and_returns_only_requested_host(self):
        main.RECENT_ROUTES.record("route.test", {"name":"actual", "type":"http", "password":"hidden"}, {}, True)
        path = "/api/client/status"
        self.assertEqual((await self.request(path))[0], 401)
        headers = {"X-Share-Token":TOKEN}
        _, _, body = await self.request(path, headers=headers)
        self.assertIsNone(json.loads(body)["recent"])
        headers["X-Route-Host"] = "route.test"
        _, _, body = await self.request(path, headers=headers)
        self.assertNotIn(b"hidden", body)
        self.assertEqual(json.loads(body)["recent"]["node"], "actual")

    async def test_encoded_share_password(self):
        main.C["rule_share_token"] = "中文 123"
        status, _, _ = await self.request("/api/client/status", headers={
            "X-Share-Token-Encoded":main.quote("中文 123")})
        self.assertEqual(status, 200)

    def test_counter_snapshot_survives_restart(self):
        rule = main.build_learned_rule("persist.test", "DIRECT", "direct")
        rule["success_count"] = 9
        main.C["rules"].append(rule)
        main.save_config(main.C)
        with open(main.CONFIG_PATH, encoding="utf-8") as file:
            self.assertNotIn("success_count", json.load(file)["rules"][-1])
        loaded = main.load_config()
        self.assertEqual(loaded["rules"][-1]["success_count"], 9)

    async def test_stale_save_rejected(self):
        _, _, original = await self.request("/api/config")
        main.C["auto_learn"] = False
        writer = FakeWriter()
        reader = FakeReader(http_request("/api/config", "PUT", {"Content-Length": len(original)}) + original)
        await main.handle_web(reader, writer)
        self.assertEqual(parse_response(writer.data)[0], 409)
        self.assertFalse(main.C["auto_learn"])

    def test_payload_contains_only_proxy_rules(self):
        payload = main.build_rule_share_payload()
        self.assertEqual(set(payload), {"direct", "proxy"})

        proxy = {(i["type"], i["value"]) for i in payload["proxy"]}
        # 扩展只同步代理规则：直连、绕过列表、停用规则都不下发
        self.assertEqual(payload["direct"], [])
        self.assertEqual(proxy, {
            ("domain-suffix", "example.com"),
            ("ip-cidr", "8.8.8.0/24"),
        })
        self.assertNotIn(("domain", "direct.test"), proxy)
        self.assertNotIn(("domain-keyword", "ads"), proxy)
        self.assertNotIn(("domain-suffix", "localhost"), proxy)
        self.assertNotIn(("domain-suffix", "disabled.test"), proxy)

    def test_payload_deduplicates_identical_matchers(self):
        main.C["rules"].append({"id": "dup", "type": "domain", "value": "direct.test",
                                 "outbound": "PROXY", "enabled": True})
        payload = main.build_rule_share_payload()
        values = [i["value"] for i in payload["direct"] + payload["proxy"]]
        self.assertEqual(values.count("direct.test"), 1)
        self.assertIn({"type": "domain", "value": "direct.test"}, payload["proxy"])

    def test_auto_direct_rules_are_not_shared(self):
        main.C["rules"].append({
            "id": "auto-direct", "type": "domain-suffix",
            "value": "auto-direct.test", "outbound": "DIRECT", "enabled": True,
            "auto": True, "kind": "direct",
        })
        main.C["rules"].append({
            "id": "auto-proxy", "type": "domain-suffix",
            "value": "auto-proxy.test", "outbound": "PROXY", "enabled": True,
            "auto": True, "kind": "proxy",
        })
        payload = main.build_rule_share_payload()
        direct = {(i["type"], i["value"]) for i in payload["direct"]}
        proxy = {(i["type"], i["value"]) for i in payload["proxy"]}
        # 自动学到的直连规则只保留在后端，避免覆盖浏览器自己的直连失败学习
        self.assertNotIn(("domain-suffix", "auto-direct.test"), direct | proxy)
        self.assertIn(("domain-suffix", "auto-proxy.test"), proxy)

    def test_all_auto_direct_rules_are_never_shared(self):
        main.C["rules"].extend([
            {"id": "auto-stable", "type": "domain-suffix",
             "value": "www.bilibili.com", "outbound": "DIRECT", "enabled": True,
             "auto": True, "kind": "direct", "success_count": 8, "fail_count": 0},
            {"id": "auto-manual", "type": "domain-suffix",
             "value": "manual-direct.test", "outbound": "DIRECT", "enabled": True,
             "auto": True, "kind": "direct", "manual": True},
            {"id": "auto-restored", "type": "domain-suffix",
             "value": "i2.hdslb.com", "outbound": "DIRECT", "enabled": True,
             "auto": True, "kind": "direct",
             "remark": main.AUTO_SELF_CHECK_REMARK},
        ])
        payload = main.build_rule_share_payload()
        direct = {(i["type"], i["value"]) for i in payload["direct"]}
        proxy = {(i["type"], i["value"]) for i in payload["proxy"]}
        for value in ("www.bilibili.com", "manual-direct.test", "i2.hdslb.com"):
            self.assertNotIn(("domain-suffix", value), direct)
            self.assertNotIn(("domain-suffix", value), proxy)

    async def test_client_reported_direct_failure_demotes_auto_direct_rule(self):
        main.C["rules"].append({
            "id": "auto-avatars", "type": "domain-suffix",
            "value": "avatars.githubusercontent.com", "outbound": "DIRECT",
            "enabled": True, "auto": True, "kind": "direct",
        })
        status, _, body = await self.request(
            f"/api/rule-share?password={TOKEN}",
            headers={"X-Client-Proxy-Hosts":
                     "avatars.githubusercontent.com,camo.githubusercontent.com"})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertNotIn("avatars.githubusercontent.com",
                         {i["value"] for i in data["direct"]})
        self.assertIn("avatars.githubusercontent.com",
                      {i["value"] for i in data["proxy"]})
        rule = next(r for r in main.C["rules"] if r["id"] == "auto-avatars")
        self.assertEqual(rule["kind"], "proxy")
        self.assertEqual(rule["outbound"], "PROXY")
        self.assertIn("浏览器直连失败", rule["remark"])

    async def test_query_password_returns_rules(self):
        status, headers, body = await self.request(
            f"/api/rule-share?password={TOKEN}")
        self.assertEqual(status, 200)
        self.assertEqual(headers["access-control-allow-origin"], "*")
        self.assertIn("etag", headers)
        data = json.loads(body)
        self.assertEqual(set(data), {"direct", "proxy"})
        self.assertEqual(data["direct"], [])
        self.assertTrue(data["proxy"])

    async def test_bearer_and_header_passwords(self):
        status, _, _ = await self.request(
            "/api/rule-share", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 200)
        status, _, _ = await self.request(
            "/api/rule-share", headers={"X-Share-Token": TOKEN})
        self.assertEqual(status, 200)

    async def test_wrong_or_missing_password_is_rejected(self):
        status, _, body = await self.request("/api/rule-share?password=nope")
        self.assertEqual(status, 401)
        self.assertIn("密码错误", json.loads(body)["error"])
        status, _, _ = await self.request("/api/rule-share")
        self.assertEqual(status, 401)
        # 失败次数按来源累计，达到上限后返回 429
        for _ in range(main.SHARE_FAIL_LIMIT):
            await self.request("/api/rule-share?password=nope", peer="10.0.0.9")
        status, _, _ = await self.request("/api/rule-share?password=nope",
                                          peer="10.0.0.9")
        self.assertEqual(status, 429)
        main.SHARE_FAILS.clear()

    async def test_disabled_sharing_is_forbidden(self):
        main.C["rule_share_enabled"] = False
        status, _, body = await self.request(f"/api/rule-share?password={TOKEN}")
        self.assertEqual(status, 403)
        self.assertIn("未开启", json.loads(body)["error"])

    async def test_share_endpoint_bypasses_console_basic_auth(self):
        main.C["web_username"] = "admin"
        main.C["web_password"] = "console-pass"
        # 普通接口仍然需要 Basic 认证
        status, _, _ = await self.request("/api/status")
        self.assertEqual(status, 401)
        # 共享接口只认自己的密码
        status, _, _ = await self.request(f"/api/rule-share?password={TOKEN}")
        self.assertEqual(status, 200)

    async def test_etag_returns_not_modified(self):
        status, headers, _ = await self.request(f"/api/rule-share?password={TOKEN}")
        self.assertEqual(status, 200)
        etag = headers["etag"]
        status, headers2, body = await self.request(
            f"/api/rule-share?password={TOKEN}",
            headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(headers2["etag"], etag)
        self.assertEqual(body, b"")

    async def test_options_cors_preflight_does_not_need_auth(self):
        status, headers, _ = await self.request(
            "/api/rule-share", method="OPTIONS")
        self.assertEqual(status, 204)
        self.assertEqual(headers["access-control-allow-origin"], "*")
        self.assertIn("x-client-proxy-hosts",
                      headers["access-control-allow-headers"].lower())

    def test_old_config_without_share_fields_defaults_to_disabled(self):
        cfg = dict(BASE_CONFIG)
        cfg.pop("rule_share_enabled")
        cfg.pop("rule_share_token")
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        loaded = main.load_config()
        self.assertIs(loaded["rule_share_enabled"], False)
        self.assertEqual(loaded["rule_share_token"], "")

    def test_validate_share_fields(self):
        cfg = json.loads(json.dumps(main.DEFAULT_CONFIG))
        cfg["rule_share_enabled"] = True
        cfg["rule_share_token"] = ""
        self.assertIn("共享密码", main.validate_config(cfg))
        cfg["rule_share_token"] = "x" * (main.MAX_SHARE_TOKEN_LEN + 1)
        self.assertIn("最多", main.validate_config(cfg))
        cfg["rule_share_token"] = TOKEN
        self.assertIsNone(main.validate_config(cfg))


if __name__ == "__main__":
    unittest.main()
