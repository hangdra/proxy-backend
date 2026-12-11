#!/usr/bin/env python3
"""免费节点搜寻编排器（宿主侧）。

子命令:
  fetch   从各公开源抓取文本，提取/去重分享链接 -> data/hunt/candidates.json
  probe   把候选丢进 proxy-console 容器，用临时 sing-box 批量做 YouTube 视频探测
  apply   把探测通过的节点追加进 data/config.json（经 /api/config，保留现有配置）
  all     fetch + probe + apply
  report  打印最近一次结果

用法示例:
  python3 tools/hunt/hunt.py all --telegram --max-apply 15
"""

import argparse
import base64
import datetime as dt
import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import singbox_support  # noqa: E402

HUNT = ROOT / "data" / "hunt"
RAW = HUNT / "raw"
CONFIG = ROOT / "data" / "config.json"
API = "http://127.0.0.1:8080"
CONTAINER = "proxy-console"
LINK_SCHEMES = ("vless://", "vmess://", "trojan://", "ss://", "hysteria2://", "hy2://")
LINK_RE = re.compile(
    r"(?:vless|vmess|trojan|ss|hysteria2|hy2)://[^\s\"'<>\\]+", re.I
)
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

# M1: 固定 GitHub 聚合源（每日更新的订阅文件）
STATIC_SOURCES = [
    ("M1", "eternity", "https://raw.githubusercontent.com/mahdibland/ShadowsocksAggregator/master/Eternity.txt"),
    ("M1", "pawdroid", "https://raw.githubusercontent.com/Pawdroid/Free-servers/main/sub"),
    ("M1", "ermaozi", "https://raw.githubusercontent.com/ermaozi/get_subscribe/main/subscribe/v2ray.txt"),
    ("M1", "freefq", "https://raw.githubusercontent.com/freefq/free/master/v2"),
    ("M1", "ripaojiedian", "https://raw.githubusercontent.com/ripaojiedian/freenode/main/sub"),
    ("M1", "aliilapro", "https://raw.githubusercontent.com/ALIILAPRO/v2rayNG-Config/main/server.txt"),
]

# M4: web_search 发现的新源（很多是「已验证/按速度排序」的清单，命中率更高）
NEW_SOURCES = [
    ("M4", "radikal-top100", "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/top100.txt"),
    ("M4", "radikal-verified", "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/verified/configs_base64.txt"),
    ("M4", "au1rxx-base64", "https://raw.githubusercontent.com/Au1rxx/free-vpn-subscriptions/main/output/v2ray-base64.txt"),
    ("M4", "roosterkid-raw", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/V2RAY_RAW.txt"),
    ("M4", "matin-allsub", "https://raw.githubusercontent.com/MatinGhanbari/v2ray-configs/main/subscriptions/v2ray/all_sub.txt"),
    ("M4", "leidahub", "https://leidahub.top/v2ray.txt"),
]

# M3: Telegram 频道（通常需要走已有节点，见 fetch_telegram）
TELEGRAM_CHANNELS = ["ripaojiedian", "v2rayfree", "oneclickvpnkeys", "freefq"]


def log(msg):
    print(f"[hunt] {msg}", flush=True)


def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def day_str():
    return dt.datetime.now().strftime("%Y-%m-%d")


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_robust(url, timeout=25):
    """带重试 + 镜像回退的抓取。

    raw.githubusercontent.com 会间歇性超时/限流，回退到 jsDelivr 和 ghfast.top。
    """
    last = None
    for attempt in range(2):
        try:
            return http_get(url, timeout=timeout)
        except Exception as e:
            last = e
            time.sleep(1.2 * (attempt + 1))
    mirrors = []
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url)
    if m:
        owner, repo, branch, path = m.groups()
        mirrors.append(f"https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}/{path}")
        mirrors.append(f"https://ghfast.top/{url}")
    for mu in mirrors:
        try:
            log(f"回退镜像: {mu[:80]}")
            return http_get(mu, timeout=timeout)
        except Exception as e:
            last = e
    raise last


def decode_b64(text):
    s = re.sub(r"\s+", "", text.strip())
    if not s:
        return None
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * ((-len(s)) % 4)
    try:
        return base64.b64decode(s).decode("utf-8", "ignore")
    except Exception:
        return None


