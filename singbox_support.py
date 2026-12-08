# -*- coding: utf-8 -*-
"""把常见代理分享链接转换成 sing-box 出站配置。

支持：
  - vless:// / vmess:// / trojan:// / hysteria2:// / hy2:// / ss://
  - 直接粘贴一个 sing-box outbound JSON 对象

只生成单个 outbound；进程管理、SOCKS5 入站和路由由 main.py 负责。
"""
import base64
import json
from urllib.parse import urlsplit, parse_qs, unquote, quote


def _q(q, key, default=""):
    return (q.get(key) or [default])[0].strip()


def _yes(q, key):
    return _q(q, key).lower() in ("1", "true", "yes", "on")


def _int_port(value, default=None):
    if value in (None, ""):
        if default is not None:
            return default
        raise ValueError("缺少端口")
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"端口不合法: {value!r}")
    if not 1 <= port <= 65535:
        raise ValueError(f"端口不合法: {port}")
    return port


def _b64decode(text):
    s = str(text or "").strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s, validate=False)
    except Exception as e:
        raise ValueError(f"base64 解码失败: {e}")


def _split_alpn(value):
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


VALID_UTLS = {
    "chrome", "firefox", "safari", "ios", "android", "edge",
    "360", "qq", "random", "randomized",
}


def _utls_fp(fp):
    """Xray 里常见的 unsafe/golang 等指纹 sing-box 不认识，映射到可用值。"""
    fp = (fp or "").strip().lower()
    if not fp:
        return ""
    return fp if fp in VALID_UTLS else "chrome"


def _tls(security, q, host):
    security = (security or "none").lower()
    if security in ("none", ""):
        return None
    tls = {"enabled": True, "server_name": _q(q, "sni") or _q(q, "host") or host}
    if security == "reality":
        pbk = _q(q, "pbk")
        if not pbk:
            raise ValueError("Reality 链接缺少 pbk（公钥）")
        tls["reality"] = {
            "enabled": True,
            "public_key": pbk,
            "short_id": _q(q, "sid"),
        }
    fp = _utls_fp(_q(q, "fp"))
    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    alpn = _split_alpn(_q(q, "alpn"))
    if alpn:
        tls["alpn"] = alpn
    if _yes(q, "allowInsecure") or _yes(q, "insecure"):
        tls["insecure"] = True
    return tls


def _transport(net, q, host):
    net = (net or "tcp").lower()
    if net in ("tcp", "none", ""):
        return None
    if net == "ws":
        tr = {"type": "ws", "path": _q(q, "path", "/") or "/"}
        h = _q(q, "host") or host
        if h:
            tr["headers"] = {"Host": h}
        ed = _q(q, "ed")
        if ed.isdigit() and int(ed) > 0:
            tr["max_early_data"] = int(ed)
            tr["early_data_header_name"] = "Sec-WebSocket-Protocol"
        return tr
    if net == "grpc":
        return {
            "type": "grpc",
            "service_name": _q(q, "serviceName") or _q(q, "path") or "",
        }
    if net in ("http", "h2"):
        tr = {"type": "http", "path": _q(q, "path", "/") or "/"}
        h = _q(q, "host")
        if h:
            tr["host"] = [x.strip() for x in h.split(",") if x.strip()]
        return tr
    raise ValueError(f"不支持的传输类型: {net}")


def _finish(outbound):
    if not isinstance(outbound, dict) or not outbound.get("type"):
        raise ValueError("出站配置缺少 type")
    ob = dict(outbound)
    ob["tag"] = "proxy"
    return ob


def parse_vless(link):
    u = urlsplit(link)
    if not u.hostname or not u.username:
        raise ValueError("VLESS 链接缺少 uuid 或服务器地址")
    q = parse_qs(u.query, keep_blank_values=True)
    host = u.hostname
    ob = {
        "type": "vless",
        "server": host,
        "server_port": _int_port(u.port, 443),
        "uuid": unquote(u.username),
    }
    flow = _q(q, "flow")
    if flow:
        ob["flow"] = flow
    tls = _tls(_q(q, "security", "none"), q, host)
    if tls:
        ob["tls"] = tls
    tr = _transport(_q(q, "type", "tcp"), q, host)
    if tr:
        ob["transport"] = tr
    pe = _q(q, "packetEncoding") or _q(q, "packet_encoding")
    if pe:
        ob["packet_encoding"] = pe
    return _finish(ob)


