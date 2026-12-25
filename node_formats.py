"""节点分享链接、订阅和 sing-box JSON 的转换。"""
import base64
import json
import re
import urllib.request
from urllib.parse import parse_qs, quote, unquote, urlparse

from singbox_support import parse_node_config, to_share_link

MAX_IMPORT_TEXT_BYTES = 2 * 1024 * 1024
MAX_SUBSCRIPTION_BYTES = 5 * 1024 * 1024
SUBSCRIPTION_TIMEOUT = 20.0
DEFAULT_NODE_GROUP = 1

# ------------------------------------------------------------------
# 分享链接（给 Shadowrocket 等客户端扫码导入）
# ------------------------------------------------------------------
def _shareable_host(host):
    return (host or "").strip().lower() not in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def build_share_link(ob):
    """返回 (link, note)。link 为空表示该节点无法导出。"""
    t = (ob.get("type") or "direct").lower()
    name = ob.get("name") or ""
    if t == "direct":
        return "", "直连节点没有可分享的配置"
    if t == "singbox":
        try:
            parsed = parse_node_config(ob.get("config") or "")
        except Exception as e:
            return "", f"无法生成分享链接：{e}"
        if not _shareable_host(parsed.get("server")):
            return "", "节点地址是本机回环，只能本机使用，无法分享给手机等其它设备"
        return to_share_link(parsed, name), ""
    host = ob.get("server") or ""
    port = ob.get("port") or ""
    if not host or not port:
        return "", "节点缺少服务器地址或端口"
    if not _shareable_host(host):
        return "", "节点地址是本机回环，只能本机使用，无法分享给手机等其它设备"

    if t == "hysteria":
        q = []
        if ob.get("auth"):
            q.append("auth=" + quote(str(ob["auth"]), safe=""))
        if ob.get("sni"):
            q.append("peer=" + quote(str(ob["sni"]), safe=""))
        if ob.get("insecure"):
            q.append("insecure=1")
        if ob.get("up_mbps"):
            q.append(f"upmbps={int(ob['up_mbps'])}")
        if ob.get("down_mbps"):
            q.append(f"downmbps={int(ob['down_mbps'])}")
        if ob.get("alpn"):
            q.append("alpn=" + quote(str(ob["alpn"]), safe=","))
        if ob.get("obfs"):
            q.append("obfs=" + quote(str(ob["obfs"]), safe=""))
        query = "&".join(q)
        link = f"hysteria://{host}:{port}" + (f"?{query}" if query else "")
        return link + "#" + quote(name, safe=""), "Hysteria v1 协议，Shadowrocket 不支持导入，仅作备份"

    if t in ("http", "socks5"):
        scheme = "http" if t == "http" else "socks5"
        cred = ""
        if ob.get("username"):
            cred = quote(str(ob["username"]), safe="")
            if ob.get("password"):
                cred += ":" + quote(str(ob["password"]), safe="")
            cred += "@"
        link = f"{scheme}://{cred}{host}:{port}#" + quote(name, safe="")
        return link, "通用代理 URI，部分客户端（如 Shadowrocket）可能不支持导入"

    return "", f"暂不支持导出 {t} 类型"