def looks_b64(text):
    s = re.sub(r"\s+", "", text)
    if len(s) < 16:
        return False
    if "://" in s:
        return False
    if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", s):
        return False
    try:
        raw = base64.b64decode(s.replace("-", "+").replace("_", "/") +
                               "=" * ((-len(s)) % 4))
    except Exception:
        return False
    return len(raw) > 8


def extract_links(text, depth=0):
    """从任意文本里提取分享链接，兼容整文件 base64 / HTML 实体。"""
    text = text.lstrip("\ufeff").strip()
    if not text:
        return []
    if depth < 2 and looks_b64(text):
        dec = decode_b64(text)
        if dec and "://" in dec:
            text = dec
    text = html.unescape(text)
    links = []
    for m in LINK_RE.findall(text):
        m = m.strip().rstrip("),.;'\"")
        if len(m) > 20:
            links.append(m)
    if not links:
        # 每行单独 base64 的情况
        for line in text.splitlines():
            line = line.strip()
            if len(line) < 32 or "://" in line or not looks_b64(line):
                continue
            dec = decode_b64(line)
            if dec and "://" in dec:
                links.extend(extract_links(dec, depth + 1))
    return links


def parse_candidate(link):
    try:
        ob = singbox_support.parse_node_config(link)
    except Exception:
        return None
    server = str(ob.get("server") or "").strip()
    port = ob.get("server_port")
    if not server or not port:
        return None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not (1 <= port <= 65535):
        return None
    if server.lower() in ("localhost", "example.com") or server.endswith(".local"):
        return None
    try:
        ip = ipaddress.ip_address(server)
        if not ip.is_global:
            return None
    except ValueError:
        pass
    return ob


def endpoint_key(ob):
    return (str(ob.get("type")), str(ob.get("server")).lower(), int(ob.get("server_port")))