def parse_vmess(link):
    raw = link.split("://", 1)[1].split("#", 1)[0].strip()
    try:
        data = _b64decode(raw).decode("utf-8")
        j = json.loads(data)
    except Exception as e:
        raise ValueError(f"VMess 链接解析失败（仅支持 base64(JSON) 格式）: {e}")
    if not isinstance(j, dict):
        raise ValueError("VMess 链接内容不是 JSON 对象")

    host = (j.get("add") or j.get("server") or "").strip()
    uuid = (j.get("id") or "").strip()
    if not host or not uuid:
        raise ValueError("VMess 链接缺少 add/id")
    port = _int_port(j.get("port"), 443)
    ob = {
        "type": "vmess",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "security": (j.get("scy") or "auto").strip(),
    }
    aid = j.get("aid")
    if aid not in (None, ""):
        try:
            ob["alter_id"] = int(aid)
        except (TypeError, ValueError):
            raise ValueError(f"VMess alterId 不合法: {aid!r}")

    tls_flag = str(j.get("tls") or "").lower()
    if tls_flag in ("tls", "reality", "1", "true"):
        tls = {"enabled": True, "server_name": (j.get("sni") or j.get("host") or host).strip()}
        alpn = _split_alpn(j.get("alpn"))
        if alpn:
            tls["alpn"] = alpn
        fp = _utls_fp(j.get("fp"))
        if fp:
            tls["utls"] = {"enabled": True, "fingerprint": fp}
        if tls_flag == "reality":
            pbk = (j.get("pbk") or "").strip()
            if pbk:
                tls["reality"] = {
                    "enabled": True,
                    "public_key": pbk,
                    "short_id": (j.get("sid") or "").strip(),
                }
        ob["tls"] = tls

    net = (j.get("net") or "tcp").lower()
    if net == "ws":
        tr = {"type": "ws", "path": (j.get("path") or "/").strip() or "/"}
        h = (j.get("host") or "").strip()
        if h:
            tr["headers"] = {"Host": h}
        ob["transport"] = tr
    elif net == "grpc":
        ob["transport"] = {
            "type": "grpc",
            "service_name": (j.get("path") or j.get("serviceName") or "").strip(),
        }
    elif net in ("http", "h2"):
        tr = {"type": "http", "path": (j.get("path") or "/").strip() or "/"}
        h = (j.get("host") or "").strip()
        if h:
            tr["host"] = [x.strip() for x in h.split(",") if x.strip()]
        ob["transport"] = tr
    return _finish(ob)


def parse_trojan(link):
    u = urlsplit(link)
    if not u.hostname or not u.username:
        raise ValueError("Trojan 链接缺少密码或服务器地址")
    q = parse_qs(u.query, keep_blank_values=True)
    host = u.hostname
    ob = {
        "type": "trojan",
        "server": host,
        "server_port": _int_port(u.port, 443),
        "password": unquote(u.username),
        "tls": _tls("tls", q, host),
    }
    tr = _transport(_q(q, "type", "tcp"), q, host)
    if tr:
        ob["transport"] = tr
    return _finish(ob)


def parse_hysteria2(link):
    u = urlsplit(link)
    if not u.hostname:
        raise ValueError("Hysteria2 链接缺少服务器地址")
    q = parse_qs(u.query, keep_blank_values=True)
    host = u.hostname
    password = unquote(u.username or "")
    if u.password:
        password += ":" + unquote(u.password)
    if not password:
        raise ValueError("Hysteria2 链接缺少密码")

    tls = {"enabled": True, "server_name": _q(q, "sni") or host}
    if _yes(q, "insecure"):
        tls["insecure"] = True
    alpn = _split_alpn(_q(q, "alpn"))
    if alpn:
        tls["alpn"] = alpn
    ob = {
        "type": "hysteria2",
        "server": host,
        "server_port": _int_port(u.port, 443),
        "password": password,
        "tls": tls,
    }
    obfs = _q(q, "obfs")
    if obfs:
        ob["obfs"] = {
            "type": obfs,
            "password": _q(q, "obfs-password") or _q(q, "obfs_password"),
        }
    return _finish(ob)


def _ss_userinfo(text):
    """SS 用户信息既可能是 base64(method:password)，也可能是 method:password。"""
    plain = unquote(text)
    if ":" in plain and not plain.endswith("="):
        method, password = plain.split(":", 1)
        if method and password:
            return method, password
    try:
        decoded = _b64decode(plain).decode("utf-8")
        method, password = decoded.split(":", 1)
        return method, password
    except Exception:
        raise ValueError("Shadowsocks 用户信息解析失败")