def node_to_export_outbound(ob):
    """把列表里的节点还原成可被「节点导入」接收的 sing-box 出站 JSON。"""
    if not isinstance(ob, dict):
        raise ValueError("节点配置不是对象")
    t = str(ob.get("type") or "direct").lower()
    name = str(ob.get("name") or "").strip()
    if t == "direct":
        raise ValueError("DIRECT 直连节点不参与导出")
    if t == "singbox":
        raw = str(ob.get("config") or "").strip()
        if not raw:
            raise ValueError("节点缺少分享链接或出站配置")
        parsed = parse_node_config(raw)
        if not isinstance(parsed, dict) or not parsed.get("type"):
            raise ValueError("节点配置无法转换")
        out = dict(parsed)
        out["tag"] = name or str(out.get("tag") or "proxy")
        return out
    if t in ("http", "socks5"):
        server = str(ob.get("server") or "").strip()
        try:
            port = int(ob.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not server or not (1 <= port <= 65535):
            raise ValueError("节点缺少服务器地址或端口")
        out = {
            "type": "http" if t == "http" else "socks",
            "tag": name or f"{t.upper()}-{server}:{port}",
            "server": server,
            "server_port": port,
        }
        if ob.get("username"):
            out["username"] = str(ob.get("username"))
        if ob.get("password"):
            out["password"] = str(ob.get("password"))
        return out
    if t == "hysteria":
        server = str(ob.get("server") or "").strip()
        try:
            port = int(ob.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not server or not (1 <= port <= 65535):
            raise ValueError("节点缺少服务器地址或端口")
        out = {
            "type": "hysteria",
            "tag": name or f"HY-{server}:{port}",
            "server": server,
            "server_port": port,
            "auth_str": str(ob.get("auth") or ""),
        }
        for k in ("protocol", "obfs"):
            v = str(ob.get(k) or "").strip()
            if v:
                out[k] = v
        for k in ("up_mbps", "down_mbps"):
            try:
                v = int(float(ob.get(k) or 0))
            except (TypeError, ValueError):
                v = 0
            if v > 0:
                out[k] = v
        tls = {"enabled": True}
        if str(ob.get("sni") or "").strip():
            tls["server_name"] = str(ob.get("sni")).strip()
        if ob.get("insecure"):
            tls["insecure"] = True
        alpn = [x.strip() for x in str(ob.get("alpn") or "").split(",") if x.strip()]
        if alpn:
            tls["alpn"] = alpn
        out["tls"] = tls
        return out
    raise ValueError(f"暂不支持导出 {t} 类型")


# ------------------------------------------------------------------
# 节点导入：分享链接 / sing-box JSON / 二维码文本 / 订阅地址
# ------------------------------------------------------------------
IMPORT_LINK_RE = re.compile(
    r"(?i)\b(?:vless|vmess|trojan|hysteria2|hysteria|hy2|https|http|socks5h|socks5|socks|ss)://[^\s\"'<>]+"
)
IMPORT_SINGBOX_TYPES = ("vless", "vmess", "trojan", "hysteria2", "shadowsocks")
IMPORT_SCHEME_LABEL = {
    "vless": "VLESS", "vmess": "VMess", "trojan": "Trojan",
    "hysteria2": "HY2", "hy2": "HY2", "shadowsocks": "SS",
}


def _empty_import_node(name, kind, **kw):
    ob = {
        "name": name, "type": kind, "server": "", "port": 0,
        "username": "", "password": "", "auth": "", "sni": "", "obfs": "",
        "insecure": False, "protocol": "", "alpn": "", "up_mbps": 0,
        "down_mbps": 0, "config": "", "remark": "",
        "country": "", "country_code": "", "region": "", "city": "",
        "group": DEFAULT_NODE_GROUP,
    }
    ob.update(kw)
    return ob


def _normalize_import_text(text):
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("&amp;", "&").strip("\ufeff \t\n")
    return s


def _clean_import_link(link):
    s = str(link or "").strip().strip("`")
    while s and s[-1] in "`'\"),;，；、]}。":
        s = s[:-1]
    return s


def _decode_base64_text(text):
    """订阅常见做法：整份内容用 base64 包一层。只在解出来像节点列表时才采用。"""
    compact = re.sub(r"\s+", "", text or "")
    if not compact or "://" in compact or compact[:1] in ("{", "["):
        return text
    if len(compact) < 16 or len(compact) > MAX_IMPORT_TEXT_BYTES * 2:
        return text
    if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", compact):
        return text
    s = compact.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        decoded = base64.b64decode(s, validate=False).decode("utf-8")
    except Exception:
        return text
    if "://" in decoded or decoded.lstrip().startswith(("{", "[")):
        return decoded
    return text


def _import_source_is_subscription(url):
    """http(s) 链接带路径或查询串时按订阅地址处理；http 代理一般只有 host:port。"""
    try:
        u = urlparse(url)
    except Exception:
        return False
    if (u.scheme or "").lower() not in ("http", "https") or not u.hostname:
        return False
    return u.path not in ("", "/") or bool(u.query)


def _fetch_subscription_text(url):
    if not re.match(r"(?i)^https?://", url or ""):
        raise ValueError("订阅地址必须以 http:// 或 https:// 开头")
    req = urllib.request.Request(url, headers={
        "User-Agent": "ProxyConsole/1.0 (node import; +https://github.com/)",
        "Accept": "*/*",
    })
    try:
        with urllib.request.urlopen(req, timeout=SUBSCRIPTION_TIMEOUT) as resp:
            data = resp.read(MAX_SUBSCRIPTION_BYTES + 1)
            charset = resp.headers.get_content_charset() or "utf-8"
    except Exception as e:
        raise ValueError(f"订阅地址访问失败：{e}")
    if len(data) > MAX_SUBSCRIPTION_BYTES:
        raise ValueError("订阅内容超过 5MB，已停止读取")
    try:
        return data.decode(charset, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def _subscription_label(url):
    try:
        u = urlparse(url)
        return f"订阅 {u.hostname or ''}"
    except Exception:
        return "订阅"


def _link_fragment_name(link):
    try:
        return unquote(urlparse(link).fragment or "").strip()
    except Exception:
        return ""


def _vmess_link_name(link):
    raw = link[len("vmess://"):].split("#", 1)[0].strip() if "://" in link else ""
    if not raw:
        return ""
    s = raw.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        data = json.loads(base64.b64decode(s, validate=False).decode("utf-8"))
    except Exception:
        return ""
    return str(data.get("ps") or data.get("remarks") or "").strip() if isinstance(data, dict) else ""


def _parsed_node_label(parsed):
    t = str(parsed.get("type") or "node").lower()
    label = IMPORT_SCHEME_LABEL.get(t, t.upper() or "NODE")
    host = str(parsed.get("server") or "").strip()
    port = parsed.get("server_port") or ""
    return f"{label}-{host}:{port}" if host else label


def _native_proxy_node(link, kind):
    u = urlparse(link)
    host = u.hostname or ""
    if not host:
        raise ValueError("链接缺少服务器地址")
    try:
        port = u.port
    except ValueError:
        raise ValueError("端口不合法")
    if not port:
        raise ValueError("链接缺少端口")
    name = _link_fragment_name(link) or f"{kind.upper()}-{host}:{port}"
    return _empty_import_node(
        name, kind, server=host, port=port,
        username=unquote(u.username or ""), password=unquote(u.password or ""),
    )


def _hysteria_v1_node(link):
    u = urlparse(link)
    host = u.hostname or ""
    if not host:
        raise ValueError("Hysteria 链接缺少服务器地址")
    try:
        port = u.port
    except ValueError:
        raise ValueError("端口不合法")
    if not port:
        raise ValueError("Hysteria 链接缺少端口")
    q = parse_qs(u.query, keep_blank_values=True)

    def pick(*keys):
        for k in keys:
            vals = q.get(k)
            if vals:
                return str(vals[0] or "").strip()
        return ""

    auth = pick("auth", "auth_str", "auth-str")
    if not auth:
        raise ValueError("Hysteria v1 链接缺少 auth 参数")
    protocol = (pick("protocol") or "udp").lower()
    if protocol not in ("udp", "wechat-video", "faketcp"):
        protocol = "udp"
    try:
        up = int(pick("upmbps", "up_mbps") or 0)
        down = int(pick("downmbps", "down_mbps") or 0)
    except ValueError:
        up = down = 0
    name = _link_fragment_name(link) or f"HY-{host}:{port}"
    return _empty_import_node(
        name, "hysteria", server=host, port=port, auth=auth,
        sni=pick("peer", "sni"), obfs=pick("obfs"),
        insecure=pick("insecure").lower() in ("1", "true", "yes", "on"),
        protocol=protocol, alpn=pick("alpn"),
        up_mbps=max(0, up), down_mbps=max(0, down),
    )


def _node_from_link(link):
    link = _clean_import_link(link)
    scheme = (link.split("://", 1)[0] if "://" in link else "").lower()
    if scheme in ("vless", "vmess", "trojan", "hysteria2", "hy2", "ss"):
        if len(link) > 65536:
            raise ValueError("节点分享链接过长")
        parsed = parse_node_config(link)
        name = _link_fragment_name(link)
        if not name and scheme == "vmess":
            name = _vmess_link_name(link)
        return _empty_import_node(name or _parsed_node_label(parsed), "singbox", config=link)
    if scheme in ("socks5", "socks5h", "socks"):
        return _native_proxy_node(link, "socks5")
    if scheme == "http":
        return _native_proxy_node(link, "http")
    if scheme == "https":
        raise ValueError("暂不支持 https:// 形式的 HTTP 上游代理；如果是订阅地址请放到「订阅地址」里")
    if scheme == "hysteria":
        return _hysteria_v1_node(link)
    raise ValueError(f"暂不支持 {scheme or '该'} 协议")


def _node_from_outbound_json(ob):
    if not isinstance(ob, dict):
        raise ValueError("出站配置不是对象")
    t = str(ob.get("type") or "").lower().strip()
    if not t:
        raise ValueError("出站配置缺少 type")
    tag = str(ob.get("tag") or "").strip()
    if t in ("direct", "block", "dns", "selector", "urltest"):
        return None
    if t in ("http", "socks", "socks5"):
        tls = ob.get("tls")
        if isinstance(tls, dict) and tls.get("enabled"):
            raise ValueError("暂不支持带 TLS 的 HTTPS 上游代理")
        server = str(ob.get("server") or "").strip()
        try:
            port = int(ob.get("server_port") or ob.get("port") or 0)
        except (TypeError, ValueError):
            raise ValueError("端口不合法")
        if not server or not (1 <= port <= 65535):
            raise ValueError("缺少服务器地址或端口")
        return _empty_import_node(
            tag or f"{t.upper()}-{server}:{port}",
            "http" if t == "http" else "socks5",
            server=server, port=port,
            username=str(ob.get("username") or ""),
            password=str(ob.get("password") or ""),
        )
    if t == "hysteria":
        server = str(ob.get("server") or "").strip()
        try:
            port = int(ob.get("server_port") or ob.get("port") or 0)
        except (TypeError, ValueError):
            raise ValueError("端口不合法")
        if not server or not (1 <= port <= 65535):
            raise ValueError("缺少服务器地址或端口")
        auth = str(ob.get("auth_str") or ob.get("auth") or "").strip()
        if not auth:
            raise ValueError("Hysteria 出站缺少认证口令 (auth_str)")
        tls = ob.get("tls") if isinstance(ob.get("tls"), dict) else {}
        raw_alpn = tls.get("alpn")
        if isinstance(raw_alpn, list):
            alpn = ",".join(str(x).strip() for x in raw_alpn if str(x).strip())
        else:
            alpn = str(raw_alpn or "").strip()
        protocol = str(ob.get("protocol") or "").strip().lower()
        if protocol and protocol not in ("udp", "wechat-video", "faketcp"):
            protocol = "udp"
        try:
            up = max(0, int(float(ob.get("up_mbps") or 0)))
            down = max(0, int(float(ob.get("down_mbps") or 0)))
        except (TypeError, ValueError):
            up = down = 0
        return _empty_import_node(
            tag or f"HY-{server}:{port}",
            "hysteria",
            server=server, port=port, auth=auth,
            sni=str(tls.get("server_name") or "").strip(),
            obfs=str(ob.get("obfs") or "").strip(),
            insecure=bool(tls.get("insecure")),
            protocol=protocol, alpn=alpn,
            up_mbps=up, down_mbps=down,
        )
    if t in IMPORT_SINGBOX_TYPES:
        raw = json.dumps(ob, ensure_ascii=False, separators=(",", ":"))
        if len(raw) > 65536:
            raise ValueError("节点出站配置过长")
        parse_node_config(raw)
        label = IMPORT_SCHEME_LABEL.get(t, t.upper())
        name = tag or f"{label}-{ob.get('server') or ''}:{ob.get('server_port') or ''}"
        return _empty_import_node(name, "singbox", config=raw)
    raise ValueError(f"暂不支持出站类型 {t}")


NODE_BUNDLE_FORMAT = "proxyconsole.nodes"
MAX_BUNDLE_NODES = 2000


def grouped_node_export(pairs, group_names):
    """Only selected nodes and their group labels; never export other configuration."""
    rows = []
    labels = {}
    for outbound, group in pairs:
        rows.append({"group": group, "outbound": outbound})
        name = group_names.get(str(group), "")
        if name:
            labels[str(group)] = name
    return {"format": NODE_BUNDLE_FORMAT, "version": 1, "group_names": labels, "nodes": rows}


def _parse_grouped_export(data, source, errors):
    """Validate the envelope atomically. Metadata stays outside connection fingerprints."""
    def reject(message):
        errors.append({"line": 1, "source": source, "message": "ProxyConsole 节点包：" + message})
        return []
    if type(data.get("version")) is not int or data["version"] != 1:
        return reject("不支持的版本")
    rows, labels = data.get("nodes"), data.get("group_names", {})
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BUNDLE_NODES or not isinstance(labels, dict):
        return reject("节点数量或分组格式无效")
    if any(not re.fullmatch(r"[1-9][0-9]{0,15}", k) or int(k) > 2**53-1
           or not isinstance(v, str) or len(v.strip()) > 80 for k, v in labels.items()):
        return reject("分组序号或名称无效")
    result = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not isinstance(row.get("outbound"), dict):
            return reject(f"第 {i} 条节点格式无效")
        group = row.get("group")
        if group is not None and (type(group) is not int or not 1 <= group <= 2**53-1):
            return reject(f"第 {i} 条分组序号无效")
        try:
            node = _node_from_outbound_json(row["outbound"])
        except (TypeError, ValueError, KeyError):
            node = None
        if not node:
            return reject(f"第 {i} 条节点无法导入")
        node["_import_bundle"] = True
        if group is not None:
            node["_import_group"] = {"id": group, "name": labels.get(str(group), "").strip()}
        result.append((node, source))
    return result


def _json_import_nodes(text, source, errors):
    try:
        data = json.loads(text)
    except Exception as e:
        errors.append({"line": 1, "source": source,
                       "message": f"JSON 解析失败：{e}"})
        return []
    if isinstance(data, dict) and data.get("format") == NODE_BUNDLE_FORMAT:
        return _parse_grouped_export(data, source, errors)
    if isinstance(data, dict) and isinstance(data.get("outbounds"), list):
        items, single = data["outbounds"], False
    elif isinstance(data, list):
        items, single = data, False
    else:
        items, single = [data], True
    nodes = []
    for idx, ob in enumerate(items):
        try:
            node = _node_from_outbound_json(ob)
        except Exception as e:
            if single:
                errors.append({"line": 1, "source": source,
                               "message": f"第 {idx + 1} 个出站无法导入：{e}"})
            continue
        if node:
            nodes.append((node, source))
    if not nodes:
        errors.append({"line": 1, "source": source,
                       "message": "JSON 中没有可导入的代理节点"})
    return nodes


def _looks_like_clash_yaml(text):
    return bool(re.search(r"(?m)^\s*(proxies|proxy-groups|proxy-providers)\s*:", text or ""))


def _parse_import_source(source, raw, errors):
    """解析一份文本（粘贴内容或订阅返回体），返回 [(node, source)]。"""
    text = _decode_base64_text(_normalize_import_text(raw))
    if not text.strip():
        return []
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return _json_import_nodes(text, source, errors)
    low_head = text[:2000].lower()
    if "<!doctype html" in low_head or "<html" in low_head:
        errors.append({"line": 1, "source": source,
                       "message": "返回的是网页而不是节点列表（订阅 token 可能失效，或需要浏览器登录）"})
        return []
    if _looks_like_clash_yaml(text):
        errors.append({"line": 1, "source": source,
                       "message": "该内容是 Clash / YAML 格式，暂不支持；请使用分享链接或 sing-box JSON 订阅"})
        return []

    nodes = []
    found = False
    for m in IMPORT_LINK_RE.finditer(text):
        link = _clean_import_link(m.group(0))
        if not link:
            continue
        found = True
        line = text.count("\n", 0, m.start()) + 1
        if _import_source_is_subscription(link):
            # 订阅链接应该由上层抓取；这里剩下的一般是误判或嵌套订阅，跳过并提示。
            errors.append({"line": line, "source": source,
                           "message": "这是一个订阅地址，请使用「订阅地址」方式导入"})
            continue
        try:
            node = _node_from_link(link)
        except Exception as e:
            errors.append({"line": line, "source": source, "message": str(e)})
            continue
        nodes.append((node, source))
    if not found:
        errors.append({"line": 1, "source": source,
                       "message": "没有识别到可导入的分享链接"})
    return nodes
