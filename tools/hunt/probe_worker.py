#!/usr/bin/env python3
"""容器内的 YouTube 视频探测 worker。

输入: candidates.json = [{"id": "...", "outbound": {...sing-box outbound...}}, ...]
输出: results.json    = [{"id": "...", "ok": bool, "speed_kbps": ..., ...}, ...]

做法: 起一个临时 sing-box，给每个候选 outbound 配一个本地 mixed 入站
(21000+i)，再通过对应入站访问 YouTube 播放器接口，取真实 googlevideo
视频流下载 2MB，记录速度和分辨率。探测完杀掉临时进程。

只依赖标准库 + /usr/local/bin/sing-box，在 proxy-console 容器里运行。
"""

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

SINGBOX = os.environ.get("SINGBOX_BIN", "/usr/local/bin/sing-box")
BASE_PORT = 21000
VIDEO_ID = "aqz-KE-bpKQ"
API_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
CLIENT = {
    "clientName": "IOS",
    "clientVersion": "20.10.4",
    "deviceMake": "Apple",
    "deviceModel": "iPhone16,2",
    "osName": "iPhone",
    "osVersion": "18.3.2.22D82",
    "hl": "en",
    "gl": "US",
}
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT = 15.0

_print_lock = threading.Lock()


def log(msg):
    with _print_lock:
        print(f"[probe] {msg}", flush=True)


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
        p = subprocess.run(
            [SINGBOX, "check", "-c", path],
            capture_output=True, timeout=10,
        )
        err = (p.stderr or b"").decode("utf-8", "ignore").strip()
        return p.returncode == 0, err[-300:]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def wait_ports(ports, timeout=20.0):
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
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    proxy = f"http://127.0.0.1:{port}"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
        urllib.request.HTTPSHandler(context=ctx),
    )


def player_request():
    body = json.dumps({
        "context": {"client": dict(CLIENT)},
        "videoId": VIDEO_ID,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }).encode()
    req = urllib.request.Request(
        f"https://www.youtube.com/youtubei/v1/player?key={API_KEY}&prettyPrint=false",
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": ("com.google.ios.youtube/20.10.4 "
                           "(iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X)"),
            "X-YouTube-Client-Name": "5",
            "X-YouTube-Client-Version": CLIENT["clientVersion"],
            "Accept-Encoding": "identity",
        },
        method="POST",
    )
    return req


def pick_format(formats):
    if not formats:
        return None
    for target in (720, 480, 360, 240):
        same = [f for f in formats if f.get("_height") == target]
        if same:
            return min(same, key=lambda f: int(f.get("bitrate") or 0))
    return min(formats, key=lambda f: f.get("_height") or 9999)


def probe(port):
    """经 127.0.0.1:port 探测一个节点。"""
    result = {"ok": False, "speed_kbps": 0, "height": 0,
              "latency_ms": 0, "bytes": 0, "error": ""}
    opener = make_opener(port)
    try:
        t0 = time.time()
        try:
            resp = opener.open(player_request(), timeout=TIMEOUT)
            raw = resp.read()
        except urllib.error.HTTPError as e:
            return {**result, "error": f"播放器接口 HTTP {e.code}"}
        except Exception as e:
            return {**result, "error": f"播放器接口失败: {type(e).__name__}: {e}"}
        try:
            player = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            return {**result, "error": "播放器接口返回非 JSON"}
        ps = (player.get("playabilityStatus") or {})
        if ps.get("status") not in (None, "OK"):
            reason = ps.get("reason") or ps.get("status")
            return {**result, "error": f"YouTube 拒绝播放：{str(reason)[:80]}"}

        sd = player.get("streamingData") or {}
        formats = []
        for f in (sd.get("adaptiveFormats") or []) + (sd.get("formats") or []):
            if not f.get("url") or "video" not in (f.get("mimeType") or ""):
                continue
            try:
                f["_height"] = int(f.get("height") or 0)
            except (TypeError, ValueError):
                f["_height"] = 0
            formats.append(f)
        picked = pick_format(formats)
        if not picked:
            return {**result, "error": "没有拿到视频流地址"}
        url = picked["url"]
        result["height"] = picked["_height"]

        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Range": f"bytes=0-{MAX_BYTES - 1}",
        })
        t_req = time.time()
        try:
            resp = opener.open(req, timeout=TIMEOUT)
        except urllib.error.HTTPError as e:
            return {**result, "error": f"视频流 HTTP {e.code}"}
        except Exception as e:
            return {**result, "error": f"视频流失败: {type(e).__name__}: {e}"}
        result["latency_ms"] = int((time.time() - t_req) * 1000)
        status = getattr(resp, "status", 200)
        if status not in (200, 206):
            return {**result, "error": f"视频流 HTTP {status}"}

        received = 0
        t_body = time.time()
        deadline = t_body + 25
        try:
            while received < MAX_BYTES and time.time() < deadline:
                chunk = resp.read(65536)
                if not chunk:
                    break
                received += len(chunk)
        except Exception as e:
            if received <= 0:
                return {**result, "error": f"下载失败: {type(e).__name__}: {e}"}
        seconds = max(0.001, time.time() - t_body)
        result["bytes"] = received
        result["speed_kbps"] = round(received / 1024.0 / seconds, 1)
        result["ok"] = received >= 100 * 1024
        if not result["ok"]:
            result["error"] = f"只收到 {received} 字节"
        return result
    except Exception as e:
        return {**result, "error": f"{type(e).__name__}: {e}"}
    finally:
        try:
            resp.close()
        except Exception:
            pass


def main():
    if len(sys.argv) < 3:
        print("usage: probe_worker.py <candidates.json> <results.json> [concurrency]",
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

    cfg = build_config(good)
    tmpdir = tempfile.mkdtemp(prefix="hunt-")
    cfg_path = os.path.join(tmpdir, "singbox.json")
    log_path = os.path.join(tmpdir, "singbox.log")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    logf = open(log_path, "wb")
    proc = subprocess.Popen([SINGBOX, "run", "-c", cfg_path],
                            stdout=logf, stderr=subprocess.STDOUT)
    ports = [BASE_PORT + i for i in range(len(good))]
    try:
        up = wait_ports(ports, timeout=25)
        log(f"sing-box 已监听 {len(up)}/{len(ports)} 个端口")
        results = list(bad)
        todo = [(BASE_PORT + i, c) for i, c in enumerate(good) if BASE_PORT + i in up]
        for i, c in enumerate(good):
            if BASE_PORT + i not in up:
                results.append({"id": c["id"], "ok": False,
                                "error": "本地入口未监听"})
        results_lock = threading.Lock()

        def one(item):
            port, c = item
            r = probe(port)
            r["id"] = c["id"]
            with results_lock:
                results.append(r)
            return r

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
            list(ex.map(one, todo))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        logf.close()
        if proc.returncode not in (0, -15, None) or True:
            tail = ""
            try:
                with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                    tail = f.read()[-800:]
            except OSError:
                pass
            if tail.strip():
                log("sing-box 日志尾部: " + tail.replace("\n", " | ")[-400:])
        try:
            os.unlink(cfg_path)
            os.unlink(log_path)
            os.rmdir(tmpdir)
        except OSError:
            pass

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False)
    ok = sum(1 for r in results if r.get("ok"))
    log(f"完成: {ok}/{len(results)} 通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