def fingerprint(ob):
    clean = {k: v for k, v in ob.items() if k != "tag"}
    return hashlib.sha1(
        json.dumps(clean, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def existing_endpoints():
    eps = set()
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return eps
    for ob in cfg.get("outbounds", []):
        if ob.get("type") == "singbox":
            parsed = parse_candidate(ob.get("config") or "")
            if parsed:
                eps.add(endpoint_key(parsed))
        elif ob.get("server") and ob.get("port"):
            eps.add((str(ob.get("type")), str(ob["server"]).lower(), int(ob["port"])))
    return eps


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------
def fetch_sources(sources):
    got = []
    for method, sid, url in sources:
        try:
            data = http_get_robust(url)
            text = data.decode("utf-8", "ignore")
            RAW.mkdir(parents=True, exist_ok=True)
            (RAW / f"{sid}.txt").write_text(text, encoding="utf-8")
            links = extract_links(text)
            log(f"{sid}: {len(data)} 字节 -> {len(links)} 条链接")
            got.extend((method, sid, l) for l in links)
        except Exception as e:
            log(f"{sid}: 抓取失败 {type(e).__name__}: {e}")
    return got


def fetch_static():
    return fetch_sources(STATIC_SOURCES)


def fetch_clashnode():
    """M2: clashnode.cc 每日订阅 txt。"""
    got = []
    day = dt.datetime.now()
    for delta in (0, -1):
        d = day + dt.timedelta(days=delta)
        stamp = d.strftime("%Y%m%d")
        for i in range(5):
            sid = f"clashnode-{stamp}-{i}"
            url = f"https://node.clashnode.cc/uploads/{d.strftime('%Y/%m')}/{i}-{stamp}.txt"
            try:
                data = http_get_robust(url, timeout=20)
            except Exception as e:
                if delta == 0 and i == 0:
                    log(f"{sid}: 失败 {type(e).__name__}: {e}")
                continue
            text = data.decode("utf-8", "ignore")
            if text.lstrip().startswith("#") or "proxies:" in text[:2000]:
                log(f"{sid}: Clash YAML，跳过")
                continue
            RAW.mkdir(parents=True, exist_ok=True)
            (RAW / f"{sid}.txt").write_text(text, encoding="utf-8")
            links = extract_links(text)
            log(f"{sid}: {len(data)} 字节 -> {len(links)} 条链接")
            got.extend(("M2", sid, l) for l in links)
        if got:
            break
    return got


def github_api(path):
    req = urllib.request.Request("https://api.github.com" + path, headers={
        "User-Agent": "free-node-hunt",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


def fetch_github_discovery(max_repos=8, max_files=40):
    """M4: 用 GitHub 搜索 API 找最近还在更新的免费节点仓库，再抓里面的订阅文件。"""
    queries = [
        "free v2ray configs in:name,description",
        "v2ray configs in:name",
        "free nodes subscription in:name,description",
    ]
    repos = {}
    for q in queries:
        try:
            data, _ = github_api(
                "/search/repositories?q=" + urllib.parse.quote(q) +
                "&sort=updated&order=desc&per_page=8"
            )
        except Exception as e:
            log(f"GitHub 搜索失败 {q}: {type(e).__name__}: {e}")
            continue
        for r in data.get("items", []):
            name = r["full_name"]
            pushed = r.get("pushed_at") or ""
            if r.get("archived") or not pushed:
                continue
            try:
                age = (dt.datetime.now(dt.timezone.utc) -
                       dt.datetime.fromisoformat(pushed.replace("Z", "+00:00"))).days
            except ValueError:
                age = 99
            if age > 10:
                continue
            repos[name] = r
    log(f"GitHub 发现 {len(repos)} 个近 10 天活跃仓库")
    got = []
    files = 0
    for name, r in list(repos.items())[:max_repos]:
        if files >= max_files:
            break
        branch = r.get("default_branch") or "main"
        try:
            tree, _ = github_api(f"/repos/{name}/git/trees/{branch}?recursive=1")
        except Exception as e:
            log(f"{name}: 读目录失败 {type(e).__name__}")
            continue
        cand = []
        for item in tree.get("tree", []):
            if item.get("type") != "blob":
                continue
            path = item["path"]
            low = path.lower()
            size = item.get("size") or 0
            if size > 2_000_000 or size < 50:
                continue
            if low.startswith((".github/", "node_modules/")) or low.endswith((".md", ".png", ".jpg")):
                continue
            if not low.endswith((".txt", ".json")):
                continue
            score = 0
            for kw in ("all", "sub", "mix", "v2ray", "node", "normal", "config", "free"):
                if kw in low:
                    score += 2
            if "readme" in low:
                score -= 5
            cand.append((score, path))
        cand.sort(reverse=True)
        for _, path in cand[:4]:
            if files >= max_files:
                break
            url = f"https://raw.githubusercontent.com/{name}/{branch}/{path}"
            try:
                data = http_get_robust(url, timeout=20)
            except Exception:
                continue
            text = data.decode("utf-8", "ignore")
            links = extract_links(text)
            if not links:
                continue
            files += 1
            sid = "gh-" + re.sub(r"[^a-z0-9]+", "-", name.lower())[:40] + "-" + re.sub(r"[^a-z0-9]+", "-", path.lower())[:30]
            (RAW / f"{sid}.txt").write_text(text, encoding="utf-8")
            log(f"{sid}: {len(links)} 条链接")
            got.extend(("M4", sid, l) for l in links)
    return got


def dexec(cmd, env=None, detach=False, timeout=None):
    args = ["docker", "exec"]
    if detach:
        args.append("-d")
    for k, v in (env or {}).items():
        args += ["-e", f"{k}={v}"]
    args += [CONTAINER, *cmd]
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def fetch_telegram():
    """M8: 用已有节点当跳板抓 Telegram 频道网页。

    在容器里用 free-ss-it-04 的 outbound 起一个临时的 mixed 入口 (29000)，
    再让容器内的 python 走这个入口访问 t.me，文件写到挂载的 /data/hunt/jump。
    """
    try:
        base = json.loads((ROOT / "data/singbox/free_ss_it_04.json").read_text(encoding="utf-8"))
        ob = dict(base["outbounds"][0])
    except Exception as e:
        log(f"Telegram 跳板: 读取现有节点失败 {e}")
        return []
    ob["tag"] = "proxy"
    jump_cfg = {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [{"type": "mixed", "tag": "in", "listen": "127.0.0.1", "listen_port": 29000}],
        "outbounds": [ob, {"type": "direct", "tag": "direct"}],
        "route": {"final": "proxy"},
    }
    HUNT.mkdir(parents=True, exist_ok=True)
    cfg_path = HUNT / "jump.json"
    cfg_path.write_text(json.dumps(jump_cfg, ensure_ascii=False), encoding="utf-8")
    script = HUNT / "jump_fetch.py"
    script.write_text(JUMP_FETCH_SRC, encoding="utf-8")

    dexec(["mkdir", "-p", "/tmp/hunt", "/data/hunt/jump"])
    subprocess.run(["docker", "cp", str(cfg_path), f"{CONTAINER}:/tmp/hunt/jump.json"], check=False)
    subprocess.run(["docker", "cp", str(script), f"{CONTAINER}:/tmp/hunt/jump_fetch.py"], check=False)
    dexec(["sh", "-c", "kill $(cat /tmp/hunt/jump.pid) 2>/dev/null || true"])
    time.sleep(0.5)
    dexec(["sh", "-c", "/usr/local/bin/sing-box run -c /tmp/hunt/jump.json "
                         ">/tmp/hunt/jump.log 2>&1 & echo $! > /tmp/hunt/jump.pid"],
          detach=True)
    time.sleep(2.5)
    urls = [f"https://t.me/s/{ch}" for ch in TELEGRAM_CHANNELS]
    p = dexec(["python3", "/tmp/hunt/jump_fetch.py", "/data/hunt/jump", *urls],
              env={"http_proxy": "http://127.0.0.1:29000",
                   "https_proxy": "http://127.0.0.1:29000"}, timeout=90)
    if p.stdout:
        log("Telegram: " + p.stdout.strip().replace("\n", " | ")[-400:])
    if p.stderr:
        log("Telegram stderr: " + p.stderr.strip().replace("\n", " | ")[-300:])
    dexec(["sh", "-c", "kill $(cat /tmp/hunt/jump.pid) 2>/dev/null || true"])

    got = []
    for f in sorted((HUNT / "jump").glob("*.html")):
        text = f.read_text(encoding="utf-8", errors="ignore")
        links = extract_links(text)
        if links:
            log(f"{f.name}: {len(links)} 条链接")
            got.extend(("M8", f.stem, l) for l in links)
    return got


JUMP_FETCH_SRC = r'''
import os, sys, urllib.request
outdir = sys.argv[1]
os.makedirs(outdir, exist_ok=True)
for url in sys.argv[2:]:
    name = url.rstrip("/").split("/")[-1] + ".html"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=20).read()
        open(os.path.join(outdir, name), "wb").write(data)
        print(f"{name} OK {len(data)}")
    except Exception as e:
        print(f"{name} FAIL {type(e).__name__}: {e}")
'''


# ---------------------------------------------------------------------------
# 候选整理
# ---------------------------------------------------------------------------
def build_candidates(got, limit):
    seen_fp = set()
    seen_ep = set()
    existing = existing_endpoints()
    cands = []
    stats = {"raw": len(got), "parse_fail": 0, "dup": 0, "existing": 0}
    for method, sid, link in got:
        ob = parse_candidate(link)
        if not ob:
            stats["parse_fail"] += 1
            continue
        fp = fingerprint(ob)
        if fp in seen_fp:
            stats["dup"] += 1
            continue
        ep = endpoint_key(ob)
        if ep in existing:
            stats["existing"] += 1
            continue
        seen_fp.add(fp)
        seen_ep.add(ep)
        cands.append({
            "id": f"c{len(cands):04d}",
            "method": method,
            "source": sid,
            "link": link,
            "outbound": ob,
        })
    log(f"候选: {len(cands)} 个（原始 {stats['raw']}，解析失败 {stats['parse_fail']}，"
        f"重复 {stats['dup']}，已存在 {stats['existing']}）")
    if limit and len(cands) > limit:
        cands = quota_sample(cands, limit)
        log(f"按来源配额抽样到 {len(cands)} 个")
    return cands


def quota_sample(cands, limit, per_source=40, include_all=("eternity",)):
    """按来源轮转抽样，避免某个超大来源（如 aliilapro）淹没其它来源。

    include_all 里的来源全量保留（已实测命中率较高的源）。
    """
    by_src = {}
    for c in cands:
        by_src.setdefault(c["source"], []).append(c)
    picked, taken = [], {k: 0 for k in by_src}
    for src in include_all:
        for c in by_src.get(src, [])[:limit]:
            picked.append(c)
            taken[src] += 1
    while len(picked) < limit:
        added = False
        for src, items in by_src.items():
            if len(picked) >= limit:
                break
            if taken[src] < min(len(items), per_source):
                picked.append(items[taken[src]])
                taken[src] += 1
                added = True
        if not added:
            break
    return picked


# ---------------------------------------------------------------------------
# 探测 / 写入
# ---------------------------------------------------------------------------
def run_probe(concurrency=8, cand_path=None, res_path=None):
    cand_path = Path(cand_path) if cand_path else HUNT / "candidates.json"
    res_path = Path(res_path) if res_path else HUNT / "results.json"
    if not cand_path.exists():
        log("没有 candidates.json，先跑 fetch")
        return 1
    cands = json.loads(cand_path.read_text(encoding="utf-8"))
    if not cands:
        log("候选为空")
        return 1
    slim = [{"id": c["id"], "outbound": c["outbound"]} for c in cands]
    (HUNT / "probe_input.json").write_text(json.dumps(slim, ensure_ascii=False), encoding="utf-8")
    dexec(["mkdir", "-p", "/tmp/hunt"])
    subprocess.run(["docker", "cp", str(HUNT / "probe_input.json"),
                    f"{CONTAINER}:/tmp/hunt/batch.json"], check=True)
    subprocess.run(["docker", "cp", str(ROOT / "tools/hunt/probe_worker.py"),
                    f"{CONTAINER}:/tmp/hunt/probe_worker.py"], check=True)
    log(f"容器内探测 {len(cands)} 个候选，并发 {concurrency}")
    p = subprocess.run(
        ["docker", "exec", CONTAINER, "python3", "/tmp/hunt/probe_worker.py",
         "/tmp/hunt/batch.json", "/tmp/hunt/results.json", str(concurrency)],
        capture_output=True, text=True, timeout=1800,
    )
    for line in (p.stdout or "").splitlines():
        if line.startswith("[probe]"):
            log(line[8:])
    if p.returncode != 0:
        log(f"探测进程退出码 {p.returncode}: {(p.stderr or '')[-500:]}")
        return 1
    subprocess.run(["docker", "cp", f"{CONTAINER}:/tmp/hunt/results.json", str(res_path)], check=True)
    results = json.loads(res_path.read_text(encoding="utf-8"))
    ok = [r for r in results if r.get("ok")]
    log(f"探测结果: {len(ok)}/{len(results)} 通过")
    return 0 if ok else 2


def api(method, path, payload=None, timeout=60):
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    user = cfg.get("web_username") or ""
    pw = cfg.get("web_password") or ""
    headers = {"Content-Type": "application/json"}
    if user:
        token = base64.b64encode(f"{user}:{pw}".encode()).decode()
        headers["Authorization"] = "Basic " + token
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


PROTO_LABEL = {
    "shadowsocks": "ss", "hysteria2": "hy2", "vless": "vless",
    "vmess": "vmess", "trojan": "trojan",
}


def next_name(proto, used):
    base = PROTO_LABEL.get(proto, proto)
    n = 1
    while f"free-{base}-{n:02d}" in used:
        n += 1
    return f"free-{base}-{n:02d}"


def apply_results(max_apply=15, cand_path=None, res_path=None):
    cand_path = Path(cand_path) if cand_path else HUNT / "candidates.json"
    res_path = Path(res_path) if res_path else HUNT / "results.json"
    if not res_path.exists() or not cand_path.exists():
        log("缺少 results.json / candidates.json")
        return 1
    cands = {c["id"]: c for c in json.loads(cand_path.read_text(encoding="utf-8"))}
    results = json.loads(res_path.read_text(encoding="utf-8"))
    ok = [r for r in results if r.get("ok")]
    ok.sort(key=lambda r: r.get("speed_kbps") or 0, reverse=True)
    if not ok:
        log("没有通过的节点")
        return 2

    cfg = api("GET", "/api/config")
    used = {ob["name"] for ob in cfg["outbounds"]}
    eps = existing_endpoints()
    added = []
    skipped = []
    for r in ok:
        if len(added) >= max_apply:
            break
        c = cands.get(r["id"])
        if not c:
            continue
        ep = endpoint_key(c["outbound"])
        if ep in eps:
            skipped.append((c["source"], "同 server:port 已存在"))
            continue
        proto = str(c["outbound"].get("type"))
        name = next_name(proto, used)
        used.add(name)
        eps.add(ep)
        remark = (f"{c['method']} 公开源 {c['source']} · {now_str()} "
                  f"YouTube {r.get('height') or '?'}p {r.get('speed_kbps') or 0}KB/s")
        added.append({
            "name": name,
            "type": "singbox",
            "config": c["link"],
            "remark": remark[:180],
            "_speed": r.get("speed_kbps"),
            "_height": r.get("height"),
        })
    if not added:
        log("没有可新增的节点（都重复了）")
        return 2

    HUNT.mkdir(parents=True, exist_ok=True)
    backup = HUNT / f"config-backup-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    shutil.copy2(CONFIG, backup)
    log(f"已备份原配置到 {backup}")

    for a in added:
        a.pop("_speed", None)
        a.pop("_height", None)
    cfg["outbounds"].extend(added)
    api("PUT", "/api/config", cfg)
    log(f"已写入 {len(added)} 个节点: {', '.join(a['name'] for a in added)}")
    if skipped:
        log(f"跳过 {len(skipped)} 个重复节点")

    # 写入后再抽检一次
    time.sleep(1.0)
    names = [a["name"] for a in added]
    for i in range(0, len(names), 8):
        try:
            vr = api("POST", "/api/videotest", {"outbounds": names[i:i + 8]}, timeout=300)
            for item in vr.get("results", []):
                log(f"复测 {item.get('name')}: {'OK' if item.get('ok') else 'FAIL'} "
                    f"{item.get('speed_kbps', '')} {item.get('error', '')[:60]}")
        except Exception as e:
            log(f"复测失败: {type(e).__name__}: {e}")
    return 0


# ---------------------------------------------------------------------------
# M10: 同源网段探测（同一提供商的相邻 IP 往往共用同一套 Shadowsocks 凭据）
# ---------------------------------------------------------------------------
def scan_cidr(cidr, port, timeout=0.8, workers=64):
    net = ipaddress.ip_network(cidr, strict=False)
    hosts = list(net.hosts())
    if len(hosts) > 1024:
        hosts = hosts[:1024]

    def chk(ip):
        try:
            with socket.create_connection((str(ip), port), timeout):
                return str(ip)
        except OSError:
            return None

    live = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(chk, hosts):
            if r:
                live.append(r)
    return live


def run_scan(cidr, port, method, password, concurrency, max_apply):
    log(f"扫描 {cidr}:{port} ...")
    live = scan_cidr(cidr, port)
    log(f"TCP 可达 {len(live)} 个")
    existing = existing_endpoints()
    cands = []
    for ip in live:
        if ("shadowsocks", ip, port) in existing:
            continue
        ui = base64.b64encode(f"{method}:{password}".encode()).decode()
        cands.append({
            "id": f"scan{len(cands):04d}",
            "method": "M10",
            "source": f"scan-{cidr}",
            "link": f"ss://{ui}@{ip}:{port}#{ip}",
            "outbound": {
                "type": "shadowsocks", "server": ip, "server_port": port,
                "method": method, "password": password,
            },
        })
    log(f"待测新节点 {len(cands)} 个")
    if not cands:
        return 1
    HUNT.mkdir(parents=True, exist_ok=True)
    cand_path = HUNT / "scan_candidates.json"
    res_path = HUNT / "scan_results.json"
    cand_path.write_text(json.dumps(cands, ensure_ascii=False, indent=1), encoding="utf-8")
    rc = run_probe(concurrency, cand_path, res_path)
    if rc == 0:
        apply_results(max_apply, cand_path, res_path)
        report_paths(cand_path, res_path)
    return rc


def report_paths(cand_path, res_path):
    cands = {c["id"]: c for c in json.loads(Path(cand_path).read_text(encoding="utf-8"))}
    results = json.loads(Path(res_path).read_text(encoding="utf-8"))
    ok = sorted([r for r in results if r.get("ok")],
                key=lambda r: r.get("speed_kbps") or 0, reverse=True)
    print(f"\n通过 {len(ok)} / {len(results)}")
    for r in ok:
        ob = cands[r["id"]]["outbound"]
        print(f"  {ob['server']}:{ob['server_port']}  {r.get('speed_kbps')} KB/s  {r.get('height')}p")


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def report():
    res_path = HUNT / "results.json"
    cand_path = HUNT / "candidates.json"
    if not res_path.exists():
        log("还没有 results.json")
        return
    cands = {c["id"]: c for c in json.loads(cand_path.read_text(encoding="utf-8"))}
    results = json.loads(res_path.read_text(encoding="utf-8"))
    results.sort(key=lambda r: (not r.get("ok"), -(r.get("speed_kbps") or 0)))
    rows = []
    for r in results:
        c = cands.get(r["id"], {})
        ob = c.get("outbound", {})
        rows.append({
            "id": r["id"],
            "ok": bool(r.get("ok")),
            "type": ob.get("type"),
            "server": f"{ob.get('server')}:{ob.get('server_port')}",
            "speed_kbps": r.get("speed_kbps"),
            "height": r.get("height"),
            "source": c.get("source"),
            "error": (r.get("error") or "")[:80],
        })
    (HUNT / "report.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = [r for r in rows if r["ok"]]
    print(f"\n{'状态':<6}{'协议':<12}{'地址':<42}{'KB/s':>8}  {'来源'}")
    for r in rows[:60]:
        print(f"{'OK' if r['ok'] else 'FAIL':<6}{str(r['type']):<12}"
              f"{r['server']:<42}{str(r['speed_kbps'] or ''):>8}  {r['source']}")
    print(f"\n通过 {len(passed)} / {len(rows)}，报告已写 data/hunt/report.json")


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    f = sub.add_parser("fetch")
    f.add_argument("--telegram", action="store_true", help="用已有节点跳板抓 Telegram")
    f.add_argument("--new-only", action="store_true", help="只抓 M4 新源")
    f.add_argument("--limit", type=int, default=240)
    p = sub.add_parser("probe")
    p.add_argument("--concurrency", type=int, default=8)
    a = sub.add_parser("apply")
    a.add_argument("--max-apply", type=int, default=15)
    a.add_argument("--candidates", default="")
    a.add_argument("--results", default="")
    al = sub.add_parser("all")
    al.add_argument("--telegram", action="store_true")
    al.add_argument("--new-only", action="store_true")
    al.add_argument("--limit", type=int, default=240)
    al.add_argument("--concurrency", type=int, default=8)
    al.add_argument("--max-apply", type=int, default=15)
    sub.add_parser("report")
    sc = sub.add_parser("scan")
    sc.add_argument("--cidr", required=True)
    sc.add_argument("--port", type=int, default=19999)
    sc.add_argument("--method", default="aes-256-gcm")
    sc.add_argument("--password", required=True)
    sc.add_argument("--concurrency", type=int, default=12)
    sc.add_argument("--max-apply", type=int, default=10)
    args = ap.parse_args()
    if args.cmd in (None, "all"):
        limit = getattr(args, "limit", 240)
        got = []
        got += fetch_static()
        got += fetch_clashnode()
        got += fetch_github_discovery()
        if getattr(args, "telegram", False):
            got += fetch_telegram()
        cands = build_candidates(got, limit)
        HUNT.mkdir(parents=True, exist_ok=True)
        (HUNT / "candidates.json").write_text(
            json.dumps(cands, ensure_ascii=False, indent=1), encoding="utf-8")
        if not cands:
            return 1
        rc = run_probe(getattr(args, "concurrency", 8))
        if rc == 0:
            apply_results(getattr(args, "max_apply", 15))
        report()
        return rc
    if args.cmd == "fetch":
        got = []
        if args.new_only:
            got += fetch_sources(NEW_SOURCES)
        else:
            got += fetch_static()
            got += fetch_clashnode()
            got += fetch_github_discovery()
        if args.telegram:
            got += fetch_telegram()
        cands = build_candidates(got, args.limit)
        HUNT.mkdir(parents=True, exist_ok=True)
        (HUNT / "candidates.json").write_text(
            json.dumps(cands, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"已写 {HUNT / 'candidates.json'}")
        return 0
    if args.cmd == "probe":
        return run_probe(args.concurrency)
    if args.cmd == "apply":
        return apply_results(args.max_apply, args.candidates or None, args.results or None)
    if args.cmd == "report":
        report()
        return 0
    if args.cmd == "scan":
        return run_scan(args.cidr, args.port, args.method, args.password,
                        args.concurrency, args.max_apply)
    return 2


if __name__ == "__main__":
    sys.exit(main())