def parse_ss(link):
    u = urlsplit(link)
    q = parse_qs(u.query, keep_blank_values=True)
    if u.hostname and u.port and u.username:
        method, password = _ss_userinfo(u.username)
        host, port = u.hostname, u.port
    else:
        raw = link.split("://", 1)[1].split("#", 1)[0].strip()
        if "?" in raw:
            raw = raw.split("?", 1)[0]
        decoded = _b64decode(raw).decode("utf-8")
        if "@" not in decoded or ":" not in decoded:
            raise ValueError("Shadowsocks 链接格式不正确")
        userinfo, hostport = decoded.rsplit("@", 1)
        method, password = userinfo.split(":", 1)
        host, port_text = hostport.rsplit(":", 1)
        port = _int_port(port_text)

    ob = {
        "type": "shadowsocks",
        "server": host,
        "server_port": _int_port(port),
        "method": method,
        "password": password,
    }
    plugin = _q(q, "plugin")
    if plugin:
        parts = plugin.split(";")
        ob["plugin"] = parts[0]
        if len(parts) > 1:
            ob["plugin_opts"] = ";".join(parts[1:])
    return _finish(ob)


def parse_json_outbound(raw):
    try:
        ob = json.loads(raw)
    except Exception as e:
        raise ValueError(f"sing-box 出站 JSON 解析失败: {e}")
    if isinstance(ob, dict) and "outbounds" in ob:
        raise ValueError("请粘贴单个 outbound 对象，不要粘贴完整 sing-box 配置")
    return _finish(ob)


def parse_node_config(raw):
    """把分享链接或 outbound JSON 统一转换成 sing-box 出站 dict。"""
    s = (raw or "").strip()
    if not s:
        raise ValueError("请填写分享链接或 sing-box 出站 JSON")
    if s.startswith("{"):
        return parse_json_outbound(s)

    scheme = s.split("://", 1)[0].lower() if "://" in s else ""
    handlers = {
        "vless": parse_vless,
        "vmess": parse_vmess,
        "trojan": parse_trojan,
        "hysteria2": parse_hysteria2,
        "hy2": parse_hysteria2,
        "ss": parse_ss,
    }
    handler = handlers.get(scheme)
    if not handler:
        raise ValueError(
            f"暂不支持 {scheme or '该'} 链接；支持 vless://、vmess://、trojan://、"
            "hysteria2://、hy2://、ss://，或直接粘贴 sing-box outbound JSON"
        )
    return handler(s)


def describe_config(raw):
    """返回适合日志/卡片展示的简短协议和服务器信息。"""
    try:
        ob = parse_node_config(raw)
    except Exception:
        return "sing-box"
    server = ob.get("server") or ob.get("server_name") or ""
    port = ob.get("server_port") or ""
    label = str(ob.get("type") or "sing-box").upper()
    return f"{label} {server}:{port}".strip()


def build_config(outbound, local_port):
    """生成单节点 sing-box 配置：本机 SOCKS5 入站 -> 指定出站。"""
    return {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [{
            "type": "socks",
            "tag": "in",
            "listen": "127.0.0.1",
            "listen_port": int(local_port),
        }],
        "outbounds": [
            outbound,
            {"type": "direct", "tag": "direct"},
        ],
        "route": {"final": outbound.get("tag", "proxy")},
    }


# ---------------------------------------------------------------------------
# 反向导出：把 sing-box 出站配置还原成通用分享链接（给 Shadowrocket 等扫码用）
# ---------------------------------------------------------------------------
def _b64url(text):
    raw = base64.b64encode(str(text).encode("utf-8")).decode("ascii")
    return raw.rstrip("=").replace("+", "-").replace("/", "_")


def _tls_query(tls, q):
    if not tls or not tls.get("enabled"):
        return
    q["security"] = "reality" if (tls.get("reality") or {}).get("enabled") else "tls"
    if tls.get("server_name"):
        q["sni"] = tls["server_name"]
    utls = tls.get("utls") or {}
    if utls.get("fingerprint"):
        q["fp"] = utls["fingerprint"]
    reality = tls.get("reality") or {}
    if reality.get("public_key"):
        q["pbk"] = reality["public_key"]
    if reality.get("short_id"):
        q["sid"] = reality["short_id"]
    if tls.get("insecure"):
        q["allowInsecure"] = "1"
    if tls.get("alpn"):
        q["alpn"] = ",".join(tls["alpn"])


def _transport_query(tr, q):
    tr = tr or {}
    net = (tr.get("type") or "tcp").lower()
    q["type"] = "tcp" if net in ("", "raw") else net
    if net in ("ws", "httpupgrade"):
        q["path"] = tr.get("path") or "/"
        if (tr.get("headers") or {}).get("Host"):
            q["host"] = tr["headers"]["Host"]
        elif tr.get("host"):
            q["host"] = str(tr["host"])
    elif net == "grpc":
        q["serviceName"] = tr.get("service_name") or ""
    elif net in ("http", "h2"):
        q["path"] = tr.get("path") or "/"
        hosts = tr.get("host") or []
        if isinstance(hosts, str):
            hosts = [hosts]
        if hosts:
            q["host"] = ",".join(hosts)


def to_share_link(ob, name=""):
    """把单节点出站配置转成通用分享链接。不支持的字段会被忽略。"""
    if not isinstance(ob, dict):
        raise ValueError("出站配置不是对象")
    t = (ob.get("type") or "").lower()
    host = ob.get("server") or ""
    port = ob.get("server_port") or ""
    if not host or not port:
        raise ValueError("节点缺少服务器地址或端口")
    frag = "#" + quote(str(name), safe="") if name else ""

    if t == "shadowsocks":
        userinfo = _b64url(f"{ob.get('method') or ''}:{ob.get('password') or ''}")
        link = f"ss://{userinfo}@{host}:{port}"
        if ob.get("plugin"):
            opt = str(ob["plugin"])
            if ob.get("plugin_opts"):
                opt += ";" + str(ob["plugin_opts"])
            link += "?plugin=" + quote(opt, safe=";=")
        return link + frag

    if t == "vmess":
        tr = ob.get("transport") or {}
        tls = ob.get("tls") or {}
        net = (tr.get("type") or "tcp").lower()
        obj = {
            "v": "2", "ps": str(name or ""), "add": host, "port": str(port),
            "id": ob.get("uuid") or "", "aid": str(ob.get("alter_id") or 0),
            "scy": ob.get("security") or "auto",
            "net": "tcp" if net in ("", "raw") else net,
            "type": "none",
            "host": "",
            "path": "",
            "tls": "tls" if tls.get("enabled") else "",
            "sni": tls.get("server_name") or "",
        }
        if net in ("ws", "httpupgrade"):
            obj["path"] = tr.get("path") or "/"
            obj["host"] = (tr.get("headers") or {}).get("Host") or ""
        elif net == "grpc":
            obj["path"] = tr.get("service_name") or ""
        elif net in ("http", "h2"):
            obj["path"] = tr.get("path") or "/"
            hosts = tr.get("host") or []
            obj["host"] = ",".join(hosts) if isinstance(hosts, list) else str(hosts)
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return "vmess://" + base64.b64encode(raw).decode("ascii") + frag

    if t == "vless":
        q = {}
        _tls_query(ob.get("tls"), q)
        _transport_query(ob.get("transport"), q)
        if ob.get("flow"):
            q["flow"] = ob["flow"]
        pe = ob.get("packet_encoding")
        if pe in ("packetaddr", "xudp"):
            q["packetEncoding"] = pe
        query = "&".join(f"{quote(k, safe='')}={quote(str(v), safe=',;')}"
                         for k, v in q.items())
        return f"vless://{quote(str(ob.get('uuid') or ''), safe='')}@{host}:{port}" \
               + (f"?{query}" if query else "") + frag

    if t == "trojan":
        q = {}
        _tls_query(ob.get("tls"), q)
        _transport_query(ob.get("transport"), q)
        q.setdefault("security", "tls")
        query = "&".join(f"{quote(k, safe='')}={quote(str(v), safe=',;')}"
                         for k, v in q.items())
        return f"trojan://{quote(str(ob.get('password') or ''), safe='')}@{host}:{port}" \
               + (f"?{query}" if query else "") + frag

    if t == "hysteria2":
        q = {}
        tls = ob.get("tls") or {}
        if tls.get("server_name"):
            q["sni"] = tls["server_name"]
        if tls.get("insecure"):
            q["insecure"] = "1"
        if tls.get("alpn"):
            q["alpn"] = ",".join(tls["alpn"])
        if ob.get("obfs"):
            q["obfs"] = ob["obfs"]
        if ob.get("obfs-password"):
            q["obfs-password"] = ob["obfs-password"]
        query = "&".join(f"{quote(k, safe='')}={quote(str(v), safe=',;')}"
                         for k, v in q.items())
        return f"hysteria2://{quote(str(ob.get('password') or ''), safe='')}@{host}:{port}" \
               + (f"?{query}" if query else "") + frag

    raise ValueError(f"暂不支持导出 {t or '该'} 类型的分享链接")
