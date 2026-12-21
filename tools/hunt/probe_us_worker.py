#!/usr/bin/env python3
"""美国出口 + ChatGPT 可达性探测 worker（在 proxy-console 容器内运行）。

输入: candidates.json = [{"id": "...", "outbound": {...sing-box outbound...}}, ...]
输出: results.json     = [{"id": "...", "ok": bool, "us": bool, "exit_ip": "...", ...}, ...]

做法: 起一个临时 sing-box，给每个候选 outbound 配一个本地 mixed 入站
(22000+i)，经它查询出口 IP 的国家，并对 chatgpt.com / api.openai.com
做真实请求。ok = 出口在美国 且 chatgpt.com 的登录态接口可用。
只依赖标准库 + /usr/local/bin/sing-box。
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SINGBOX = os.environ.get("SINGBOX_BIN", "/usr/local/bin/sing-box")
BASE_PORT = 22000
TIMEOUT = 14.0
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "application/json, text/plain, */*",
}

_print_lock = threading.Lock()


def log(msg):
    with _print_lock:
        print(f"[us-probe] {msg}", flush=True)


def build_config(cands):
    inbounds, outbounds, rules = [], [], []
    for i, c in enumerate(cands):
        inbounds.append({
            "type": "mixed",
            "tag": f"in{i}",
            "listen": "127.0.0.1",
            "listen_port": BASE_PORT + i,
        })
        ob = dict(c["outbound"])
        ob["tag"] = f"cand{i}"
        outbounds.append(ob)
        rules.append({"inbound": [f"in{i}"], "outbound": f"cand{i}"})
    outbounds.append({"type": "direct", "tag": "direct"})
    return {
        "log": {"level": "error", "timestamp": True},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules, "final": "direct"},
    }


def check_one(ob):
    """用 sing-box check 校验单个 outbound，返回 (ok, stderr)。"""
    cfg = {
        "log": {"level": "error"},
        "outbounds": [dict(ob, tag="proxy"), {"type": "direct", "tag": "direct"}],
        "route": {"final": "proxy"},
    }
    fd, path = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        p = subprocess.run([SINGBOX, "check", "-c", path],
                           capture_output=True, timeout=10)
        err = (p.stderr or b"").decode("utf-8", "ignore").strip()
        return p.returncode == 0, err[-300:]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def wait_ports(ports, timeout=25.0):
    deadline = time.time() + timeout
    pending = set(ports)
    while pending and time.time() < deadline:
        for p in list(pending):
            try:
                with socket.create_connection(("127.0.0.1", p), 0.2):
                    pending.discard(p)
            except OSError:
                pass
        if pending:
            time.sleep(0.1)
    return set(ports) - pending


def make_opener(port):
    proxy = f"http://127.0.0.1:{port}"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
    )


def request(opener, url, timeout=TIMEOUT, headers=None):
    req = urllib.request.Request(url, headers={**HEADERS, **(headers or {})})
    try:
        with opener.open(req, timeout=timeout) as r:
            body = r.read(262144)
            return {"status": int(getattr(r, "status", 200)), "body": body}
    except urllib.error.HTTPError as e:
        try:
            body = e.read(262144)
        except Exception:
            body = b""
        return {"status": int(e.code), "body": body}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def probe(port):
    """经 127.0.0.1:port 探测：出口国家 + ChatGPT / OpenAI API 可达性。"""
    result = {
        "ok": False, "us": False, "exit_ip": "", "country": "", "country_code": "",
        "region": "", "city": "", "org": "",
        "chatgpt_status": 0, "chatgpt_ok": False, "chatgpt_note": "",
        "openai_status": 0, "openai_ok": False, "latency_ms": 0,
        "chatgpt_ms": 0, "error": "",
    }
    opener = make_opener(port)
    t0 = time.time()

    # 1) 出口 IP / 国家（走节点实际出口，而不是节点入口 IP）
    r = request(opener, "https://ipwho.is/")
    if "error" in r:
        result["error"] = f"出口查询失败: {r['error']}"
        return result
    if r["status"] != 200:
        result["error"] = f"出口查询 HTTP {r['status']}"
        return result
    try:
        data = json.loads(r["body"].decode("utf-8", "ignore"))
    except Exception:
        result["error"] = "出口查询返回非 JSON"
        return result
    if data.get("success") is False:
        result["error"] = f"出口查询失败: {str(data.get('message') or '')[:80]}"
        return result
    result["exit_ip"] = str(data.get("ip") or "")
    result["country"] = str(data.get("country") or "")
    result["country_code"] = str(data.get("country_code") or "").upper()
    result["region"] = str(data.get("region") or "")
    result["city"] = str(data.get("city") or "")
    conn = data.get("connection") or {}
    result["org"] = str(conn.get("org") or conn.get("isp") or "")[:120]
    result["us"] = result["country_code"] == "US"
    result["latency_ms"] = int((time.time() - t0) * 1000)
    if not result["us"]:
        result["error"] = f"出口不是美国: {result['country_code'] or '?'}"
        return result

    # 2) ChatGPT 登录态接口：200 + JSON 才说明网页端可用（403 一般是 CF 拦截 / 地区限制）
    t1 = time.time()
    r = request(opener, "https://chatgpt.com/api/auth/session")
    result["chatgpt_ms"] = int((time.time() - t1) * 1000)
    if "error" in r:
        result["error"] = f"ChatGPT 请求失败: {r['error']}"
        return result
    result["chatgpt_status"] = r["status"]
    body = r["body"].decode("utf-8", "ignore")
    if r["status"] == 200:
        try:
            json.loads(body)
            result["chatgpt_ok"] = True
        except Exception:
            result["chatgpt_note"] = body[:120]
    else:
        result["chatgpt_note"] = body[:160].replace("\n", " ")
        low = body.lower()
        if "just a moment" in low or "cloudflare" in low:
            result["chatgpt_note"] = "Cloudflare 拦截页"
        elif "blocked" in low:
            result["chatgpt_note"] = "IP 被 OpenAI 拦截"

    # 3) OpenAI API：未带 key 应返回 401（说明可达）；403 通常是被地区 / IP 拦截
    r = request(opener, "https://api.openai.com/v1/models")
    if "error" not in r:
        result["openai_status"] = r["status"]
        result["openai_ok"] = r["status"] in (401, 200)
    result["ok"] = bool(result["us"] and result["chatgpt_ok"])
    if not result["ok"] and not result["error"]:
        result["error"] = f"ChatGPT 不可用: HTTP {result['chatgpt_status']} {result['chatgpt_note']}"[:200]
    return result


def main():
    if len(sys.argv) < 3:
        print("usage: probe_us_worker.py <candidates.json> <results.json> [concurrency]",
              file=sys.stderr)
        return 2
    in_path, out_path = sys.argv[1], sys.argv[2]
    concurrency = int(sys.argv[3]) if len(sys.argv) > 3 else 8
    with open(in_path, encoding="utf-8") as f:
        cands = json.load(f)
    log(f"候选 {len(cands)} 个，先逐个校验配置")

    good, bad = [], []
    for c in cands:
        ok, err = check_one(c["outbound"])
        if ok:
            good.append(c)
        else:
            bad.append({"id": c["id"], "ok": False, "error": f"配置无效: {err}"})
    log(f"配置有效 {len(good)} 个，无效 {len(bad)} 个")
    if not good:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(bad, f, ensure_ascii=False)
        return 0

    # 端口数量太多会耗尽 sing-box 资源；按 40 个一批探测。
    results = list(bad)
    for offset in range(0, len(good), 40):
        chunk = good[offset:offset + 40]
        cfg = build_config(chunk)
        tmpdir = tempfile.mkdtemp(prefix="us-hunt-")
        cfg_path = os.path.join(tmpdir, "singbox.json")
        log_path = os.path.join(tmpdir, "singbox.log")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        logf = open(log_path, "wb")
        proc = subprocess.Popen([SINGBOX, "run", "-c", cfg_path],
                                stdout=logf, stderr=subprocess.STDOUT)
        ports = [BASE_PORT + i for i in range(len(chunk))]
        try:
            up = wait_ports(ports, timeout=25)
            log(f"批次 {offset // 40 + 1}: sing-box 监听 {len(up)}/{len(ports)}")
            todo = [(BASE_PORT + i, c) for i, c in enumerate(chunk)
                    if BASE_PORT + i in up]
            for i, c in enumerate(chunk):
                if BASE_PORT + i not in up:
                    results.append({"id": c["id"], "ok": False,
                                    "error": "本地入口未监听"})

            def one(item):
                port, c = item
                r = probe(port)
                r["id"] = c["id"]
                return r

            with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
                results.extend(ex.map(one, todo))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            logf.close()
            try:
                os.unlink(cfg_path)
                os.unlink(log_path)
                os.rmdir(tmpdir)
            except OSError:
                pass

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False)
    us = [r for r in results if r.get("us")]
    ok = [r for r in results if r.get("ok")]
    log(f"完成: 美国出口 {len(us)} 个，ChatGPT 可用 {len(ok)}/{len(results)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
