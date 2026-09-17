#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Proxy Console 后端
  · 混合入站代理（HTTP CONNECT + SOCKS5）跑在 proxy_listen
  · Web 控制台 / API 跑在 web_listen
  · 配置持久化到 DATA_DIR/config.json
仅依赖 Python 3.9+ 标准库。
"""
import asyncio, base64, ipaddress, json, os, secrets, shutil, socket, struct, subprocess, time
from urllib.parse import urlparse

DATA_DIR    = os.environ.get("DATA_DIR", "/data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
INDEX_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
START_TIME  = time.time()
DEFAULT_TEST_TARGET = "1.1.1.1:443"

DEFAULT_CONFIG = {
    "proxy_listen": ":1080",
    "web_listen": ":8080",
    "final_outbound": "DIRECT",
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0,
         "username": "", "password": "", "remark": "直连互联网"}
    ],
    "rules": [],
    "web_username": "",
    "web_password": "",
    "test_target": DEFAULT_TEST_TARGET,
}

C = {}                                  # 当前生效配置
STATS = {"active": 0, "total": 0}

# hysteria 客户端二进制与运行时状态
HY_BIN      = os.environ.get("HYSTERIA_BIN", "hysteria")
HY_DIR      = os.path.join(DATA_DIR, "hysteria")
HY_BASE_PORT = 12700                    # 每节点本机 SOCKS5 端口起始值
hy_procs    = {}                        # node name -> subprocess.Popen
HY_LOCAL    = {}                        # node name -> 本机 SOCKS5 端口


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


def parse_test_target():
    """返回连通性测试的目标 (host, port)，取自配置，可被环境变量覆盖，解析失败回退默认。"""
    s = (C.get("test_target") or os.environ.get("TEST_TARGET") or DEFAULT_TEST_TARGET).strip()
    host, _, port = s.rpartition(":")
    if not host:
        host, _, port = DEFAULT_TEST_TARGET.rpartition(":")
    try:
        port = int(port)
        if not (1 <= port <= 65535):
            raise ValueError
    except Exception:
        host, _, port = DEFAULT_TEST_TARGET.rpartition(":")
        port = int(port)
    return host.strip(), port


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


def build_hysteria_config(ob, local_port):
    """生成 Hysteria v1 客户端 JSON 配置。"""
    cfg = {
        "server": f"{ob['server']}:{int(ob['port'])}",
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
    print(f"[hysteria] {name} -> {ob['server']}:{ob['port']} (本地 SOCKS5 127.0.0.1:{local_port})", flush=True)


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
# 规则匹配
# ------------------------------------------------------------------
def rule_match(rule, host):
    t = (rule.get("type") or "").lower()
    v = (rule.get("value") or "").lower()
    h = (host or "").lower()
    if t == "final":
        return True
    if t == "domain":
        return h == v
    if t == "domain-suffix":
        return h == v or h.endswith("." + v)
    if t == "domain-keyword":
        return bool(v) and v in h
    if t == "ip-cidr":
        try:
            return ipaddress.ip_address(host) in ipaddress.ip_network(rule.get("value"), strict=False)
        except ValueError:
            return False
    return False


def select_outbound(host):
    for r in C.get("rules", []):
        if not r.get("enabled", True):
            continue
        if rule_match(r, host):
            ob = find_outbound(r.get("outbound"))
            if ob:
                return ob
    return find_outbound(C.get("final_outbound")) or DEFAULT_CONFIG["outbounds"][0]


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
        if not lp:
            raise ConnectionError("hysteria 客户端未运行（二进制缺失或启动失败）")
        r, w = await asyncio.open_connection("127.0.0.1", lp)
        try:
            # 本地 hysteria 客户端暴露的 SOCKS5 默认无鉴权
            await socks5_handshake(r, w, host, port, "", "")
        except Exception:
            w.close()
            raise
        return r, w

    r, w = await asyncio.open_connection(ob["server"], int(ob["port"]))
    try:
        if t == "socks5":
            await socks5_handshake(r, w, host, port, ob.get("username", ""), ob.get("password", ""))
        else:
            await http_connect_handshake(r, w, host, port, ob.get("username", ""), ob.get("password", ""))
    except Exception:
        w.close()
        raise
    return r, w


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

    ob = select_outbound(host)
    STATS["total"] += 1
    STATS["active"] += 1
    try:
        try:
            up_r, up_w = await asyncio.wait_for(establish(ob, host, port), 15)
        except Exception as e:
            print(f"[socks5] {host}:{port} via {ob['name']} 失败: {e}", flush=True)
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

    ob = select_outbound(host)
    STATS["total"] += 1
    STATS["active"] += 1
    try:
        try:
            up_r, up_w = await asyncio.wait_for(establish(ob, host, port), 15)
        except Exception as e:
            print(f"[http] {host}:{port} via {ob['name']} 失败: {e}", flush=True)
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
    return secrets.compare_digest(raw, f"{u}:{p}")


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
            reconcile_hysteria()
            print("[web] 配置已更新并持久化", flush=True)
            await send_json(writer, {"ok": True, "restart_required": restart})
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
        names.add(n)
        t = ob.get("type", "direct")
        if t not in ("direct", "http", "socks5", "hysteria"):
            return f"节点 {n} 的类型不合法"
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
        return "默认出口指向了不存在的节点"

    for r in cfg.get("rules", []):
        if r.get("outbound") not in names:
            return f"规则 {r.get('value') or r.get('type')} 指向了不存在的节点"
        if r.get("type") != "final" and not (r.get("value") or "").strip():
            return "规则匹配值不能为空"
    return None


async def test_outbound(name):
    ob = find_outbound(name)
    if not ob:
        return {"ok": False, "error": "节点不存在"}
    target = parse_test_target()
    t0 = time.time()
    w = None
    try:
        if ob.get("type", "direct") == "direct":
            r, w = await asyncio.wait_for(asyncio.open_connection(*target), 6)
        else:
            r, w = await asyncio.wait_for(establish(ob, *target), 6)
        return {"ok": True, "latency_ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if w:
            try:
                w.close()
            except Exception:
                pass


# ------------------------------------------------------------------
# 启动
# ------------------------------------------------------------------
async def main():
    global C
    C = load_config()
    reconcile_hysteria()

    wh, wp = parse_listen(C["web_listen"])
    ph, pp = parse_listen(C["proxy_listen"])

    web_srv   = await asyncio.start_server(handle_web,   wh, wp)
    proxy_srv = await asyncio.start_server(handle_proxy, ph, pp)

    print("=" * 52, flush=True)
    print("  Proxy Console", flush=True)
    print(f"  控制台   http://0.0.0.0:{wp}", flush=True)
    print(f"  代理端口 {C['proxy_listen']}  (HTTP + SOCKS5 混合)", flush=True)
    print(f"  默认出口 {C.get('final_outbound')}", flush=True)
    print(f"  配置文件 {CONFIG_PATH}", flush=True)
    hy_count = sum(1 for o in C.get("outbounds", []) if o.get("type") == "hysteria")
    if hy_count:
        print(f"  hysteria 节点 {hy_count} 个（内置客户端运行中）", flush=True)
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
        stop_hysteria()
        web_srv.close()
        proxy_srv.close()
        await web_srv.wait_closed()
        await proxy_srv.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass