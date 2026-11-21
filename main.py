#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Proxy Console 后端
  · 混合入站代理（HTTP CONNECT + SOCKS5）跑在 proxy_listen
  · Web 控制台 / API 跑在 web_listen
  · 配置持久化到 DATA_DIR/config.json
仅依赖 Python 3.9+ 标准库。
"""
import asyncio, base64, ipaddress, json, os, re, secrets, shutil, socket, ssl, struct, subprocess, time
from urllib.parse import urlparse
from singbox_support import parse_node_config, build_config as build_singbox_config

DATA_DIR    = os.environ.get("DATA_DIR", "/data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
INDEX_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
START_TIME  = time.time()
DEFAULT_TEST_TARGET = "1.1.1.1:443"
MAX_TEST_TARGETS = 50

# 绕过代理（始终直连）的默认条目：回环、内网、链路本地地址。
# 域名按后缀匹配，IP / CIDR 按地址匹配。
DEFAULT_BYPASS_DOMAINS = [
    "localhost", "127.0.0.1", "::1", "0.0.0.0",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "fc00::/7", "fe80::/10", "local",
]
MAX_BYPASS_ENTRIES = 500
MAX_AUTO_RULES = 500
MAX_AUTO_DIRECT_RULES = 500
AUTO_RULE_REMARK = "自动学习：直连失败后改走默认代理出口"
AUTO_DIRECT_REMARK = "自动学习：直连成功，记录为直连分流"
# 分流规则里的保留出口名：始终指向当前的「默认代理出口」。
# 这样切换默认代理时，所有走代理的规则会一起跟着切换。
PROXY_ALIAS = "PROXY"
# 分流规则里的直连保留名：始终解析为当前配置的直连节点。
DIRECT_ALIAS = "DIRECT"

DEFAULT_CONFIG = {
    "proxy_listen": ":1080",
    "web_listen": ":8080",
    # 默认代理出口：未命中规则时先直连，直连失败才改走这里（自动学习）。
    "final_outbound": "DIRECT",
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0,
         "username": "", "password": "", "remark": "直连互联网"}
    ],
    "rules": [],
    "bypass_domains": list(DEFAULT_BYPASS_DOMAINS),
    "auto_learn": True,
    # 规则里指向代理节点的出口是否统一跟随「默认代理出口」。
    "follow_default_proxy": True,
    "web_username": "",
    "web_password": "",
    "test_target": DEFAULT_TEST_TARGET,
}

C = {}                                  # 当前生效配置
CONFIG_REV = 0                          # 配置版本号：每次保存/自动学习 +1
STATS = {"active": 0, "total": 0}

# hysteria 客户端二进制与运行时状态
HY_BIN      = os.environ.get("HYSTERIA_BIN", "hysteria")
HY_DIR      = os.path.join(DATA_DIR, "hysteria")
HY_BASE_PORT = 12700                    # 每节点本机 SOCKS5 端口起始值
HY_RESTART_INTERVAL = 10                # 秒：客户端重新拉起的最小间隔
hy_procs    = {}                        # node name -> subprocess.Popen
HY_LOCAL    = {}                        # node name -> 本机 SOCKS5 端口
hy_last_start = {}                      # node name -> 上次启动时间戳

# sing-box 客户端（VLESS / VMess / Hysteria2 / Trojan / Shadowsocks 等）
SB_BIN      = os.environ.get("SINGBOX_BIN", "sing-box")
SB_DIR      = os.path.join(DATA_DIR, "singbox")
SB_BASE_PORT = 12800                    # 每节点本机 SOCKS5 端口起始值
SB_RESTART_INTERVAL = 10                # 秒：sing-box 重新拉起的最小间隔
sb_procs    = {}                        # node name -> subprocess.Popen
SB_LOCAL    = {}                        # node name -> 本机 SOCKS5 端口
sb_last_start = {}                      # node name -> 上次启动时间戳

# 容器内把节点里的 127.0.0.1 / localhost 映射到宿主机别名（默认关闭）
HOST_ALIAS  = os.environ.get("HOST_ALIAS", "").strip()
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


# ------------------------------------------------------------------
# 配置
# ------------------------------------------------------------------
def load_config():
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            for k, v in DEFAULT_CONFIG.items():
                cfg.setdefault(k, v)
            if not isinstance(cfg.get("bypass_domains"), list):
                cfg["bypass_domains"] = list(DEFAULT_BYPASS_DOMAINS)
            if not isinstance(cfg.get("auto_learn"), bool):
                cfg["auto_learn"] = True
            if not isinstance(cfg.get("follow_default_proxy"), bool):
                cfg["follow_default_proxy"] = True
            for r in cfg.get("rules") or []:
                if not isinstance(r, dict) or not r.get("auto"):
                    continue
                kind = r.get("kind")
                r["kind"] = kind if kind in ("proxy", "direct") else "proxy"
                if not isinstance(r.get("fail_count"), int):
                    r["fail_count"] = 0
                if not isinstance(r.get("created_at"), (int, float)):
                    r["created_at"] = 0
            return cfg
        except Exception as e:
            print(f"[warn] 配置损坏，回退默认值: {e}", flush=True)
    return json.loads(json.dumps(DEFAULT_CONFIG))


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def parse_listen(s):
    s = (s or "").strip()
    if not s:
        raise ValueError("监听地址为空")
    if s.startswith(":"):
        return "", int(s[1:])
    host, _, port = s.rpartition(":")
    return host, int(port)


def parse_target(s):
    """解析测试目标：host:port、host 或完整 URL，返回 dict 或 None。"""
    s = (s or "").strip()
    if not s:
        return None
    try:
        if "://" in s:
            u = urlparse(s)
            scheme = (u.scheme or "").lower()
            if scheme not in ("http", "https") or not u.hostname:
                return None
            port = u.port or (443 if scheme == "https" else 80)
            if not (1 <= int(port) <= 65535):
                return None
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            return {"host": u.hostname, "port": int(port), "scheme": scheme, "path": path}

        # host[:port][/path]；不写端口时默认 443
        u = urlparse("//" + s)
        if not u.hostname:
            return None
        port = u.port or 443
        if not (1 <= int(port) <= 65535):
            return None
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        scheme = "https" if port == 443 else "http" if port == 80 else None
        return {"host": u.hostname, "port": int(port), "scheme": scheme, "path": path}
    except (ValueError, TypeError):
        return None


def test_target_lines(raw):
    """把 test_target 拆成多行目标；兼容字符串（每行一个）与字符串数组。"""
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [line.strip() for line in str(raw or "").splitlines() if line.strip()]


def find_outbound(name):
    for ob in C.get("outbounds", []):
        if ob.get("name") == name:
            return ob
    return None


# ------------------------------------------------------------------
# hysteria 客户端管理
# ------------------------------------------------------------------
def _safe_name(name):
    return "".join(c if c.isalnum() else "_" for c in str(name)) or "node"


def resolve_host(host):
    """HOST_ALIAS 非空时，把出站节点里的回环地址映射到宿主机别名。"""
    h = (host or "").strip()
    if HOST_ALIAS and h.lower() in LOOPBACK_HOSTS:
        return HOST_ALIAS
    return h


def build_hysteria_config(ob, local_port):
    """生成 Hysteria v1 客户端 JSON 配置。"""
    cfg = {
        "server": f"{resolve_host(ob['server'])}:{int(ob['port'])}",
        "auth_str": ob.get("auth", ""),
        "socks5": {"listen": f"127.0.0.1:{int(local_port)}"},
    }
    for k in ("obfs", "alpn", "protocol"):
        v = (ob.get(k) or "").strip()
        if v:
            cfg[k] = v
    if (ob.get("sni") or "").strip():
        cfg["server_name"] = ob["sni"].strip()
    if ob.get("insecure"):
        cfg["insecure"] = True
    if ob.get("up_mbps"):
        cfg["up_mbps"] = int(ob["up_mbps"])
    if ob.get("down_mbps"):
        cfg["down_mbps"] = int(ob["down_mbps"])
    return json.dumps(cfg, ensure_ascii=False, indent=2)


def _start_hysteria(name, ob, local_port):
    os.makedirs(HY_DIR, exist_ok=True)
    cfg_text = build_hysteria_config(ob, local_port)
    safe = _safe_name(name)
    cfg_path = os.path.join(HY_DIR, safe + ".json")
    log_path = os.path.join(HY_DIR, safe + ".log")

    # 内容未变且进程存活则复用
    try:
        with open(cfg_path, encoding="utf-8") as f:
            if f.read() == cfg_text:
                proc = hy_procs.get(name)
                if proc and proc.poll() is None:
                    return
    except FileNotFoundError:
        pass

    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(cfg_text)

    old = hy_procs.get(name)
    if old and old.poll() is None:
        try:
            old.terminate()
        except Exception:
            pass

    log = open(log_path, "ab")
    proc = subprocess.Popen(
        [HY_BIN, "-config", cfg_path, "client"],
        stdout=log, stderr=subprocess.STDOUT,
        close_fds=True,
    )
    hy_procs[name] = proc
    hy_last_start[name] = time.time()
    print(f"[hysteria] {name} -> {resolve_host(ob['server'])}:{ob['port']} (本地 SOCKS5 127.0.0.1:{local_port})", flush=True)


def hysteria_alive(name):
    """指定节点的 hysteria 客户端子进程是否存活。"""
    proc = hy_procs.get(name)
    return proc is not None and proc.poll() is None


def ensure_hysteria_running(name):
    """若指定节点的 hysteria 客户端已退出，则按最小间隔尝试重新拉起。"""
    if hysteria_alive(name):
        return
    if time.time() - hy_last_start.get(name, 0) < HY_RESTART_INTERVAL:
        return
    reconcile_hysteria()


async def hysteria_watchdog():
    """周期性检查 hysteria 客户端存活，已退出的自动拉起，实现自愈。"""
    while True:
        await asyncio.sleep(15)
        try:
            for ob in C.get("outbounds", []):
                if ob.get("type") == "hysteria" and not hysteria_alive(ob["name"]):
                    ensure_hysteria_running(ob["name"])
        except Exception as e:
            print(f"[hysteria] 看护检查失败: {e}", flush=True)


def reconcile_hysteria():
    """按当前配置 C 同步 hysteria 客户端子进程。"""
    global HY_LOCAL
    if not shutil.which(HY_BIN):
        HY_LOCAL = {}
        for name, proc in list(hy_procs.items()):
            try:
                proc.terminate()
            except Exception:
                pass
            del hy_procs[name]
        print(f"[hysteria] 警告：未找到二进制 {HY_BIN}，hysteria 节点将不可用", flush=True)
        return

    desired = {}
    idx = 0
    for ob in C.get("outbounds", []):
        if ob.get("type") == "hysteria":
            desired[ob["name"]] = (ob, HY_BASE_PORT + idx)
            idx += 1

    # 回收已删除/已改为非 hysteria 的节点
    for name in list(hy_procs):
        if name not in desired:
            try:
                hy_procs[name].terminate()
            except Exception:
                pass
            del hy_procs[name]

    for name, (ob, port) in desired.items():
        try:
            _start_hysteria(name, ob, port)
        except Exception as e:
            print(f"[hysteria] 启动节点 {name} 失败: {e}", flush=True)

    HY_LOCAL = {name: port for name, (ob, port) in desired.items()}


def stop_hysteria():
    for name, proc in list(hy_procs.items()):
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    hy_procs.clear()
    HY_LOCAL.clear()


# ------------------------------------------------------------------
# sing-box 客户端管理（VLESS / VMess / Trojan / Hysteria2 / Shadowsocks 等）
# ------------------------------------------------------------------
def _singbox_log_path(name):
    return os.path.join(SB_DIR, _safe_name(name) + ".log")


def _singbox_last_error(name):
    """读取 sing-box 日志最后一条错误，作为测试失败原因。"""
    try:
        with open(_singbox_log_path(name), "rb") as f:
            data = f.read()[-16384:].decode("utf-8", "replace")
        lines = [line.strip() for line in data.splitlines() if line.strip()]
        for line in reversed(lines):
            low = line.lower()
            if "fatal" in low or "error" in low or "failed" in low:
                return re.sub(r"\x1b\[[0-9;]*m", "", line)[-300:]
        return re.sub(r"\x1b\[[0-9;]*m", "", lines[-1])[-300:] if lines else ""
    except Exception:
        return ""


def _start_singbox(name, ob, local_port):
    outbound = parse_node_config(ob.get("config"))
    if HOST_ALIAS and outbound.get("server"):
        outbound["server"] = resolve_host(outbound["server"])
    cfg_text = json.dumps(
        build_singbox_config(outbound, local_port), ensure_ascii=False, indent=2)
    os.makedirs(SB_DIR, exist_ok=True)
    safe = _safe_name(name)
    cfg_path = os.path.join(SB_DIR, safe + ".json")
    log_path = _singbox_log_path(name)

    # 内容未变且进程存活则复用
    try:
        with open(cfg_path, encoding="utf-8") as f:
            if f.read() == cfg_text:
                proc = sb_procs.get(name)
                if proc and proc.poll() is None:
                    return
    except FileNotFoundError:
        pass

    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(cfg_text)

    old = sb_procs.get(name)
    if old and old.poll() is None:
        try:
            old.terminate()
        except Exception:
            pass

    log = open(log_path, "ab")
    proc = subprocess.Popen(
        [SB_BIN, "run", "-c", cfg_path],
        stdout=log, stderr=subprocess.STDOUT,
        close_fds=True,
    )
    sb_procs[name] = proc
    sb_last_start[name] = time.time()
    print(
        f"[singbox] {name} -> {outbound.get('type')} "
        f"{outbound.get('server')}:{outbound.get('server_port')} "
        f"(本地 SOCKS5 127.0.0.1:{local_port})",
        flush=True,
    )


def singbox_alive(name):
    proc = sb_procs.get(name)
    return proc is not None and proc.poll() is None


def ensure_singbox_running(name):
    if singbox_alive(name):
        return
    if time.time() - sb_last_start.get(name, 0) < SB_RESTART_INTERVAL:
        return
    reconcile_singbox()


async def singbox_watchdog():
    """周期性检查 sing-box 客户端存活，已退出的自动拉起。"""
    while True:
        await asyncio.sleep(15)
        try:
            for ob in C.get("outbounds", []):
                if ob.get("type") == "singbox" and not singbox_alive(ob["name"]):
                    ensure_singbox_running(ob["name"])
        except Exception as e:
            print(f"[singbox] 看护检查失败: {e}", flush=True)


def reconcile_singbox():
    """按当前配置 C 同步 sing-box 客户端子进程。"""
    global SB_LOCAL
    if not shutil.which(SB_BIN):
        SB_LOCAL = {}
        for name, proc in list(sb_procs.items()):
            try:
                proc.terminate()
            except Exception:
                pass
            del sb_procs[name]
        print(f"[singbox] 警告：未找到二进制 {SB_BIN}，sing-box 节点将不可用", flush=True)
        return

    desired = {}
    idx = 0
    for ob in C.get("outbounds", []):
        if ob.get("type") == "singbox":
            desired[ob["name"]] = (ob, SB_BASE_PORT + idx)
            idx += 1

    # 回收已删除/已改变类型的节点
    for name in list(sb_procs):
        if name not in desired:
            try:
                sb_procs[name].terminate()
            except Exception:
                pass
            del sb_procs[name]

    for name, (ob, port) in desired.items():
        try:
            _start_singbox(name, ob, port)
        except Exception as e:
            print(f"[singbox] 启动节点 {name} 失败: {e}", flush=True)

    SB_LOCAL = {name: port for name, (ob, port) in desired.items()}


def stop_singbox():
    for name, proc in list(sb_procs.items()):
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    sb_procs.clear()
    SB_LOCAL.clear()


# ------------------------------------------------------------------
# 规则匹配
# ------------------------------------------------------------------
def normalize_host(host):
    """统一主机名：去掉 IPv6 方括号与末尾点，统一小写。"""
    h = str(host or "").strip().rstrip(".")
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h.rstrip(".").lower()


def rule_match(rule, host):
    t = (rule.get("type") or "").lower()
    v = (rule.get("value") or "").strip().lower().rstrip(".")
    h = normalize_host(host)
    if t == "final":
        return True
    if t == "domain":
        return h == v
    if t == "domain-suffix":
        v = v.lstrip(".")
        return bool(v) and (h == v or h.endswith("." + v))
    if t == "domain-keyword":
        return bool(v) and v in h
    if t == "ip-cidr":
        try:
            ip = ipaddress.ip_address(h)
            return ip in ipaddress.ip_network(rule.get("value"), strict=False)
        except ValueError:
            return False
    return False


def match_bypass(host):
    """目标是否命中「绕过代理」列表。命中的流量始终直连，且不参与自动学习。"""
    h = normalize_host(host)
    if not h:
        return False
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        ip = None

    for raw in C.get("bypass_domains") or []:
        entry = normalize_host(raw).lstrip("*").lstrip(".")
        if not entry:
            continue
        if "/" in entry:
            try:
                if ip is not None and ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
            continue
        if ip is not None:
            try:
                if ip == ipaddress.ip_address(entry):
                    return True
            except ValueError:
                continue
            continue
        if h == entry or h.endswith("." + entry):
            return True
    return False


def find_direct_outbound():
    """找一个 direct 节点；配置里没有时返回一个内置直连出口。"""
    for ob in C.get("outbounds", []):
        if (ob.get("type") or "direct") == "direct":
            return ob
    return {"name": "DIRECT", "type": "direct", "server": "", "port": 0,
            "username": "", "password": "", "remark": "直连互联网"}


def default_proxy_outbound():
    """默认代理出口；未配置或指向 direct 时返回 None（自动学习不可用）。"""
    ob = find_outbound(C.get("final_outbound"))
    if not ob or (ob.get("type") or "direct") == "direct":
        return None
    return ob


def resolve_rule_outbound(value):
    """解析分流的出口。

    - `PROXY` 是保留值，始终解析为当前的默认代理出口；
    - `DIRECT` 是保留值，始终解析为当前配置的直连节点；
    - 开启 follow_default_proxy 时，规则里指向任意代理节点的出口也统一
      解析为默认代理出口，这样换默认代理时所有代理规则一起生效；
    - 规则明确指向直连节点时保持直连。

    默认代理出口缺失或为 DIRECT 时回退到直连。
    """
    name = str(value or "").strip()
    if name.upper() == PROXY_ALIAS:
        return default_proxy_outbound() or find_direct_outbound()
    if name.upper() == DIRECT_ALIAS:
        return find_direct_outbound()
    ob = find_outbound(name)
    if ob is None:
        # 跟随模式下，规则里指向的节点被删除/改名时，不要让规则失效，
        # 直接改走当前的默认代理出口。
        if C.get("follow_default_proxy", True):
            return default_proxy_outbound() or find_direct_outbound()
        return None
    if (ob.get("type") or "direct") != "direct" \
            and C.get("follow_default_proxy", True):
        return default_proxy_outbound() or find_direct_outbound()
    return ob


def select_outbound(host):
    """选择出站，返回 (outbound, meta)。

    匹配顺序：绕过列表（直连）→ 分流规则 → 兜底直连。
    meta["reason"] 为 bypass / rule / fallback。
    """
    if match_bypass(host):
        return find_direct_outbound(), {"reason": "bypass"}
    for r in C.get("rules", []):
        if not r.get("enabled", True):
            continue
        if rule_match(r, host):
            ob = resolve_rule_outbound(r.get("outbound"))
            if ob:
                return ob, {"reason": "rule", "rule": r}
    return find_direct_outbound(), {"reason": "fallback"}


def bump_config_rev():
    global CONFIG_REV
    CONFIG_REV += 1
    return CONFIG_REV


def auto_rule_count(kind=None):
    """自动规则数量；kind 为 proxy / direct 时只统计对应类型。"""
    n = 0
    for r in C.get("rules", []):
        if not r.get("auto"):
            continue
        if kind and (r.get("kind") or "proxy") != kind:
            continue
        n += 1
    return n


def build_learned_rule(host, outbound=PROXY_ALIAS, kind="proxy"):
    """把一次直连尝试的结果转成一条自动分流规则。

    kind=proxy：直连失败、代理成功，出口写 PROXY 保留值；
    kind=direct：直连成功，出口写 DIRECT 保留值。
    """
    h = normalize_host(host)
    try:
        ip = ipaddress.ip_address(h)
        rtype = "ip-cidr"
        value = f"{ip}/{32 if ip.version == 4 else 128}"
    except ValueError:
        rtype = "domain-suffix"
        value = h
    return {
        "id": "auto-" + secrets.token_hex(4),
        "type": rtype,
        "value": value,
        "outbound": outbound,
        "enabled": True,
        "auto": True,
        "kind": "direct" if kind == "direct" else "proxy",
        "fail_count": 0,
        "created_at": time.time(),
        "remark": AUTO_DIRECT_REMARK if kind == "direct" else AUTO_RULE_REMARK,
    }


LEARN_LOCK = asyncio.Lock()


async def learn_route(host, outbound=PROXY_ALIAS, kind="proxy"):
    """自动学习一条分流规则并持久化。

    kind=proxy：直连失败、默认代理连接成功；
    kind=direct：未命中规则且直连成功。
    """
    h = normalize_host(host)
    if not h or match_bypass(h):
        return False
    async with LEARN_LOCK:
        # 并发的同域名请求可能已经加过规则
        for r in C.get("rules", []):
            if r.get("enabled", True) and rule_match(r, h):
                return False
        limit = MAX_AUTO_DIRECT_RULES if kind == "direct" else MAX_AUTO_RULES
        if auto_rule_count(kind) >= limit:
            label = "直连" if kind == "direct" else "代理"
            print(f"[learn] {label}自动规则已达上限 {limit}，跳过 {h}", flush=True)
            return False

        rule = build_learned_rule(h, DIRECT_ALIAS if kind == "direct" else PROXY_ALIAS, kind)
        C.setdefault("rules", []).append(rule)
        bump_config_rev()
        try:
            save_config(C)
        except Exception as e:
            print(f"[learn] 规则已生效但写入配置失败: {e}", flush=True)
        if kind == "direct":
            print(f"[learn] {h} 直连成功，已添加直连规则 {rule['type']} {rule['value']}",
                  flush=True)
        else:
            print(f"[learn] {h} 直连失败，已添加规则 {rule['type']} {rule['value']} "
                  f"-> 默认代理出口 {outbound}", flush=True)
        return True


def is_auto_direct_rule(rule):
    return bool(rule) and bool(rule.get("auto")) \
        and (rule.get("kind") or "proxy") == "direct"


def record_direct_rule_failure(rule):
    """命中自动直连规则但连接失败时，给规则累加失败次数并持久化。"""
    rid = (rule or {}).get("id")
    target = None
    for r in C.get("rules", []):
        if (rid and r.get("id") == rid) or r is rule:
            target = r
            break
    if target is None:
        return
    target["fail_count"] = int(target.get("fail_count") or 0) + 1
    target["last_fail_at"] = time.time()
    bump_config_rev()
    try:
        save_config(C)
    except Exception as e:
        print(f"[learn] 失败次数已记录但写入配置失败: {e}", flush=True)
    print(f"[learn] 直连规则 {target.get('value')} 连接失败，累计 "
          f"{target['fail_count']} 次", flush=True)


# ------------------------------------------------------------------
# 出站握手
# ------------------------------------------------------------------
async def socks5_handshake(r, w, host, port, user, pwd):
    w.write(b"\x05\x02\x00\x02" if user else b"\x05\x01\x00")
    await w.drain()
    resp = await r.readexactly(2)
    if resp[1] == 0x02:
        u, p = user.encode(), pwd.encode()
        w.write(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
        await w.drain()
        if (await r.readexactly(2))[1] != 0:
            raise ConnectionError("SOCKS5 认证失败")
    elif resp[1] != 0x00:
        raise ConnectionError("SOCKS5 无可用认证方式")

    try:
        addr = b"\x01" + socket.inet_aton(host)
    except OSError:
        h = host.encode()
        addr = b"\x03" + bytes([len(h)]) + h
    w.write(b"\x05\x01\x00" + addr + struct.pack("!H", port))
    await w.drain()

    rep = await r.readexactly(4)
    if rep[1] != 0:
        raise ConnectionError(f"SOCKS5 连接被拒绝 (code={rep[1]})")
    atyp = rep[3]
    if atyp == 1:
        await r.readexactly(4)
    elif atyp == 3:
        await r.readexactly((await r.readexactly(1))[0])
    elif atyp == 4:
        await r.readexactly(16)
    await r.readexactly(2)


async def http_connect_handshake(r, w, host, port, user, pwd):
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if user:
        tok = base64.b64encode(f"{user}:{pwd}".encode()).decode()
        req += f"Proxy-Authorization: Basic {tok}\r\n"
    req += "\r\n"
    w.write(req.encode())
    await w.drain()
    line = await r.readline()
    if b" 200" not in line:
        raise ConnectionError("上游代理拒绝: " + line.decode("latin-1").strip())
    while True:
        l = await r.readline()
        if l in (b"\r\n", b"\n", b""):
            break


async def establish(ob, host, port):
    """按出站配置建立到 host:port 的隧道，返回 (reader, writer)。"""
    t = ob.get("type", "direct")
    if t == "direct":
        return await asyncio.open_connection(host, port)

    if t == "hysteria":
        lp = HY_LOCAL.get(ob["name"])
        if not lp or not hysteria_alive(ob["name"]):
            raise ConnectionError(
                f"hysteria 客户端未运行（上游 {ob['server']}:{ob['port']} 暂不可达或客户端启动失败）"
            )
        r, w = await asyncio.open_connection("127.0.0.1", lp)
        try:
            # 本地 hysteria 客户端暴露的 SOCKS5 默认无鉴权
            await socks5_handshake(r, w, host, port, "", "")
        except Exception:
            w.close()
            raise
        return r, w

    if t == "singbox":
        lp = SB_LOCAL.get(ob["name"])
        if not lp or not singbox_alive(ob["name"]):
            detail = _singbox_last_error(ob["name"])
            msg = "sing-box 客户端未运行（节点配置错误或上游不可达）"
            if detail:
                msg += f"：{detail}"
            raise ConnectionError(msg)
        r, w = await asyncio.open_connection("127.0.0.1", lp)
        try:
            # sing-box 的本地 SOCKS5 入站没有鉴权
            await socks5_handshake(r, w, host, port, "", "")
        except Exception:
            w.close()
            raise
        return r, w

    r, w = await asyncio.open_connection(resolve_host(ob["server"]), int(ob["port"]))
    try:
        if t == "socks5":
            await socks5_handshake(r, w, host, port, ob.get("username", ""), ob.get("password", ""))
        else:
            await http_connect_handshake(r, w, host, port, ob.get("username", ""), ob.get("password", ""))
    except Exception:
        w.close()
        raise
    return r, w


async def _connect(ob, host, port, timeout=15):
    return await asyncio.wait_for(establish(ob, host, port), timeout)


async def open_tunnel(host, port):
    """按分流规则建立隧道，返回 (reader, writer, outbound, error)。

    - 未命中规则时一律先直连；直连成功会学习一条直连规则；
    - 直连失败且开启自动学习时改走默认代理出口，成功后学习一条代理规则；
    - 命中自动直连规则但连接失败时，只累加该规则的失败次数。
    """
    target = normalize_host(host) or host
    ob, meta = select_outbound(target)

    if meta.get("reason") == "rule":
        try:
            r, w = await _connect(ob, target, port)
            return r, w, ob, None
        except Exception as direct_err:
            rule = meta.get("rule")
            if not is_auto_direct_rule(rule):
                return None, None, ob, f"{type(direct_err).__name__}: {direct_err}"
            # 自动学习的直连规则失败：记录失败次数，并临时改走默认代理出口。
            # 规则本身保持直连，失败次数用于在控制台观察线路稳定性。
            record_direct_rule_failure(rule)
            proxy = default_proxy_outbound() if C.get("auto_learn", True) else None
            if not proxy:
                return None, None, ob, f"{type(direct_err).__name__}: {direct_err}"
            print(f"[route] {target}:{port} 直连规则失败: "
                  f"{type(direct_err).__name__}: {direct_err}，改用默认代理出口 "
                  f"{proxy.get('name')}", flush=True)
            try:
                r, w = await _connect(proxy, target, port)
            except Exception as proxy_err:
                msg = (f"直连规则失败（{type(direct_err).__name__}: {direct_err}）；"
                       f"默认代理出口 {proxy.get('name')} 也失败"
                       f"（{type(proxy_err).__name__}: {proxy_err}）")
                return None, None, ob, msg
            return r, w, proxy, None

    if meta.get("reason") == "fallback" and C.get("auto_learn", True):
        proxy = default_proxy_outbound()
        try:
            r, w = await _connect(ob, target, port)
        except Exception as direct_err:
            print(f"[route] {target}:{port} 直连失败: "
                  f"{type(direct_err).__name__}: {direct_err}", flush=True)
            if not proxy:
                return None, None, ob, (f"直连失败（{type(direct_err).__name__}: "
                                        f"{direct_err}）；未配置默认代理出口")
            try:
                r, w = await _connect(proxy, target, port)
            except Exception as proxy_err:
                msg = (f"直连失败（{type(direct_err).__name__}: {direct_err}）；"
                       f"默认代理出口 {proxy.get('name')} 也失败"
                       f"（{type(proxy_err).__name__}: {proxy_err}）")
                return None, None, ob, msg
            await learn_route(target, proxy["name"], "proxy")
            return r, w, proxy, None
        await learn_route(target, (find_direct_outbound() or {}).get("name") or DIRECT_ALIAS,
                          "direct")
        return r, w, ob, None

    try:
        r, w = await _connect(ob, target, port)
        return r, w, ob, None
    except Exception as e:
        return None, None, ob, f"{type(e).__name__}: {e}"


async def pipe(src, dst):
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except Exception:
        pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


async def tunnel(client_r, client_w, host, port, ob):
    """建立隧道并双向转发。"""
    try:
        up_r, up_w = await asyncio.wait_for(establish(ob, host, port), 15)
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"
    await asyncio.gather(pipe(client_r, up_w), pipe(up_r, client_w))
    return up_r, up_w, None


# ------------------------------------------------------------------
# 入站：SOCKS5
# ------------------------------------------------------------------
async def handle_socks5(reader, writer, first):
    n = (await reader.readexactly(1))[0]
    await reader.readexactly(n)
    writer.write(b"\x05\x00")
    await writer.drain()

    req = await reader.readexactly(4)
    cmd, atyp = req[1], req[3]
    if atyp == 1:
        host = socket.inet_ntoa(await reader.readexactly(4))
    elif atyp == 3:
        host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
    elif atyp == 4:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    else:
        writer.close()
        return
    port = struct.unpack("!H", await reader.readexactly(2))[0]

    if cmd != 1:  # 只支持 CONNECT
        writer.write(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
        await writer.drain()
        writer.close()
        return

    STATS["total"] += 1
    STATS["active"] += 1
    try:
        up_r, up_w, ob, err = await open_tunnel(host, port)
        if err:
            print(f"[socks5] {host}:{port} 失败: {err}", flush=True)
            writer.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            return

        writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        await writer.drain()
        print(f"[socks5] {host}:{port} -> {ob['name']}", flush=True)
        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
    finally:
        STATS["active"] -= 1
        try:
            writer.close()
        except Exception:
            pass


# ------------------------------------------------------------------
# 入站：HTTP
# ------------------------------------------------------------------
async def read_http_head(reader, first):
    buf = first
    while b"\r\n\r\n" not in buf:
        chunk = await asyncio.wait_for(reader.read(4096), 30)
        if not chunk:
            raise ConnectionError("连接中断")
        buf += chunk
        if len(buf) > 128 * 1024:
            raise ValueError("请求头过大")

    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    parts = lines[0].decode("latin-1").split(" ")
    if len(parts) < 3:
        raise ValueError("非法请求行")
    headers = {}
    for line in lines[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
    return parts[0], parts[1], parts[2], headers, rest


async def handle_http(reader, writer, first):
    try:
        method, target, version, headers, rest = await read_http_head(reader, first)
    except Exception:
        try:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except Exception:
            pass
        writer.close()
        return

    is_connect = method.upper() == "CONNECT"

    # 解析目标
    if is_connect:
        host, _, p = target.rpartition(":")
        port, path = int(p), None
    elif target.startswith("http://") or target.startswith("https://"):
        u = urlparse(target)
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "https" else 80)
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
    else:
        h = headers.get("host", "")
        if h.startswith("["):
            host, _, p = h.partition("]")
            host = host[1:]
            port = int(p[1:]) if p.startswith(":") else 80
        elif h.count(":") == 1:
            host, _, p = h.partition(":")
            port = int(p) if p else 80
        else:
            host, port = h, 80
        path = target

    if not host:
        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    STATS["total"] += 1
    STATS["active"] += 1
    try:
        up_r, up_w, ob, err = await open_tunnel(host, port)
        if err:
            print(f"[http] {host}:{port} 失败: {err}", flush=True)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return

        if is_connect:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            print(f"[http] CONNECT {host}:{port} -> {ob['name']}", flush=True)
            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
            return

        # 普通 HTTP：经隧道后用 origin-form 转发
        print(f"[http] {method} {host}:{port}{path} -> {ob['name']}", flush=True)
        drop = {"proxy-connection", "proxy-authorization", "connection"}
        out = [f"{method} {path} HTTP/1.1"]
        for k, v in headers.items():
            if k.lower() not in drop:
                out.append(f"{k}: {v}")
        out.append("Connection: close")
        up_w.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))

        body = rest
        cl = headers.get("content-length")
        if cl:
            need = int(cl) - len(rest)
            while need > 0:
                chunk = await reader.read(need)
                if not chunk:
                    break
                body += chunk
                need -= len(chunk)
        up_w.write(body)
        await up_w.drain()

        while True:
            data = await up_r.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception as e:
        print(f"[http] 转发异常: {e}", flush=True)
    finally:
        STATS["active"] -= 1
        try:
            writer.close()
        except Exception:
            pass


async def handle_proxy(reader, writer):
    peer = writer.get_extra_info("peername")
    try:
        first = await asyncio.wait_for(reader.readexactly(1), 20)
    except Exception:
        writer.close()
        return

    try:
        if first == b"\x05":
            await handle_socks5(reader, writer, first)
        else:
            await handle_http(reader, writer, first)
    except Exception as e:
        print(f"[proxy] {peer} 处理异常: {type(e).__name__}: {e}", flush=True)
    finally:
        try:
            writer.close()
        except Exception:
            pass


# ------------------------------------------------------------------
# Web / API
# ------------------------------------------------------------------
def check_auth(headers):
    u, p = C.get("web_username") or "", C.get("web_password") or ""
    if not u and not p:
        return True
    ah = headers.get("authorization", "")
    if not ah.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(ah[6:]).decode("utf-8")
    except Exception:
        return False
    return secrets.compare_digest(raw.encode("utf-8"), f"{u}:{p}".encode("utf-8"))


async def send_json(writer, obj, status=200):
    body = json.dumps(obj, ensure_ascii=False).encode()
    writer.write(
        f"HTTP/1.1 {status} OK\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Cache-Control: no-store\r\n"
        f"Connection: close\r\n\r\n".encode() + body
    )
    await writer.drain()


async def send_raw(writer, status, ctype, body, extra=""):
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\n{extra}Connection: close\r\n\r\n".encode() + body
    )
    await writer.drain()


def fmt_uptime(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, s = divmod(sec, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


async def handle_web(reader, writer):
    global C
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20)
    except Exception:
        writer.close()
        return

    try:
        lines = head.split(b"\r\n")
        parts = lines[0].decode("latin-1").split(" ")
        method, path = parts[0].upper(), parts[1]
        headers = {}
        for line in lines[1:]:
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()

        body = b""
        cl = int(headers.get("content-length", 0) or 0)
        if cl:
            body = await reader.readexactly(cl)

        if not check_auth(headers):
            await send_raw(writer, "401 Unauthorized", "text/plain; charset=utf-8",
                           "需要认证".encode(),
                           'WWW-Authenticate: Basic realm="Proxy Console"\r\n')
            return

        route = path.split("?", 1)[0]

        # ---- 静态页面 ----
        if route in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as f:
                    html = f.read()
            except FileNotFoundError:
                await send_raw(writer, "500 Internal Server Error", "text/plain; charset=utf-8",
                               "index.html 未找到".encode())
                return
            await send_raw(writer, "200 OK", "text/html; charset=utf-8", html,
                           "Cache-Control: no-cache\r\n")
            return

        # ---- 读配置 ----
        if route == "/api/config" and method == "GET":
            await send_json(writer, C)
            return

        # ---- 写配置 ----
        if route == "/api/config" and method == "PUT":
            try:
                new = json.loads(body.decode("utf-8"))
            except Exception as e:
                await send_json(writer, {"error": f"JSON 解析失败: {e}"}, 400)
                return

            # 兼容旧版前端 / 脚本：缺少新字段时补默认值，避免保存时清空绕过列表
            new.setdefault("bypass_domains", list(DEFAULT_BYPASS_DOMAINS))
            new.setdefault("auto_learn", True)
            new.setdefault("follow_default_proxy", True)

            err = validate_config(new)
            if err:
                await send_json(writer, {"error": err}, 400)
                return

            restart = (new.get("proxy_listen") != C.get("proxy_listen") or
                       new.get("web_listen") != C.get("web_listen"))
            try:
                save_config(new)
            except Exception as e:
                await send_json(writer, {"error": f"写入失败: {e}"}, 500)
                return

            C = new
            bump_config_rev()
            reconcile_hysteria()
            reconcile_singbox()
            print("[web] 配置已更新并持久化", flush=True)
            await send_json(writer, {"ok": True, "restart_required": restart,
                                     "config_rev": CONFIG_REV})
            return

        # ---- 状态 ----
        if route == "/api/status" and method == "GET":
            await send_json(writer, {
                "running": True,
                "proxy_listen": C.get("proxy_listen"),
                "web_listen": C.get("web_listen"),
                "connections": STATS["active"],
                "total_connections": STATS["total"],
                "uptime": fmt_uptime(time.time() - START_TIME),
                "config_rev": CONFIG_REV,
                "auto_rules": auto_rule_count(),
                "auto_proxy_rules": auto_rule_count("proxy"),
                "auto_direct_rules": auto_rule_count("direct"),
            })
            return

        # ---- 连通性测试 ----
        if route == "/api/test" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            result = await test_outbound(req.get("outbound", ""))
            await send_json(writer, result)
            return

        await send_raw(writer, "404 Not Found", "text/plain; charset=utf-8", b"Not Found")
    except Exception as e:
        print(f"[web] 处理异常: {type(e).__name__}: {e}", flush=True)
    finally:
        try:
            writer.close()
        except Exception:
            pass


def validate_config(cfg):
    if not isinstance(cfg, dict):
        return "配置必须是对象"
    try:
        parse_listen(cfg.get("proxy_listen", ""))
        parse_listen(cfg.get("web_listen", ""))
    except Exception as e:
        return f"监听地址不合法: {e}"

    tt_lines = test_target_lines(cfg.get("test_target"))
    if len(tt_lines) > MAX_TEST_TARGETS:
        return f"测试目标最多 {MAX_TEST_TARGETS} 个"
    for line in tt_lines:
        if not parse_target(line):
            return f"测试目标格式不合法：{line}（示例：www.youtube.com:443 或 https://www.youtube.com/）"

    if not isinstance(cfg.get("auto_learn", True), bool):
        return "auto_learn 必须是布尔值"
    if not isinstance(cfg.get("follow_default_proxy", True), bool):
        return "follow_default_proxy 必须是布尔值"

    bypass = cfg.get("bypass_domains", [])
    if not isinstance(bypass, list):
        return "绕过代理列表必须是数组"
    if len(bypass) > MAX_BYPASS_ENTRIES:
        return f"绕过代理列表最多 {MAX_BYPASS_ENTRIES} 条"
    for entry in bypass:
        if not isinstance(entry, str) or not entry.strip():
            return "绕过代理列表中存在空条目"
        e = entry.strip()
        if len(e) > 255:
            return f"绕过代理条目过长: {e[:40]}…"
        if "://" in e or any(c.isspace() for c in e):
            return f"绕过代理条目不合法: {e}"
        if "/" in e:
            try:
                ipaddress.ip_network(e, strict=False)
            except ValueError:
                return f"绕过代理的 IP 段不合法: {e}"
        else:
            try:
                ipaddress.ip_address(e)
            except ValueError:
                if not re.fullmatch(r"[a-z0-9.*_-]+", e.lower()):
                    return f"绕过代理条目不合法: {e}"

    obs = cfg.get("outbounds")
    if not isinstance(obs, list) or not obs:
        return "至少需要一个出站节点"

    names = set()
    for ob in obs:
        n = (ob.get("name") or "").strip()
        if not n:
            return "节点名称不能为空"
        if n in names:
            return f"节点名称重复: {n}"
        if n.upper() == PROXY_ALIAS:
            return f"{PROXY_ALIAS} 是保留出口名，请换一个节点名称"
        names.add(n)
        t = ob.get("type", "direct")
        if t not in ("direct", "http", "socks5", "hysteria", "singbox"):
            return f"节点 {n} 的类型不合法"
        if t == "singbox":
            raw = (ob.get("config") or "").strip()
            if not raw:
                return f"节点 {n} 缺少分享链接或 sing-box 出站配置"
            if len(raw) > 65536:
                return f"节点 {n} 的配置过长"
            try:
                parse_node_config(raw)
            except Exception as e:
                return f"节点 {n} 配置不合法: {e}"
            continue
        if t != "direct":
            if not ob.get("server"):
                return f"节点 {n} 缺少服务器地址"
            try:
                p = int(ob.get("port", 0))
                if not (1 <= p <= 65535):
                    raise ValueError
            except Exception:
                return f"节点 {n} 端口不合法"
            if t == "hysteria":
                if not (ob.get("auth") or "").strip():
                    return f"节点 {n} 缺少 hysteria 认证口令 (auth)"
                if ob.get("protocol") and ob["protocol"] not in ("udp", "wechat-video", "faketcp"):
                    return f"节点 {n} 的协议 protocol 不合法"
                for k in ("up_mbps", "down_mbps"):
                    v = ob.get(k)
                    if v in (None, ""):
                        continue
                    try:
                        if float(v) < 0:
                            raise ValueError
                    except (TypeError, ValueError):
                        return f"节点 {n} 的 {k} 不合法"

    if cfg.get("final_outbound") not in names:
        return "默认代理出口指向了不存在的节点"

    if not isinstance(cfg.get("rules"), list):
        return "rules 必须是数组"
    for r in cfg.get("rules", []):
        outbound = r.get("outbound")
        ob_name = str(outbound or "").strip()
        if ob_name.upper() not in (PROXY_ALIAS, DIRECT_ALIAS) and ob_name not in names:
            return f"规则 {r.get('value') or r.get('type')} 指向了不存在的节点"
        if r.get("type") != "final" and not (r.get("value") or "").strip():
            return "规则匹配值不能为空"
    return None


def _hysteria_last_error(name):
    """读取节点 hysteria 日志中最近一条错误/致命信息，用作测试失败时的真实原因。"""
    try:
        log_path = os.path.join(HY_DIR, _safe_name(name) + ".log")
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            text = f.read().decode("utf-8", "ignore")
        fallback = ""
        for line in reversed(text.splitlines()):
            if "[ERRO]" not in line and "[FATA]" not in line:
                continue
            line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            m = re.search(r"\[error:([^\]]*)\]", line)
            if m:
                return m.group(1).strip()
            if not fallback:
                fallback = line.rsplit("]", 1)[-1].strip()[:160]
        return fallback
    except Exception:
        pass
    return ""


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


async def _http_status_probe(reader, writer, target, timeout=8):
    """在已建立的隧道里做一次真实的 HTTP(S) 请求，返回状态码。

    仅测试 TCP 连接会产生误报：很多代理会先返回连接成功，等真正转发时才断开。
    """
    host = target["host"]
    port = target["port"]
    path = target["path"] or "/"
    host_disp = f"[{host}]" if ":" in host else host
    host_header = host_disp if port in (80, 443) else f"{host_disp}:{port}"
    req = (
        f"HEAD {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        "User-Agent: ProxyConsole-Test\r\n"
        "Accept: */*\r\n"
        "Connection: close\r\n\r\n"
    ).encode("latin-1", "replace")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    def left():
        return max(0.1, deadline - loop.time())

    def parse_status(line):
        if not line.startswith(b"HTTP/"):
            raise ConnectionError(f"未收到 HTTP 响应：{line[:80]!r}")
        parts = line.split()
        if len(parts) < 2 or not parts[1].isdigit():
            raise ConnectionError(f"HTTP 状态行异常：{line[:80]!r}")
        return int(parts[1])

    if target.get("scheme") != "https":
        writer.write(req)
        await writer.drain()
        return parse_status(await asyncio.wait_for(reader.readline(), left()))

    # 在已有的 asyncio 隧道上手工完成 TLS 握手，不校验证书（只验证链路是否真的能通）
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    sslobj = ctx.wrap_bio(
        incoming, outgoing, server_side=False,
        server_hostname=None if _is_ip(host) else host,
    )

    async def flush_out():
        data = outgoing.read()
        if data:
            writer.write(data)
            await writer.drain()

    async def feed_in():
        data = await asyncio.wait_for(reader.read(65536), left())
        if not data:
            raise ConnectionError("TLS 握手失败：上游关闭了连接")
        incoming.write(data)

    while True:
        try:
            sslobj.do_handshake()
            break
        except ssl.SSLWantReadError:
            await flush_out()
            await feed_in()
        except ssl.SSLWantWriteError:
            await flush_out()
    await flush_out()

    try:
        sslobj.write(req)
    except ssl.SSLWantWriteError:
        await flush_out()
        sslobj.write(req)
    await flush_out()

    buf = b""
    while b"\r\n" not in buf and len(buf) < 16384:
        try:
            chunk = sslobj.read(4096)
        except ssl.SSLWantReadError:
            await feed_in()
            continue
        except ssl.SSLWantWriteError:
            await flush_out()
            continue
        if not chunk:
            break
        buf += chunk
    return parse_status(buf.split(b"\r\n", 1)[0])


def describe_test_error(ob, e):
    if ob.get("type") == "hysteria":
        if not hysteria_alive(ob["name"]):
            detail = _hysteria_last_error(ob["name"])
            lp = HY_LOCAL.get(ob["name"])
            msg = (f"hysteria 节点不可用：本地 SOCKS5 127.0.0.1:{lp or '?'} 未监听，"
                   f"上游 {resolve_host(ob['server'])}:{ob['port']} 可能不可达")
            if detail:
                msg += f"（{detail}）"
            return msg
        return f"hysteria 本地客户端已运行，但访问测试目标失败：{e}"
    if ob.get("type") == "singbox":
        if not singbox_alive(ob["name"]):
            detail = _singbox_last_error(ob["name"])
            msg = "sing-box 节点不可用：客户端未运行（配置错误或上游不可达）"
            if detail:
                msg += f"（{detail}）"
            return msg
        return f"sing-box 本地客户端已运行，但访问测试目标失败：{e}"
    if isinstance(e, ssl.SSLError):
        return f"TLS 连接失败：{e}"
    if isinstance(e, asyncio.TimeoutError):
        return "连接超时：目标或上游在限定时间内无响应"
    if isinstance(e, (ConnectionError, OSError)):
        return f"连接失败：{e}"
    return f"{type(e).__name__}: {e}"


def _managed_alive(ob):
    t = ob.get("type")
    if t == "hysteria":
        return hysteria_alive(ob["name"])
    if t == "singbox":
        return singbox_alive(ob["name"])
    return False


async def _test_one_target(ob, target, managed):
    """测试单个目标；异常也转成结果对象，避免影响其他目标。"""
    label = target.get("target") or f"{target['host']}:{target['port']}"
    t0 = time.time()
    w = None
    last_err = None
    try:
        # 客户端刚拉起时可能仍在与上游握手、本地 SOCKS5 尚未监听，故做几次重试
        for _ in range(3 if managed else 1):
            try:
                if ob.get("type", "direct") == "direct":
                    r, w = await asyncio.wait_for(
                        asyncio.open_connection(target["host"], target["port"]), 6)
                else:
                    r, w = await asyncio.wait_for(
                        establish(ob, target["host"], target["port"]), 6)
                break
            except Exception as e:
                last_err = e
                if managed and _managed_alive(ob):
                    await asyncio.sleep(2)
                else:
                    break

        if w is None:
            raise last_err if last_err else ConnectionError("连接失败")

        # 对 HTTP(S) 目标再做一次真实请求，避免只建立 TCP 就误报“连通正常”
        http_status = None
        if target.get("scheme"):
            http_status = await _http_status_probe(r, w, target)

        return {
            "target": label,
            "ok": True,
            "host": target["host"],
            "port": target["port"],
            "latency_ms": int((time.time() - t0) * 1000),
            "http_status": http_status,
        }
    except Exception as e:
        return {
            "target": label,
            "ok": False,
            "host": target["host"],
            "port": target["port"],
            "latency_ms": int((time.time() - t0) * 1000),
            "error": describe_test_error(ob, e),
        }
    finally:
        if w:
            try:
                w.close()
            except Exception:
                pass


async def test_outbound(name):
    ob = find_outbound(name)
    if not ob:
        return {"ok": False, "error": "节点不存在", "results": []}

    raw = C.get("test_target") or os.environ.get("TEST_TARGET") or DEFAULT_TEST_TARGET
    lines = test_target_lines(raw) or [DEFAULT_TEST_TARGET]
    if len(lines) > MAX_TEST_TARGETS:
        return {"ok": False, "error": f"测试目标最多 {MAX_TEST_TARGETS} 个", "results": []}

    kind = ob.get("type", "direct")
    managed = kind in ("hysteria", "singbox")
    if kind == "hysteria":
        ensure_hysteria_running(ob["name"])
    elif kind == "singbox":
        ensure_singbox_running(ob["name"])

    async def run_line(line):
        target = parse_target(line)
        if not target:
            return {
                "target": line,
                "ok": False,
                "latency_ms": 0,
                "error": "测试目标格式不合法（示例：www.youtube.com:443 或 https://www.youtube.com/）",
            }
        target["target"] = line
        return await _test_one_target(ob, target, managed)

    t0 = time.time()
    results = await asyncio.gather(*[run_line(line) for line in lines])
    resp = {
        "ok": all(r["ok"] for r in results),
        "results": results,
        "latency_ms": int((time.time() - t0) * 1000),
    }
    # 单目标时保留旧版字段，兼容已有调用方
    if len(results) == 1:
        r0 = results[0]
        if r0["ok"]:
            resp["http_status"] = r0.get("http_status")
        else:
            resp["error"] = r0.get("error", "")
    return resp


# ------------------------------------------------------------------
# 启动
# ------------------------------------------------------------------
async def main():
    global C
    C = load_config()
    reconcile_hysteria()
    reconcile_singbox()
    watchdog = asyncio.create_task(hysteria_watchdog())
    sb_watchdog = asyncio.create_task(singbox_watchdog())

    wh, wp = parse_listen(C["web_listen"])
    ph, pp = parse_listen(C["proxy_listen"])

    web_srv   = await asyncio.start_server(handle_web,   wh, wp)
    proxy_srv = await asyncio.start_server(handle_proxy, ph, pp)

    print("=" * 52, flush=True)
    print("  Proxy Console", flush=True)
    print(f"  控制台   http://0.0.0.0:{wp}", flush=True)
    print(f"  代理端口 {C['proxy_listen']}  (HTTP + SOCKS5 混合)", flush=True)
    print("  兜底出口 DIRECT（未命中规则一律直连）", flush=True)
    print(f"  默认代理 {C.get('final_outbound')}"
          f"（自动学习 {'开启' if C.get('auto_learn', True) else '关闭'}："
          f"直连成功记直连规则，失败改走代理）", flush=True)
    print(f"  代理规则跟随默认出口 "
          f"{'开启' if C.get('follow_default_proxy', True) else '关闭'}", flush=True)
    print(f"  自动规则 代理 {auto_rule_count('proxy')} 条 / "
          f"直连 {auto_rule_count('direct')} 条", flush=True)
    print(f"  配置版本 rev={CONFIG_REV}", flush=True)
    print(f"  配置文件 {CONFIG_PATH}", flush=True)
    if HOST_ALIAS:
        print(f"  回环上游映射 127.0.0.1 -> {HOST_ALIAS}", flush=True)
    hy_count = sum(1 for o in C.get("outbounds", []) if o.get("type") == "hysteria")
    if hy_count:
        print(f"  hysteria 节点 {hy_count} 个（内置客户端运行中）", flush=True)
    sb_count = sum(1 for o in C.get("outbounds", []) if o.get("type") == "singbox")
    if sb_count:
        print(f"  sing-box 节点 {sb_count} 个（VLESS / VMess / Hysteria2 等）", flush=True)
    if C.get("web_username"):
        print(f"  控制台认证 已启用 ({C['web_username']})", flush=True)
    print("=" * 52, flush=True)

    loop = asyncio.get_running_loop()
    stop = loop.create_future()
    for sig in ("SIGINT", "SIGTERM"):
        try:
            import signal
            loop.add_signal_handler(getattr(signal, sig),
                                    lambda: stop.done() or stop.set_result(None))
        except (NotImplementedError, AttributeError):
            pass

    try:
        await stop
    finally:
        print("\n[main] 正在关闭…", flush=True)
        watchdog.cancel()
        sb_watchdog.cancel()
        stop_hysteria()
        stop_singbox()
        web_srv.close()
        proxy_srv.close()
        await web_srv.wait_closed()
        await proxy_srv.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass