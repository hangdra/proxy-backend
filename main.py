#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Proxy Console 后端
  · 混合入站代理（HTTP CONNECT + SOCKS5）跑在 proxy_listen
  · Web 控制台 / API 跑在 web_listen
  · 配置持久化到 DATA_DIR/config.json
仅依赖 Python 3.9+ 标准库。
"""
import asyncio, base64, contextvars, datetime, hashlib, ipaddress, json, os, re, secrets, shutil, signal, smtplib, socket, ssl, struct, subprocess, sys, time
import tempfile
import urllib.request
from email.message import EmailMessage
from contextlib import asynccontextmanager
import weakref
from managed_clients import ManagedPool
from collections import deque
from functools import lru_cache
from urllib.parse import urlparse, urljoin, quote, unquote, parse_qs
from health_probe import ProbeSetupError, TargetRefused, private_client, confirmed_network_error
from runtime_state import RUNTIME_FIELDS, RecentRoutes, restore_counters, save_counters
from routing_support import RouteIndex, network, client_policy
from singbox_support import parse_node_config, build_config as build_singbox_config
from rule_traffic import RuleTraffic, assign_rule_identities, FLUSH_SECONDS as RULE_BYTES_FLUSH_SECONDS
from node_formats import (DEFAULT_NODE_GROUP, MAX_IMPORT_TEXT_BYTES, IMPORT_LINK_RE,
                          build_share_link, node_to_export_outbound, grouped_node_export, MAX_BUNDLE_NODES, _normalize_import_text,
                          _fetch_subscription_text, _subscription_label, _clean_import_link,
                          _import_source_is_subscription, _parse_import_source, _node_from_outbound_json)

IS_WINDOWS  = os.name == "nt"
BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
# 默认把数据放在程序目录下的 data/，Windows / macOS / Linux 都适用；
# 容器里仍由环境变量 DATA_DIR=/data 覆盖。
DATA_DIR    = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
RULE_BYTES = RuleTraffic(DATA_DIR)
PROXY_TASKS = set()
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
NODE_STATS_PATH = os.path.join(DATA_DIR, "node_stats.json")
# 出站节点流量统计：代理 / 直连累计、节点近期均速、最近 2 天 1 分钟速度序列都在这个文件里。
TRAFFIC_STATS_PATH = os.path.join(DATA_DIR, "traffic_stats.json")
# 页面通知 / 告警（自定义节点不可用、流量上限等）。
NOTIFICATIONS_PATH = os.path.join(DATA_DIR, "notifications.json")
# 节点恢复用的配置备份。每次节点列表发生变化前，先把旧配置原样存一份；
# 文件名带时间戳，最多保留 MAX_NODE_BACKUPS 份，旧的自动清理。
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
MAX_NODE_BACKUPS = 30
MAX_BACKUP_FILE_BYTES = 8 * 1024 * 1024
INDEX_PATH  = os.path.join(BASE_DIR, "index.html")
START_TIME  = time.time()
DEFAULT_TEST_TARGET = "1.1.1.1:443"
MAX_TEST_TARGETS = 50
# 节点导入：限制单次粘贴/订阅的大小和节点数量，避免误粘贴大文件把页面卡死。
MAX_IMPORT_NODES = 200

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
# 按历史成功数、近期成功率决定连续故障复测阈值。
TRUST_TIERS = ((0, 0, 2), (10, .90, 3), (100, .95, 5),
               (1000, .98, 8), (10000, .99, 12))
RECOVERY_DELAYS = (600, 1800, 7200, 21600)
# 自动直连规则最近一次 TLS 探测通过的时间（单调时钟，仅内存）。
# 443 端口的自动直连规则在使用前会复核一次真实 TLS 握手，通过后 TTL 内复用结果，
# 避免每条连接都多开一次握手；TTL 过期后会重新探测，防止线路后来被墙仍一直走直连。
AUTO_DIRECT_VERIFY_TTL = 300
AUTO_DIRECT_VERIFIED = {}
# 扩展在拉取共享规则时会带上它当前「直连失败、正在走代理」的域名。
# 浏览器侧已经确认直连失败，后端一次直连探测成功不能推翻这个结论，
# 否则会把域名重新学成直连并强制浏览器直连，页面只能加载出框架。
# 记录只在内存里保留一段时间，扩展每分钟会重新上报。
CLIENT_DIRECT_FAILURES = {}             # host -> 过期时间(monotonic)
CLIENT_DIRECT_FAILURE_TTL = 900.0
CLIENT_PROXY_HOSTS_HEADER = "x-client-proxy-hosts"
MAX_CLIENT_REPORTED_HOSTS = 200
# 本机断网验证：直连探测 baidu，只有确认本机还能上网时才把站点失败当成
# “站点直连不可用”，避免网络抖动/断网时把大量域名误学成代理。
CONNECTIVITY_PROBE_HOST = "www.baidu.com"
CONNECTIVITY_PROBE_PORTS = (443, 80)
CONNECTIVITY_PROBE_TIMEOUT = 2.5
CONNECTIVITY_CACHE_TTL = 5.0
CONNECTIVITY_FAILURE_CHECK_MAX_AGE = 1.0
CONNECTIVITY_MIN_PROBE_INTERVAL = 1.0
DIRECT_CONNECTIVITY = {"checked": False, "ok": False, "at": -1e9, "down_since": 0.0}
DIRECT_CONNECTIVITY_LOCK = asyncio.Lock()
# 自动规则自检：恢复被“浏览器直连失败”误降级、但直连其实可用的规则。
AUTO_SELF_CHECK_REMARK = "自检恢复：直连复测成功，已改回直连分流"
# 手动「自动检测」：按真实 TLS 探测结果校正自动规则的直连 / 代理归属。
AUTO_DETECT_REMARK_DIRECT = "自动检测：直连复测通过，已改为直连分流"
AUTO_DETECT_REMARK_PROXY = "自动检测：直连不可用，已改为代理分流"
AUTO_DETECT_TIMEOUT = 4.0
AUTO_DETECT_CONCURRENCY = 8
# 直连要连续通过多次完整 HTTPS 请求才算可用（防止“偶尔能连上”的假阳性）；
# 代理两次均返回低于 400 的状态，才允许将直连降级。
AUTO_DETECT_DIRECT_ATTEMPTS = 3
AUTO_DETECT_PROXY_ATTEMPTS = 2
AUTO_DETECT_ATTEMPT_DELAY = 1.0
AUTO_DETECT_LIST_LIMIT = 8
AUTO_DETECT_MESSAGE_LIMIT = 1950
AUTO_DETECT_RUNNING = False
AUTO_DETECT_PROGRESS = {}
AUTO_DETECT_SUMMARY = None
AUTO_DETECT_TASK = None
# 每 24 小时自动巡检「最近 3 天有流量的自动学习代理规则」。
# 直连复测通过后先改为直连试用；在消费者真正使用该规则的前 50 次连接中，
# 允许偶发失败，对照复测后决定是否回滚。
AUTO_RULE_PERIODIC_INTERVAL = 24 * 60 * 60
AUTO_RULE_PERIODIC_TRAFFIC_WINDOW = 3 * 24 * 60 * 60
AUTO_RULE_PERIODIC_TIMEOUT = 4.0
AUTO_RULE_PERIODIC_CONCURRENCY = 3
AUTO_RULE_PERIODIC_LIST_LIMIT = 8
AUTO_RULE_PERIODIC_MESSAGE_LIMIT = 1950
AUTO_RULE_PERIODIC_SUMMARY = None
AUTO_DIRECT_TRIAL_LIMIT = 50
AUTO_RULE_PERIODIC_REMARK_DIRECT = "自动巡检：直连复测通过，已改为直连分流"
AUTO_RULE_PERIODIC_REMARK_CONFIRMED = "自动巡检：直连试用通过，已确认直连分流"
# 试用回滚只需要恢复这些被巡检改写的字段。success_count / last_success_at
# 是使用记录，保留下来继续作为规则稳定性的依据。
AUTO_DIRECT_TRIAL_BEFORE_FIELDS = (
    "outbound", "kind", "remark", "demoted_at", "self_check_at",
)
# 成功建立隧道后记录该规则最近一次有流量的时间（3 天窗口筛选依据）。
# 最多 30 秒更新一次配置，避免每一条连接都触发落盘。
AUTO_RULE_TRAFFIC_MARK_INTERVAL = 30.0
RULE_TRAFFIC_DIRTY = set()
# 当前异步任务本次命中（或刚学会）的规则；open_tunnel 成功返回后据此记录流量。
_CURRENT_TUNNEL_RULE = contextvars.ContextVar(
    "proxy_console_current_tunnel_rule", default=None)
_FORCED_MATCHED_RULE = contextvars.ContextVar("rule_traffic_forced_match", default=None)
# 通知撤回：记录自动检测改过的规则字段，撤回时只恢复这些字段。
AUTO_RULE_UNDO_FIELDS = (
    "outbound", "kind", "remark", "demoted_at",
    "self_check_at", "last_check_result", "last_check_from",
    "last_check_at", "manual", "direct_trial", "next_probe_at", "probe_state",
    "confirm_at", "cooldown_until", "switch_history", "demote_reason", "recovery_step",
)
# 判断规则是否仍是“那次检测之后”的状态，避免撤回覆盖用户后来的修改。
AUTO_RULE_UNDO_MATCH_FIELDS = ("outbound", "kind", "manual")
# 默认代理故障切换：默认出口连不上时，按历史测速速度从快到慢挑候选节点，
# 逐个做一次真实 HTTP(S) 探测，第一个能通的直接设为新的默认代理。
FAILOVER_TEST_TARGET = "https://www.gstatic.com/generate_204"
FAILOVER_PROBE_TIMEOUT = 4.0       # 单个候选节点的探测超时（秒）
FAILOVER_MAX_CANDIDATES = 8        # 一次故障最多测试几个候选
FAILOVER_MIN_INTERVAL = 8.0        # 两次切换尝试之间的最小间隔（秒）
FAILOVER_RETRY_INTERVAL = 60.0     # 所有候选都失败后，多久再试（秒）
# 分流规则里的保留出口名：始终指向当前的「默认代理出口」。
# 这样切换默认代理时，所有走代理的规则会一起跟着切换。
PROXY_ALIAS = "PROXY"
# 分流规则里的直连保留名：始终解析为当前配置的直连节点。
DIRECT_ALIAS = "DIRECT"
# 规则共享：给浏览器扩展提供一个带密码的只读接口，只返回直连 / 代理两部分规则。
RULE_SHARE_PATH = "/api/rule-share"
MAX_SHARE_TOKEN_LEN = 128
# 密码错误限速：同一来源在窗口期内失败太多次就暂时返回 429，避免被暴力枚举。
SHARE_FAIL_WINDOW = 60.0
SHARE_FAIL_LIMIT = 30
SHARE_FAILS = {}                        # ip -> [失败次数, 窗口开始时间(monotonic)]

BIND_HOST = os.environ.get("PROXY_BIND_HOST", "127.0.0.1")
FORCE_LISTEN = os.environ.get("FORCE_PROXY_LISTEN", BIND_HOST + ":1081")
FORCED = contextvars.ContextVar("forced_proxy", default=False)
CLIENT_EVENTS = {}
FORCED_SUCCESSES = {}
RECENT_ROUTES = RecentRoutes()
FAILOVER_SETTINGS = {"failover_cooldown_minutes": 10, "failover_failure_limit": 3}
DEFAULT_CONFIG = {
    "proxy_listen": BIND_HOST + ":1080",
    "web_listen": BIND_HOST + ":8080",
    # 默认代理出口：未命中规则时先直连，直连失败才改走这里（自动学习）。
    "final_outbound": "DIRECT",
    "outbounds": [
        {"name": "DIRECT", "type": "direct", "server": "", "port": 0,
         "username": "", "password": "", "remark": "直连互联网", "group": 1}
    ],
    # 节点分组名称：{"1": "香港", "2": "美国"}，缺省时用分组序号作为名称。
    "group_names": {},
    "rules": [],
    "bypass_domains": list(DEFAULT_BYPASS_DOMAINS),
    "auto_learn": True,
    # 规则里指向代理节点的出口是否统一跟随「默认代理出口」。
    "follow_default_proxy": True,
    # 默认代理出口连不上时，是否自动按测速历史切换到其他可连通节点。
    "auto_failover": True,
    "action_idle_minutes": 60,
    **FAILOVER_SETTINGS,
    "web_username": "",
    "web_password": "",
    # 分流规则共享：扩展用 http://<host>:<port>/api/rule-share?password=... 拉取。
    "rule_share_enabled": False,
    "rule_share_token": "",
    # 邮件通知（SMTP）：默认关闭；开启后警告会同时写入页面通知和邮箱。
    "notify_email_enabled": False,
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_tls": True,
    "smtp_user": "",
    "smtp_password": "",
    "notify_email_from": "",
    "notify_email_to": "",
    "test_target": DEFAULT_TEST_TARGET,
}

C = {}                                  # 当前生效配置
CONFIG_REV = 0                          # 配置版本号：每次保存/自动学习 +1
STATS = {"active": 0, "total": 0}

# ------------------------------------------------------------------
# 客户端二进制定位（Linux / Windows 通用）
# ------------------------------------------------------------------
def _exe_name(name):
    """Windows 上客户端二进制带 .exe 后缀。"""
    return name + ".exe" if IS_WINDOWS else name


def binary_ready(path):
    """路径可以直接执行（绝对路径存在，或能在 PATH 里找到）。"""
    if not path:
        return False
    if os.path.isfile(path):
        return True
    return bool(shutil.which(path))


def resolve_bin(env_name, app_name):
    """定位 hysteria / sing-box 客户端。

    优先级：环境变量 > 程序目录/bin/ > 程序目录/ > PATH。
    返回绝对路径；找不到时返回 PATH 里的常用命令名，交给调用方判断并告警，
    这样只使用 direct / http / socks5 出站时，缺少客户端也不影响启动。
    """
    raw = (os.environ.get(env_name) or "").strip()
    if raw:
        p = os.path.expanduser(raw)
        looks_like_path = os.path.isabs(p) or os.sep in p or bool(os.altsep and os.altsep in p)
        if looks_like_path and not os.path.isabs(p):
            p = os.path.join(BASE_DIR, p)
        if os.path.isfile(p):
            return os.path.abspath(p)
        found = shutil.which(p)
        return found or raw

    exe = _exe_name(app_name)
    for cand in (os.path.join(BASE_DIR, "bin", exe),
                 os.path.join(BASE_DIR, exe)):
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return shutil.which(app_name) or shutil.which(exe) or exe


def popen_kwargs(log_file):
    """子进程通用参数：日志重定向；Windows 上不额外弹控制台窗口。"""
    kw = {
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if IS_WINDOWS:
        # 用 pythonw.exe / 双击 bat 的方式启动时，避免每个客户端弹出一个黑框
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kw


# ------------------------------------------------------------------
# hysteria 客户端二进制与运行时状态
# ------------------------------------------------------------------
HY_BIN      = resolve_bin("HYSTERIA_BIN", "hysteria")
WIN_CTRL_HANDLER = None                 # Windows 控制台事件回调，需保持引用
HY_DIR      = os.path.join(DATA_DIR, "hysteria")
HY_BASE_PORT = 12700                    # 旧版兼容测试常量；新版使用私有随机端口
HY_RESTART_INTERVAL = 10
HY_LOCAL = {}                          # 旧版健康检测隔离回归兼容，运行时不使用

# sing-box 客户端（VLESS / VMess / Hysteria2 / Trojan / Shadowsocks 等）
SB_BIN      = resolve_bin("SINGBOX_BIN", "sing-box")
SB_DIR      = os.path.join(DATA_DIR, "singbox")
SB_BASE_PORT = 12800                    # 旧版兼容测试常量；新版使用私有随机端口
SB_RESTART_INTERVAL = 10
SB_LOCAL = {}                          # 旧版健康检测隔离回归兼容，运行时不使用

# 容器内把节点里的 127.0.0.1 / localhost 映射到宿主机别名（默认关闭）
HOST_ALIAS  = os.environ.get("HOST_ALIAS", "").strip()
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


# ------------------------------------------------------------------
# 配置
# ------------------------------------------------------------------
def is_direct_node(ob):
    """节点是否为直连类型（缺省 type 视为 direct）。"""
    return (ob.get("type") or "direct") == "direct"


QUOTA_PERIODS = ("day", "week", "month", "forever")
DEFAULT_QUOTA_PERIOD = "month"
MAX_GROUP_NAME_LEN = 80


def normalize_node_quota(ob):
    """补齐节点的流量上限设置，容忍旧配置缺字段。"""
    try:
        limit = float(ob.get("quota_mb", -1))
    except (TypeError, ValueError):
        limit = -1
    if limit < 0:
        limit = -1
    ob["quota_mb"] = limit
    if ob.get("quota_period") not in QUOTA_PERIODS:
        ob["quota_period"] = DEFAULT_QUOTA_PERIOD
    ob["quota_up"] = bool(ob.get("quota_up", True))
    ob["quota_down"] = bool(ob.get("quota_down", True))
    ob["auto_switch"] = bool(ob.get("auto_switch", True))
    return ob


def node_group(ob):
    """节点的分组序号；缺省或非法值统一视为第 1 组。"""
    raw = (ob or {}).get("group", DEFAULT_NODE_GROUP)
    if isinstance(raw, bool):
        return DEFAULT_NODE_GROUP
    try:
        group = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_NODE_GROUP
    return group if group >= 1 else DEFAULT_NODE_GROUP


def normalize_node_group(ob):
    """补齐旧配置 / 导入节点缺少的分组序号，默认全部在第 1 组。"""
    if isinstance(ob, dict):
        ob["group"] = node_group(ob)
    return ob


def group_caption(number):
    """Presentation only; routing continues to compare the numeric group ID."""
    raw = (C.get("group_names") or {}).get(str(number), "")
    name = str(raw or "").strip()
    return f"第 {number} 组" + (f" · {name}" if name and name != str(number) else "")


def normalize_group_names(value):
    """整理分组名称映射：键为分组序号，值非空字符串；等于默认序号名称省略。"""
    if not isinstance(value, dict):
        return {}
    out = {}
    for raw_group, raw_name in value.items():
        if isinstance(raw_group, bool) or not isinstance(raw_name, str):
            continue
        try:
            group = int(str(raw_group).strip())
        except (TypeError, ValueError):
            continue
        if group < 1:
            continue
        name = raw_name.strip()
        if not name or name == str(group):
            continue
        out[str(group)] = name[:MAX_GROUP_NAME_LEN]
    return out


# ------------------------------------------------------------------
# 节点国家 / 地区定位（国家、州 / 省、城市）
# ------------------------------------------------------------------
NODE_LOCATION_FIELDS = ("country", "country_code", "region", "city")
# 国家代码 -> 中文名（ISO 3166-1 alpha-2，另含 ISO 3166-2:US 州名）。
# 页面筛选标签、节点卡片和 GeoIP 查询结果都用这一份中文名。
GEO_NAMES_ZH = {"ad":"安道尔","ae":"阿拉伯联合酋长国","af":"阿富汗","ag":"安提瓜和巴布达","ai":"安圭拉","al":"阿尔巴尼亚","am":"亞美尼亞","ao":"安哥拉","aq":"南极洲","ar":"阿根廷","as":"美屬薩摩亞","at":"奥地利","au":"澳大利亚","aw":"阿魯巴","ax":"奥兰","az":"阿塞拜疆","ba":"波斯尼亚和黑塞哥维那","bb":"巴巴多斯","bd":"孟加拉国","be":"比利时","bf":"布吉納法索","bg":"保加利亚","bh":"巴林","bi":"蒲隆地","bj":"贝宁","bl":"聖巴泰勒米","bm":"百慕大","bn":"汶莱","bo":"玻利維亞","bq":"荷蘭加勒比區","br":"巴西","bs":"巴哈马","bt":"不丹","bv":"布韦岛","bw":"波札那","by":"白俄罗斯","bz":"伯利兹","ca":"加拿大","cc":"科科斯（基林）群島","cd":"刚果（金）","cf":"中非共和國","cg":"刚果（布）","ch":"瑞士","ci":"科特迪瓦","ck":"库克群岛","cl":"智利","cm":"喀麦隆","cn":"中华人民共和国","co":"哥伦比亚","cr":"哥斯达黎加","cu":"古巴","cv":"佛得角","cw":"库拉索","cx":"圣诞岛","cy":"賽普勒斯","cz":"捷克","de":"德国","dj":"吉布提","dk":"丹麦","dm":"多米尼克","do":"多明尼加","dz":"阿尔及利亚","ec":"厄瓜多尔","ee":"爱沙尼亚","eg":"埃及","eh":"西撒哈拉","er":"厄立特里亚","es":"西班牙","et":"埃塞俄比亚","eu":"欧盟","fi":"芬兰","fj":"斐濟","fk":"福克兰群岛","fm":"密克罗尼西亚联邦","fo":"法罗群岛","fr":"法国","ga":"加蓬","gb":"英国","gb-eng":"英格兰","gb-nir":"北爱尔兰","gb-sct":"蘇格蘭","gb-wls":"威爾斯","gd":"格林纳达","ge":"格鲁吉亚","gf":"法屬圭亞那","gg":"根西行政區","gh":"加纳","gi":"直布罗陀","gl":"格陵兰","gm":"冈比亚","gn":"几内亚","gp":"瓜德罗普","gq":"赤道几内亚","gr":"希腊","gs":"南乔治亚和南桑威奇群岛","gt":"危地马拉","gu":"關島","gw":"幾內亞比索","gy":"圭亚那","hk":"香港","hm":"赫德島和麥克唐納群島","hn":"洪都拉斯","hr":"克罗地亚","ht":"海地","hu":"匈牙利","id":"印度尼西亚","ie":"爱尔兰","il":"以色列","im":"曼島","in":"印度","io":"英屬印度洋領地","iq":"伊拉克","ir":"伊朗","is":"冰岛","it":"意大利","je":"澤西","jm":"牙买加","jo":"约旦","jp":"日本","ke":"肯尼亚","kg":"吉尔吉斯斯坦","kh":"柬埔寨","ki":"基里巴斯","km":"葛摩","kn":"聖克里斯多福及尼維斯","kp":"朝鲜民主主义人民共和国","kr":"韩国","kw":"科威特","ky":"開曼群島","kz":"哈萨克斯坦","la":"老挝","lb":"黎巴嫩","lc":"圣卢西亚","li":"列支敦斯登","lk":"斯里蘭卡","lr":"利比里亚","ls":"莱索托","lt":"立陶宛","lu":"卢森堡","lv":"拉脫維亞","ly":"利比亚","ma":"摩洛哥","mc":"摩纳哥","md":"摩尔多瓦","me":"蒙特內哥羅","mf":"法屬聖馬丁","mg":"马达加斯加","mh":"馬紹爾群島","mk":"北馬其頓","ml":"马里","mm":"缅甸","mn":"蒙古国","mo":"澳门","mp":"北马里亚纳群岛","mq":"馬提尼克","mr":"毛里塔尼亚","ms":"蒙特塞拉特","mt":"马耳他","mu":"毛里求斯","mv":"马尔代夫","mw":"马拉维","mx":"墨西哥","my":"马来西亚","mz":"莫桑比克","na":"纳米比亚","nc":"新喀里多尼亞","ne":"尼日尔","nf":"诺福克岛","ng":"奈及利亞","ni":"尼加拉瓜","nl":"荷兰","no":"挪威","np":"尼泊尔","nr":"諾魯","nu":"紐埃","nz":"新西兰","om":"阿曼","pa":"巴拿马","pe":"秘鲁","pf":"法屬玻里尼西亞","pg":"巴布亚新几内亚","ph":"菲律宾","pk":"巴基斯坦","pl":"波兰","pm":"圣皮埃尔和密克隆","pn":"皮特凯恩群岛","pr":"波多黎各","ps":"巴勒斯坦","pt":"葡萄牙","pw":"帛琉","py":"巴拉圭","qa":"卡塔尔","re":"留尼汪","ro":"羅馬尼亞","rs":"塞尔维亚","ru":"俄罗斯","rw":"卢旺达","sa":"沙特阿拉伯","sb":"所罗门群岛","sc":"塞舌尔","sd":"苏丹","se":"瑞典","sg":"新加坡","sh":"圣赫勒拿、阿森松和特里斯坦-达库尼亚","si":"斯洛文尼亚","sj":"斯瓦巴和扬马延","sk":"斯洛伐克","sl":"塞拉利昂","sm":"圣马力诺","sn":"塞内加尔","so":"索马里","sr":"蘇利南","ss":"南蘇丹","st":"圣多美和普林西比","sv":"萨尔瓦多","sx":"荷屬聖馬丁","sy":"叙利亚","sz":"斯威士兰","tc":"特克斯和凯科斯群岛","td":"乍得","tf":"法属南部和南极领地","tg":"多哥","th":"泰国","tj":"塔吉克斯坦","tk":"托克劳","tl":"东帝汶","tm":"土库曼斯坦","tn":"突尼西亞","to":"東加","tr":"土耳其","tt":"千里達及托巴哥","tv":"圖瓦盧","tw":"台湾","tz":"坦桑尼亚","ua":"乌克兰","ug":"乌干达","um":"美国本土外小岛屿","un":"联合国","us":"美国","us-ak":"阿拉斯加州","us-al":"亚拉巴马州","us-ar":"阿肯色州","us-az":"亚利桑那州","us-ca":"加利福尼亚州","us-co":"科罗拉多州","us-ct":"康涅狄格州","us-de":"特拉华州","us-fl":"佛罗里达州","us-ga":"佐治亚州","us-hi":"夏威夷州","us-ia":"艾奥瓦州","us-id":"爱达荷州","us-il":"伊利诺伊州","us-in":"印第安纳州","us-ks":"堪萨斯州","us-ky":"肯塔基州","us-la":"路易斯安那州","us-ma":"马萨诸塞州","us-md":"马里兰州","us-me":"缅因州","us-mi":"密歇根州","us-mn":"明尼苏达州","us-mo":"密苏里州","us-ms":"密西西比州","us-mt":"蒙大拿州","us-nc":"北卡罗来纳州","us-nd":"北达科他州","us-ne":"内布拉斯加州","us-nh":"新罕布什尔州","us-nj":"新泽西州","us-nm":"新墨西哥州","us-nv":"内华达州","us-ny":"纽约州","us-oh":"俄亥俄州","us-ok":"俄克拉何马州","us-or":"俄勒冈州","us-pa":"宾夕法尼亚州","us-ri":"罗德岛州","us-sc":"南卡罗来纳州","us-sd":"南达科他州","us-tn":"田纳西州","us-tx":"德克萨斯州","us-ut":"犹他州","us-va":"弗吉尼亚州","us-vt":"佛蒙特州","us-wa":"华盛顿州","us-wi":"威斯康星州","us-wv":"西弗吉尼亚州","us-wy":"怀俄明州","uy":"乌拉圭","uz":"乌兹别克斯坦","va":"梵蒂冈","vc":"圣文森特和格林纳丁斯","ve":"委內瑞拉","vg":"英屬維爾京群島","vi":"美屬維爾京群島","vn":"越南","vu":"瓦努阿图","wf":"瓦利斯和富圖納","ws":"萨摩亚","xk":"科索沃","ye":"也门","yt":"马约特","za":"南非","zm":"赞比亚","zw":"辛巴威"}
GEO_LOOKUP_TIMEOUT = 8.0
GEO_LOOKUP_CONCURRENCY = 6
GEO_CACHE_TTL = 24 * 60 * 60
GEO_CACHE = {}                  # host -> (过期 monotonic 时间, 位置 dict | None)
GEO_ZH_COUNTRY_CODES = {v: k.upper() for k, v in GEO_NAMES_ZH.items() if "-" not in k}


def normalize_node_location(ob):
    """补齐节点的国家 / 地区字段。

    旧配置、刚导入的节点都走这里：没有字段时给空串；DIRECT 不是国家出口，
    固定记为 本地 / 直连，让它也能出现在筛选里。真正的上游节点留空时会由
    _refresh_node_locations 自动定位（用户自己填过的不覆盖）。
    """
    if not isinstance(ob, dict):
        return ob
    for key in NODE_LOCATION_FIELDS:
        val = ob.get(key)
        ob[key] = str(val).strip() if val is not None else ""
    ob["country_code"] = ob["country_code"].upper()
    if is_direct_node(ob):
        if not ob["country"]:
            ob["country"] = "本地"
        if not ob["region"]:
            ob["region"] = "直连"
        ob["country_code"] = ""
    elif not ob["country_code"] and ob["country"]:
        ob["country_code"] = GEO_ZH_COUNTRY_CODES.get(ob["country"], "")
    return ob


def node_location_complete(ob):
    """节点是否已经同时填了国家 / 地区 和 州 / 省。DIRECT 视为完整。"""
    if not isinstance(ob, dict) or is_direct_node(ob):
        return True
    return bool(str(ob.get("country") or "").strip()
                and str(ob.get("region") or "").strip())


def node_location_host(ob):
    """返回节点实际连接的服务器主机名（sing-box 节点从分享链接里解析）。"""
    if not isinstance(ob, dict) or is_direct_node(ob):
        return ""
    if str(ob.get("type") or "") == "singbox":
        try:
            parsed = parse_node_config(str(ob.get("config") or ""))
        except Exception:
            return ""
        return str(parsed.get("server") or parsed.get("server_name") or "").strip()
    return str(ob.get("server") or "").strip()


def _zh_country_name(country_code, fallback=""):
    code = str(country_code or "").lower()
    return GEO_NAMES_ZH.get(code) or str(fallback or country_code or "").strip()


def _zh_region_name(country_code, region_code, fallback=""):
    key = f"{str(country_code or '').lower()}-{str(region_code or '').lower()}"
    if key in GEO_NAMES_ZH:
        return GEO_NAMES_ZH[key]
    return str(fallback or "").strip()


def _geo_http_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "ProxyConsole/1.0 (node location lookup)",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=GEO_LOOKUP_TIMEOUT) as resp:
        raw = resp.read(262144)
    return json.loads(raw.decode("utf-8", "ignore"))


def _geolocate_ip(ip):
    """查询单个 IP 的国家 / 地区；ipwho.is 优先，失败时回退到 ipapi.co。"""
    try:
        data = _geo_http_json("https://ipwho.is/" + quote(str(ip), safe=":"))
        if data.get("success") is False:
            raise ValueError(data.get("message") or "ipwho.is 查询失败")
        cc = str(data.get("country_code") or "").upper()
        return {
            "country": _zh_country_name(cc, data.get("country") or ""),
            "country_code": cc,
            "region": _zh_region_name(cc, data.get("region_code") or "",
                                      data.get("region") or ""),
            "city": str(data.get("city") or "").strip(),
        }
    except Exception:
        pass
    data = _geo_http_json("https://ipapi.co/" + quote(str(ip), safe=":") + "/json/")
    if data.get("error"):
        raise ValueError(str(data.get("reason") or "ipapi.co 查询失败"))
    cc = str(data.get("country_code") or "").upper()
    return {
        "country": _zh_country_name(cc, data.get("country_name") or ""),
        "country_code": cc,
        "region": _zh_region_name(cc, data.get("region_code") or "",
                                  data.get("region") or ""),
        "city": str(data.get("city") or "").strip(),
    }


def _resolve_host_ips(host):
    host = str(host or "").strip().strip("[]")
    if not host:
        return []
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except Exception:
        return []
    ips = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in ips:
            ips.append(ip)
    ips.sort(key=lambda x: ":" in x)     # IPv4 优先，GeoIP 对 IPv4 支持更稳
    return ips[:6]


def lookup_host_location(host):
    """查询主机（域名会先解析）的出口位置，带内存缓存。"""
    host = str(host or "").strip()
    if not host:
        return None
    now = time.monotonic()
    cached = GEO_CACHE.get(host)
    if cached and cached[0] > now:
        return cached[1]
    geo = None
    for ip in _resolve_host_ips(host):
        try:
            address = ipaddress.ip_address(ip)
            if not address.is_global or address.is_multicast:
                continue  # 内网、回环等地址无公网地理位置
            geo = _geolocate_ip(ip)
            break
        except Exception:
            continue
    if geo is None:
        GEO_CACHE[host] = (now + 300, None)       # 失败只缓存 5 分钟
        return None
    geo = {**geo, "host": host}
    GEO_CACHE[host] = (now + GEO_CACHE_TTL, geo)
    return geo


async def _geolocate_hosts_async(hosts):
    """并发查询多个主机的位置，返回和 hosts 等长的结果列表。"""
    sem = asyncio.Semaphore(GEO_LOOKUP_CONCURRENCY)

    async def one(host):
        host = str(host or "").strip()
        if not host:
            return {"ok": False, "host": "", "error": "没有服务器地址"}
        async with sem:
            geo = await asyncio.to_thread(lookup_host_location, host)
        if not geo:
            return {"ok": False, "host": host, "error": "定位服务查询失败"}
        return {"ok": True, **geo}

    keys = [str(host or "").strip() for host in hosts]
    unique = dict.fromkeys(keys)
    results = dict(zip(unique, await asyncio.gather(*(one(h) for h in unique))))
    return [dict(results[h]) for h in keys]


def apply_node_location(ob, geo, overwrite=False):
    """把定位结果写入节点；默认只补空字段，不动用户手填的内容。"""
    if not isinstance(ob, dict) or not isinstance(geo, dict) or is_direct_node(ob):
        return False
    changed = False
    for key in NODE_LOCATION_FIELDS:
        value = str(geo.get(key) or "").strip()
        if key == "country_code":
            value = value.upper()
        if not value:
            continue
        if overwrite or not str(ob.get(key) or "").strip():
            if str(ob.get(key) or "").strip() != value:
                ob[key] = value
                changed = True
    return changed


async def _refresh_node_locations():
    """为缺少国家 / 地区（或州 / 省）的节点自动定位，并写回配置。

    服务启动以及每次保存配置后都会调用，对后面新导入 / 新建的节点同样生效；
    用户已经填写的字段不会被覆盖。
    """
    snapshot = []
    for ob in list(C.get("outbounds") or []):
        if not isinstance(ob, dict) or node_location_complete(ob):
            continue
        snapshot.append((str(ob.get("name") or ""), node_location_host(ob)))
    if not snapshot:
        return 0
    results = await _geolocate_hosts_async([host for _, host in snapshot])
    changed = 0
    for (name, host), res in zip(snapshot, results):
        if not res.get("ok"):
            continue
        ob = next((o for o in (C.get("outbounds") or [])
                   if isinstance(o, dict) and o.get("name") == name), None)
        if ob is None or node_location_host(ob) != host:
            continue                        # 定位期间节点被删 / 改过了
        if node_location_complete(ob):
            continue                        # 用户已经手动填好了
        if apply_node_location(ob, res):
            changed += 1
    if changed:
        try:
            bump_config_rev()
            save_config(C)
            print(f"[geo] 已自动定位 {changed} 个节点的国家 / 地区", flush=True)
        except Exception as e:
            print(f"[geo] 保存定位结果失败: {e}", flush=True)
    return changed


# 事件循环对 task 只有弱引用：不保存引用的话，后台定位可能还没跑完就被回收。
GEO_TASKS = set()


def _schedule_node_locations():
    try:
        task = asyncio.create_task(_refresh_node_locations())
    except RuntimeError:
        return None
    GEO_TASKS.add(task)
    task.add_done_callback(GEO_TASKS.discard)
    return task


def normalize_rule_outbounds(cfg):
    """保留规则里的具名出口，不再强制改写成 PROXY。

    现在规则支持「默认代理出口（PROXY）」和任意自定义节点；旧版本曾把具名
    代理节点归一化成 PROXY，会让用户无法固定到某个节点。这里只做兼容占位，
    返回 0 表示不再改写任何规则。
    """
    return 0


def _valid_node_timestamp(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def ensure_node_timestamps(cfg, fallback):
    """给缺少 updated_at 的旧节点补一个时间，避免前端显示空白。

    旧配置里没有创建/更新时间可用，退回配置文件自身的修改时间，至少是一个
    稳定、可解释的近似值；后续任何一次保存都会把真实时间写进配置。
    """
    for ob in cfg.get("outbounds") or []:
        if not isinstance(ob, dict):
            continue
        if not _valid_node_timestamp(ob.get("updated_at")):
            ob["updated_at"] = fallback


def load_config():
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            try:
                cfg_mtime = os.path.getmtime(CONFIG_PATH)
            except OSError:
                cfg_mtime = time.time()
            for k, v in DEFAULT_CONFIG.items():
                cfg.setdefault(k, v)
            if not isinstance(cfg.get("bypass_domains"), list):
                cfg["bypass_domains"] = list(DEFAULT_BYPASS_DOMAINS)
            if not isinstance(cfg.get("auto_learn"), bool):
                cfg["auto_learn"] = True
            if not isinstance(cfg.get("follow_default_proxy"), bool):
                cfg["follow_default_proxy"] = True
            if not isinstance(cfg.get("auto_failover"), bool):
                cfg["auto_failover"] = True
            if not isinstance(cfg.get("rule_share_enabled"), bool):
                cfg["rule_share_enabled"] = False
            if not isinstance(cfg.get("rule_share_token"), str):
                cfg["rule_share_token"] = ""
            cfg["rule_share_token"] = cfg["rule_share_token"].strip()
            cfg["group_names"] = normalize_group_names(cfg.get("group_names"))
            for ob in cfg.get("outbounds") or []:
                if isinstance(ob, dict):
                    normalize_node_quota(ob)
                    normalize_node_location(ob)
                    normalize_node_group(ob)
            ensure_node_timestamps(cfg, cfg_mtime)
            for r in cfg.get("rules") or []:
                if not isinstance(r, dict) or not r.get("auto"):
                    continue
                kind = r.get("kind")
                r["kind"] = kind if kind in ("proxy", "direct") else "proxy"
                if not isinstance(r.get("fail_count"), int):
                    r["fail_count"] = 0
                if not isinstance(r.get("success_count"), int):
                    r["success_count"] = 0
                if not isinstance(r.get("created_at"), (int, float)):
                    r["created_at"] = 0
            restore_counters(DATA_DIR, cfg.get("rules", []))
            for key, default in FAILOVER_SETTINGS.items():
                if type(cfg.get(key)) is not int or not 1 <= cfg[key] <= 9007199254740991:
                    cfg[key] = default
            if type(cfg.get("action_idle_minutes")) is not int or cfg["action_idle_minutes"] < 1:
                cfg["action_idle_minutes"] = 60
            changed = normalize_rule_outbounds(cfg)
            metadata_fixed = normalize_auto_rule_metadata(cfg)
            ids_fixed = assign_rule_identities(cfg.get("rules", []))
            if changed or metadata_fixed or ids_fixed:
                try:
                    save_config(cfg)
                    if changed:
                        print(f"[config] 已把 {changed} 条规则的出口归一化为 "
                              f"{PROXY_ALIAS}（follow_default_proxy=true）", flush=True)
                    if metadata_fixed:
                        print(f"[config] 自检修正 {metadata_fixed} 条自动规则的 kind，"
                              f"使其与实际出口一致", flush=True)
                except Exception as e:
                    print(f"[config] 规则出口归一化后写入配置失败: {e}", flush=True)
            return cfg
        except Exception as e:
            print(f"[warn] 配置损坏，回退默认值: {e}", flush=True)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for ob in cfg.get("outbounds") or []:
        if isinstance(ob, dict):
            normalize_node_quota(ob)
            normalize_node_location(ob)
            normalize_node_group(ob)
    ensure_node_timestamps(cfg, time.time())
    assign_rule_identities(cfg.get("rules", []))
    return cfg


def save_config(cfg, directory=None):
    path = CONFIG_PATH if directory is None else os.path.join(directory, "config.json")
    directory = directory or DATA_DIR
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        stored = dict(cfg)
        stored["rules"] = [{k: v for k, v in r.items() if k not in RUNTIME_FIELDS}
                           if r.get("auto") or r.get("action_group") else r for r in cfg.get("rules", [])]
        json.dump(stored, f, ensure_ascii=False, indent=2)
    save_counters(directory, cfg.get("rules", []))
    os.replace(tmp, path)


# ------------------------------------------------------------------
# 节点备份 / 恢复
# ------------------------------------------------------------------
def node_fingerprint(ob):
    """节点内容指纹：忽略 updated_at，用来判断两个节点是否同一份配置。"""
    if not isinstance(ob, dict):
        return ""
    o = {k: v for k, v in ob.items() if k != "updated_at"}
    return json.dumps(o, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def node_content_fingerprint(ob):
    """只比较连接参数（忽略名称、备注、更新时间），用于识别重复导入。

    旧配置里的节点可能省略空字段，新导入的节点会补全所有字段；
    这里统一补默认值并忽略空值差异，避免同一个节点被当成两个。
    """
    if not isinstance(ob, dict):
        return ""
    t = str(ob.get("type") or "direct").lower()
    out = {"type": t}
    for k in ("server", "username", "password", "auth", "sni", "obfs",
              "protocol", "alpn", "config"):
        v = ob.get(k)
        out[k] = str(v).strip() if v is not None else ""
    try:
        out["port"] = int(ob.get("port") or 0)
    except (TypeError, ValueError):
        out["port"] = 0
    out["insecure"] = bool(ob.get("insecure"))
    for k in ("up_mbps", "down_mbps"):
        try:
            out[k] = int(ob.get(k) or 0)
        except (TypeError, ValueError):
            out[k] = 0
    if t == "singbox":
        out["config"] = _normalized_singbox_config(out["config"])
    return json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalized_singbox_config(config):
    """把分享链接 / 出站 JSON 统一成规范化的出站配置文本，用于判断是否同一节点。

    导出时会把节点转成 sing-box 出站 JSON，而列表里原有的 singbox 节点
    多半还是分享链接；两者表达的是同一份配置，指纹必须一致，导入时才能
    自动识别为重复节点并跳过。
    """
    s = str(config or "").strip()
    if not s:
        return ""
    try:
        parsed = parse_node_config(s)
        if isinstance(parsed, dict) and parsed.get("type"):
            normalized = {k: v for k, v in parsed.items() if k != "tag"}
            return json.dumps(normalized, ensure_ascii=False,
                              sort_keys=True, separators=(",", ":"))
    except Exception:
        pass
    if "://" in s:
        s = s.split("#", 1)[0]
    if s.startswith("{"):
        try:
            s = json.dumps(json.loads(s), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
        except Exception:
            pass
    return s


def outbounds_fingerprint(obs):
    return json.dumps([node_fingerprint(ob) for ob in (obs or [])],
                      ensure_ascii=False, separators=(",", ":"))


def _is_backup_filename(name):
    if re.fullmatch(r"config-\d{8}-\d{6}(?:-manual)?(?:-\d+)?\.json", name):
        return True
    if re.match(r"^config\.json\.bak", name):
        return True
    return name.startswith("config") and name.endswith(".json") and "backup" in name


def prune_node_backups():
    """只清理本程序生成的备份，保留最近 MAX_NODE_BACKUPS 份。"""
    try:
        names = [n for n in os.listdir(BACKUP_DIR)
                 if re.fullmatch(r"config-\d{8}-\d{6}(?:-manual)?(?:-\d+)?\.json", n)]
    except OSError:
        return
    def mtime(n):
        try:
            return os.path.getmtime(os.path.join(BACKUP_DIR, n))
        except OSError:
            return 0
    names.sort(key=mtime)
    for name in names[:-MAX_NODE_BACKUPS] if MAX_NODE_BACKUPS > 0 else names:
        try:
            os.remove(os.path.join(BACKUP_DIR, name))
        except OSError:
            pass


def create_node_backup(cfg, manual=False):
    """把 cfg 的节点列表备份到 DATA_DIR/backups，返回备份文件名。"""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    suffix = "-manual" if manual else ""
    name = f"config-{stamp}{suffix}.json"
    path = os.path.join(BACKUP_DIR, name)
    i = 2
    while os.path.exists(path):
        name = f"config-{stamp}{suffix}-{i}.json"
        path = os.path.join(BACKUP_DIR, name)
        i += 1
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    prune_node_backups()
    return name


def _backup_candidates():
    """找出所有可用的配置备份文件（含旧版本留下的手动备份）。"""
    found = []
    seen = set()
    for dirpath, dirnames, filenames in os.walk(DATA_DIR):
        rel = os.path.relpath(dirpath, DATA_DIR)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= 2:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames
                       if d not in ("hysteria", "singbox", "__pycache__", ".git")]
        for fn in filenames:
            if not _is_backup_filename(fn):
                continue
            path = os.path.join(dirpath, fn)
            if path == CONFIG_PATH or path in seen:
                continue
            try:
                if os.path.getsize(path) > MAX_BACKUP_FILE_BYTES:
                    continue
            except OSError:
                continue
            seen.add(path)
            found.append(path)
    found.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return found[:60]


def list_node_backups(limit_nodes=500):
    """返回备份列表 + 去重后的历史节点，供前端做「节点恢复」。"""
    current_names = set()
    current_ids = set()
    for ob in C.get("outbounds", []) or []:
        if not isinstance(ob, dict):
            continue
        name = str(ob.get("name") or "").strip()
        if name:
            current_names.add(name)
        key = node_content_fingerprint(ob) + "|name=" + name.casefold()
        current_ids.add(hashlib.sha1(key.encode("utf-8")).hexdigest()[:16])

    backups = []
    records = {}
    for path in _backup_candidates():
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        obs = data.get("outbounds") if isinstance(data, dict) else None
        if not isinstance(obs, list):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = time.time()
        rel = os.path.relpath(path, DATA_DIR)
        bid = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
        label = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
        source = "自动备份" if os.path.dirname(path) == BACKUP_DIR else "历史备份"
        if "-manual" in os.path.basename(path):
            source = "手动备份"
        backups.append({
            "id": bid,
            "time": mtime,
            "label": label,
            "source": source,
            "node_count": len([x for x in obs if isinstance(x, dict) and x.get("name")]),
        })

        for ob in obs:
            if not isinstance(ob, dict):
                continue
            name = str(ob.get("name") or "").strip()
            if not name or name.upper() in (PROXY_ALIAS, DIRECT_ALIAS):
                continue
            t = str(ob.get("type") or "direct")
            if t not in ("direct", "http", "socks5", "hysteria", "singbox"):
                continue
            # 用归一化连接参数 + 名称做去重：旧配置省略空字段、新配置补全空字段，
            # 不应因此把同一个节点显示成两条历史记录。
            fp = node_content_fingerprint(ob) + "|name=" + name.casefold()
            nid = hashlib.sha1(fp.encode("utf-8")).hexdigest()[:16]
            rec = records.get(nid)
            if rec is None:
                rec = {
                    "id": nid,
                    "node": ob,
                    "count": 0,
                    "first_seen": mtime,
                    "last_seen": mtime,
                    "sources": [],
                }
                records[nid] = rec
            rec["count"] += 1
            rec["first_seen"] = min(rec["first_seen"], mtime)
            rec["last_seen"] = max(rec["last_seen"], mtime)
            if len(rec["sources"]) < 5 and label not in rec["sources"]:
                rec["sources"].append(label)

    nodes = sorted(records.values(), key=lambda r: (-r["last_seen"],
                                                    str((r["node"] or {}).get("name") or "")))
    for rec in nodes:
        name = str((rec["node"] or {}).get("name") or "").strip()
        rec["in_current"] = name in current_names
        rec["same_as_current"] = rec["id"] in current_ids
    return {
        "backups": backups,
        "nodes": nodes[:limit_nodes],
        "total_nodes": len(nodes),
        "current_names": sorted(current_names),
    }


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


def _managed_env_int(name, default, low, high):
    try:
        return max(low,min(high,int(os.environ.get(name,default))))
    except (TypeError,ValueError):
        return default


MANAGED_IDLE_TTL = _managed_env_int("PROXY_MANAGED_IDLE_TTL",180,15,3600)
_MANAGED_TEST_CONTEXT = contextvars.ContextVar("managed_test_context",default=None)
_TUNNEL_STREAM_GUARD = contextvars.ContextVar("tunnel_stream_guard",default=None)
_MANAGED_TEST_TASKS = set()
_MANAGED_TEST_ENDING = False
_MANAGED_TEST_SEMAPHORES = weakref.WeakKeyDictionary()


def _managed_key(ob):
    if ob["type"] == "singbox":
        return str(ob.get("config") or "")
    # Exactly the fields consumed by build_hysteria_config; names and metadata
    # do not reinitialize a healthy active client generation.
    return json.dumps([ob.get(k) for k in ("server","port","auth","obfs","alpn",
                        "protocol","sni","insecure","up_mbps","down_mbps")],
                      ensure_ascii=False,separators=(",",":"))


def _managed_runtime_config(ob, port, user, pw):
    if ob["type"] == "singbox":
        outbound = parse_node_config(ob.get("config"))
        if HOST_ALIAS and outbound.get("server"):
            outbound["server"] = resolve_host(outbound["server"])
        cfg = build_singbox_config(outbound, port)
        # Production keeps the original outbound/route semantics. Private
        # health checks deliberately use their more restrictive independent cfg.
        cfg["log"] = {"level":"info","timestamp":False}
        cfg["inbounds"][0].update(tag="health-in",users=[dict(username=user,password=pw)])
        return cfg
    cfg = json.loads(build_hysteria_config(ob, port))
    cfg["lazy_start"] = True
    cfg["socks5"].update(user=user,password=pw)
    return cfg


def _managed_context(ob):
    kind=ob["type"]
    binary=SB_BIN if kind=="singbox" else HY_BIN
    def config(port,user,pw):
        try:
            return _managed_runtime_config(ob,port,user,pw)
        except Exception as exc:
            raise ProbeSetupError("config_error","节点配置无法生成本地代理客户端") from exc
    return private_client(kind,config,binary,popen_kwargs,prefix="proxy-runtime-")


_SB_POOL=ManagedPool("singbox",_managed_context,_managed_key,idle_seconds=MANAGED_IDLE_TTL,
                     restart_interval=SB_RESTART_INTERVAL)
_HY_POOL=ManagedPool("hysteria",_managed_context,_managed_key,idle_seconds=MANAGED_IDLE_TTL,
                     restart_interval=HY_RESTART_INTERVAL)


def _managed_pool(ob):
    return _SB_POOL if ob.get("type")=="singbox" else _HY_POOL if ob.get("type")=="hysteria" else None


def _test_session(ob):
    current = _MANAGED_TEST_CONTEXT.get()
    if current and current[:3] == (ob.get("type"),ob.get("name"),_managed_key(ob)):
        return current[3]
    return None


@asynccontextmanager
async def _managed_test_slot(lane):
    # Two independent one-process lanes: user tests never starve actual failover
    # or automatic route probes. Both queues acquire before starting a child.
    if _MANAGED_TEST_ENDING:
        raise ProbeSetupError("tester_error","检测客户端正在退出")
    loop=asyncio.get_running_loop()
    sems=_MANAGED_TEST_SEMAPHORES.setdefault(loop,{})
    sem=sems.setdefault(lane,asyncio.Semaphore(1))
    task=asyncio.current_task()
    _MANAGED_TEST_TASKS.add(task)
    try:
        async with sem:
            if _MANAGED_TEST_ENDING:
                raise ProbeSetupError("tester_error","检测客户端正在退出")
            yield
    finally:
        _MANAGED_TEST_TASKS.discard(task)


@asynccontextmanager
async def _managed_test_scope(ob, lane="manual"):
    if not _managed_pool(ob) or _test_session(ob) is not None:
        yield
        return
    async with _managed_test_slot(lane):
        async with _managed_context(ob) as session:
            token=_MANAGED_TEST_CONTEXT.set((ob["type"],ob["name"],_managed_key(ob),session))
            try:
                yield
            finally:
                _MANAGED_TEST_CONTEXT.reset(token)


def _retire_failed_managed(ob):
    pool=_managed_pool(ob or {})
    if pool:
        pool.retire_failed(ob)


def _effective_proxy_names():
    """Deduplicate all enabled manual/learned rules' actual proxy selections.

    PROXY resolves to the current default; a group supplies failover candidates,
    not warm residents. The default also handles forced/automatic fallback.
    Use the same resolver as actual routing, not the automatic rule's "kind"
    label (it may be stale). A disabled health node or DIRECT cannot be warm.
    This runs on config revision/startup, never per forwarded packet.
    """
    values = {str(r.get("outbound") or "").strip()
              for r in C.get("rules", []) if isinstance(r,dict) and r.get("enabled", True)}
    selected = {ob["name"] for value in values
                if (ob := resolve_rule_outbound(value)) is not None
                and not is_direct_node(ob) and not node_invalid(ob)}
    default = default_proxy_outbound()
    if default is not None:
        selected.add(default["name"])
    return selected


def _refresh_managed_warm_names():
    names = _effective_proxy_names()
    _HY_POOL.set_warm_names(names)
    _SB_POOL.set_warm_names(names)


def reconcile_hysteria():
    _HY_POOL.sync(C.get("outbounds",[]),warm_names=_effective_proxy_names())


def reconcile_singbox():
    _SB_POOL.sync(C.get("outbounds",[]),warm_names=_effective_proxy_names())


def hysteria_alive(name):
    return _HY_POOL.alive(name)


def singbox_alive(name):
    return _SB_POOL.alive(name)


async def _managed_watchdog(pool):
    # Only maintain existing resources; never restart a dormant configured node.
    while True:
        await asyncio.sleep(15)
        try:
            await pool.maintain()
        except Exception as exc:
            print(f"[{pool.kind}] 客户端回收检查失败: {type(exc).__name__}",flush=True)


async def hysteria_watchdog():
    await _managed_watchdog(_HY_POOL)


async def singbox_watchdog():
    await _managed_watchdog(_SB_POOL)


def stop_hysteria():
    _HY_POOL.abort()


def stop_singbox():
    _SB_POOL.abort()


# ------------------------------------------------------------------
# 规则匹配
# ------------------------------------------------------------------
def normalize_host(host):
    """统一主机名：去掉 IPv6 方括号与末尾点，统一小写。"""
    h = str(host or "").strip().rstrip(".")
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h.rstrip(".").lower()


_UNPARSED = object()


def _target_ip(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def rule_match(rule, host, ip=_UNPARSED):
    t = (rule.get("type") or "").lower()
    v = (rule.get("value") or "").strip().lower().rstrip(".")
    h = normalize_host(host) if ip is _UNPARSED else host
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
            if ip is _UNPARSED:
                ip = _target_ip(h)
            return ip is not None and ip in network(rule.get("value"))
        except ValueError:
            return False
    return False


@lru_cache(maxsize=8)
def _bypass_index(entries):
    # 配置可能原地编辑，按内容缓存，避免每次请求重新解析固定网段。
    domains, addresses, ranges = set(), set(), []
    for raw in entries:
        entry = normalize_host(raw).lstrip("*").lstrip(".")
        if not entry:
            continue
        if "/" in entry:
            try:
                ranges.append(network(entry))
            except ValueError:
                pass
        else:
            domains.add(entry)
            address = _target_ip(entry)
            if address is not None:
                addresses.add(address)
    return domains, addresses, ranges


def match_bypass(host, ip=_UNPARSED):
    """目标是否命中绕过列表。匹配成功时始终直连。"""
    h = normalize_host(host) if ip is _UNPARSED else host
    if not h:
        return False
    if ip is _UNPARSED:
        ip = _target_ip(h)
    domains, addresses, ranges = _bypass_index(tuple(C.get("bypass_domains") or ()))
    if ip is not None:
        return ip in addresses or any(ip in block for block in ranges)
    while h:
        if h in domains:
            return True
        h = h.partition(".")[2]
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
    if not ob or (ob.get("type") or "direct") == "direct" or node_invalid(ob):
        return None
    return ob


def resolve_rule_outbound(value):
    """解析分流的出口。

    - `PROXY` 是保留值，始终解析为当前的默认代理出口；
    - `DIRECT` 是保留值，始终解析为当前配置的直连节点；
    - 其他名称一律按自定义节点处理，固定使用该节点，不再受
      follow_default_proxy 影响；节点已被删除时返回 None。
    """
    name = str(value or "").strip()
    if name.upper() == PROXY_ALIAS:
        if node_invalid(find_outbound(C.get("final_outbound"))):
            return None
        return default_proxy_outbound() or find_direct_outbound()
    if name.upper() == DIRECT_ALIAS:
        return find_direct_outbound()
    return find_outbound(name)


def is_default_proxy_rule(rule):
    """规则的出口是否为「默认代理出口」（PROXY 别名）。"""
    return str((rule or {}).get("outbound") or "").strip().upper() == PROXY_ALIAS


_route_index = None
_share_cache = {}


def _current_route_index():
    global _route_index
    rules = C.get("rules", [])
    if len(rules) < 64:
        return None
    if _route_index is None or _route_index.rules is not rules or _route_index.size != len(rules):
        _route_index = RouteIndex(rules)
    return _route_index


def route_candidates(host, ip=_UNPARSED):
    index = _current_route_index()
    if index is None:
        return C.get("rules", [])
    if ip is _UNPARSED:
        host = normalize_host(host)
        ip = _target_ip(host)
    return index.candidates(host, include_cidrs=ip is not None)


def select_outbound(host):
    """选择出站，返回 (outbound, meta)。

    匹配顺序：绕过列表（直连）→ 分流规则 → 兜底直连。
    meta["reason"] 为 bypass / rule / fallback。
    """
    host = normalize_host(host)
    ip = _target_ip(host)
    if match_bypass(host, ip):
        return find_direct_outbound(), {"reason": "bypass"}
    for r in route_candidates(host, ip):
        if not r.get("enabled", True):
            continue
        if rule_match(r, host, ip):
            ob = resolve_rule_outbound(r.get("outbound"))
            return ob, {"reason": "rule", "rule": r,
                        "follow_default": is_default_proxy_rule(r),
                        "requested": str(r.get("outbound") or "").strip()}
    return find_direct_outbound(), {"reason": "fallback"}


def build_rule_share_payload():
    """构造共享给扩展的规则数据：只下发代理规则。

    自动学到的直连规则和手动/绕过直连规则都不下发。扩展一旦拿到直连规则，
    就会把对应域名固定直连：浏览器真实直连失败（例如被运营商拦截返回
    403/404）时既不尝试代理，也不会把失败上报给后端，只能一直卡在直连。
    `direct` 保留为空数组只为兼容旧版扩展的响应结构；扩展也不应该再同步
    或使用直连规则。没有命中代理规则的域名由扩展先尝试直连、失败后再探测
    代理。
    """
    proxy, seen = [], set()
    for r in C.get("rules") or []:
        if not isinstance(r, dict) or not r.get("enabled", True):
            continue
        rtype = str(r.get("type") or "").lower()
        if rtype not in ("domain", "domain-suffix", "domain-keyword", "ip-cidr"):
            continue
        value = str(r.get("value") or "").strip()
        if not value:
            continue
        if rtype == "ip-cidr":
            try:
                ipaddress.ip_network(value, strict=False)
            except ValueError:
                continue
        ob = resolve_rule_outbound(r.get("outbound"))
        if ob is None or is_direct_node(ob):
            # 直连规则（包括自动学到的直连）只保留在后端，不约束浏览器。
            continue
        key = (rtype, value.lower())
        if key in seen:
            continue
        seen.add(key)
        proxy.append({"type": rtype, "value": value})

    return {"direct": [], "proxy": proxy}


def bump_config_rev():
    global CONFIG_REV, _route_index
    _route_index = None
    _share_cache.clear()
    CONFIG_REV += 1
    RULE_BYTES.sync_rules(C.get("rules", []))
    if _ACTION_TARGETS:
        active = {r["id"] for r in C["rules"] if r.get("action_group")}
        for rid in _ACTION_TARGETS.keys() - active:
            del _ACTION_TARGETS[rid]
    _refresh_managed_warm_names()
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


def _status_rule_counts():
    total = proxy = direct = 0
    for rule in C.get("rules", []):
        if rule.get("auto"):
            total += 1
            kind = rule.get("kind") or "proxy"
            if kind == "proxy":
                proxy += 1
            elif kind == "direct":
                direct += 1
    return dict(auto_rules=total, auto_proxy_rules=proxy, auto_direct_rules=direct)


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
        "id": "auto-" + secrets.token_hex(16),
        "traffic_uid": secrets.token_hex(16),
        "type": rtype,
        "value": value,
        "outbound": outbound,
        "enabled": True,
        "auto": True,
        "kind": "direct" if kind == "direct" else "proxy",
        "fail_count": 0,
        "success_count": 0,
        "created_at": time.time(),
        "remark": AUTO_DIRECT_REMARK if kind == "direct" else AUTO_RULE_REMARK,
    }


LEARN_LOCK = asyncio.Lock()


async def learn_route(host, outbound=PROXY_ALIAS, kind="proxy"):
    """自动学习一条分流规则并持久化，返回新建的规则（未添加时返回 False）。

    kind=proxy：直连失败、默认代理连接成功；
    kind=direct：未命中规则且直连已通过真实 TLS 握手验证。
    """
    h = normalize_host(host)
    ip = _target_ip(h)
    if not h or match_bypass(h, ip):
        return False
    reported_direct_failure = False
    if kind == "direct" and client_reports_direct_failure(h):
        # 浏览器已经报告这个域名直连失败并改走代理。即使后端探测能直连，
        # 也不能再学成直连，否则共享给扩展后又会强制浏览器直连。
        reported_direct_failure = True
        kind = "proxy"
        outbound = PROXY_ALIAS
    async with LEARN_LOCK:
        # 并发的同域名请求可能已经加过规则
        for r in route_candidates(h, ip):
            if r.get("enabled", True) and rule_match(r, h, ip):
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
        elif reported_direct_failure:
            print(f"[learn] {h} 浏览器已报告直连失败，已添加代理规则 "
                  f"{rule['type']} {rule['value']} -> 默认代理出口", flush=True)
        else:
            print(f"[learn] {h} 直连不可用，已添加规则 {rule['type']} {rule['value']} "
                  f"-> 默认代理出口 {outbound}", flush=True)
        return rule


def _http_response_signature(head, body, host):
    """把一次 HTTPS GET 响应转成可用于比较的摘要；格式异常返回 None。"""
    try:
        lines = head.split(b"\r\n")
        m = re.match(rb"HTTP/\d(?:\.\d)?\s+(\d{3})\b", lines[0].strip())
        if not m:
            return None
        status = int(m.group(1))
        headers = {}
        for line in lines[1:]:
            if b":" not in line:
                continue
            k, v = line.split(b":", 1)
            headers[k.strip().lower().decode("latin-1", "replace")] = (
                v.strip().decode("latin-1", "replace"))
        location = headers.get("location", "")
        if location:
            try:
                u = urlparse(location)
                if not u.scheme:
                    u = urlparse(urljoin(f"https://{host}/", location))
                location = (f"{u.scheme.lower()}://{(u.hostname or '').lower()}"
                            f"{u.path or '/'}")
            except Exception:
                pass
        ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        return {
            "status": status,
            "location": location,
            "content_type": ctype,
            "body_len": len(body),
        }
    except Exception:
        return None


def _response_signature_matches(a, b, check_body=True):
    """两次 HTTPS 响应是否看起来来自同一个站点（用于和代理结果对照）。"""
    if not a or not b:
        return False
    if a.get("status") != b.get("status"):
        return False
    if (a.get("location") or "") != (b.get("location") or ""):
        return False
    if (a.get("content_type") or "") != (b.get("content_type") or ""):
        return False
    if check_body:
        la = int(a.get("body_len") or 0)
        lb = int(b.get("body_len") or 0)
        # 一边返回很小的拦截/门户页，另一边是正常大页面，说明直连不可用。
        if max(la, lb) >= 4096 and min(la, lb) < max(la, lb) * 0.25:
            return False
    return True


def _probe_response_usable(sig):
    return bool(sig) and int(sig.get("status") or 0) < 500


# 直连探测拿到这些状态码时不能算“直连成功”：它们往往是运营商/网关的
# 拦截页（例如 b111.net 直连一直 403/404），而不是网站真正可用的响应。
DIRECT_PROBE_REJECT_STATUSES = frozenset({403, 404})


_sample_error = contextvars.ContextVar("sample_error", default="无响应")


def _sample_error_name(exc):
    if isinstance(exc, socket.gaierror):
        return "DNS解析失败"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "超时"
    if isinstance(exc, ssl.SSLError):
        return "TLS失败"
    if isinstance(exc, ConnectionResetError):
        return "连接重置"
    if isinstance(exc, ConnectionRefusedError):
        return "连接被拒绝"
    return "请求失败"


async def _https_fetch_signature(ob, host, timeout=5.0, label="检测"):
    try:
        async with _managed_test_scope(ob,lane="route"):
            return await _https_fetch_signature_impl(ob,host,timeout,label)
    except (ProbeSetupError,OSError) as exc:
        _sample_error.set("检测客户端未就绪")
        print(f"[detect] {label} 本地检测客户端未就绪: {type(exc).__name__}",flush=True)
        return None


async def _https_fetch_signature_impl(ob, host, timeout=5.0, label="检测"):
    """通过指定出口做一次完整的 HTTPS GET（校验证书），返回响应摘要。

    只做 TLS 握手不够：有的线路握手能成功，但后续 HTTP 请求会被重置；
    还有的会被导向拦截页 / 地区门户页。这里读取真实 HTTP 响应，供后续
    与代理出口的响应做对照。
    """
    conn = None
    try:
        conn = await _open_https_tunnel(ob, host, 443, timeout, verify=True)
        host_header = f"[{host}]" if ":" in host and _is_ip(host) else host
        req = (
            "GET / HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "User-Agent: Mozilla/5.0 (compatible; ProxyConsole-Detect/1.0)\r\n"
            "Accept: */*\r\n"
            "Connection: close\r\n\r\n"
        )
        await conn.write(req.encode("ascii"))
        head, body = await conn.read_headers(limit=65536)
        sig = _http_response_signature(head, body, host)
        if sig is None:
            raise ConnectionError("HTTP 响应格式异常")
        return sig
    except Exception as e:
        _sample_error.set(_sample_error_name(e))
        print(f"[detect] {label} {host}:443 HTTPS 请求失败: "
              f"{type(e).__name__}: {e}", flush=True)
        return None
    finally:
        if conn is not None:
            await conn.close()


_probe_failure = contextvars.ContextVar("probe_failure", default="tls")


_direct_checks = {}


async def _shared_direct_check(ob, target):
    """同一出口和域名的并发请求只共享验证结果，不共享消费者的 TCP 流。"""
    key = (target, ob.get("name"), CONFIG_REV)
    pending = _direct_checks.get(key)
    if pending is None:
        async def check():
            _probe_failure.set("tls")
            ok = await _direct_tls_ok(ob, target)
            return ok, _probe_failure.get()

        pending = asyncio.create_task(check())
        _direct_checks[key] = pending

        def finished(task):
            _direct_checks.pop(key, None)
            if not task.cancelled():
                task.exception()  # 所有等待方都断开时也回收异常
        pending.add_done_callback(finished)
    ok, reason = await asyncio.shield(pending)
    _probe_failure.set(reason)
    return ok


async def _direct_tls_ok(ob, target, timeout=5.0):
    """验证「直连」这条路是否真的可用。

    先用带 SNI、校验证书的 TLS 握手排除 TCP 能连但 TLS 被重置 / 证书被劫持；
    再真正发送一次 HTTPS GET 并读回 HTTP 响应，排除握手后请求被拦截的情况。
    直连返回 403/404 时还会通过默认代理出口再请求一次做对照：代理能拿到
    正常且不同的响应才说明直连拿到的是拦截页，不能随便把 404 站点都改走代理。
    """
    _probe_failure.set("tls")
    if not ob or (ob.get("type") or "direct") != "direct":
        return True
    sig = await _https_fetch_signature(ob, target, timeout, label="直连")
    if sig and (sig["status"] == 429 or sig["status"] >= 500):
        _probe_failure.set("limited" if sig["status"] == 429 else "server")
        return False
    if not _probe_response_usable(sig):
        return False
    if int(sig.get("status") or 0) not in DIRECT_PROBE_REJECT_STATUSES:
        return True
    proxy = default_proxy_outbound()
    if proxy is None:
        return False
    proxy_sig = await _https_fetch_signature(proxy, target, timeout, label="代理")
    if not _probe_response_usable(proxy_sig):
        # 代理也不可用时无法证明直连是拦截页，保留原来的页面
        return True
    _probe_failure.set("http")
    return _response_signature_matches(sig, proxy_sig)


def is_auto_direct_rule(rule):
    return bool(rule) and bool(rule.get("auto")) \
        and (rule.get("kind") or "proxy") == "direct"


def _auto_direct_key(rule):
    return (rule or {}).get("id") or f"obj-{id(rule)}"


def auto_direct_needs_probe(rule):
    """自动直连规则是否需要在本次使用前复核 TLS。

    刚学过/刚探测通过的规则在 AUTO_DIRECT_VERIFY_TTL 内直接复用结果；
    超过 TTL（或从未探测过，例如旧版本只按 TCP 学到的规则）就重新握手。
    """
    if not is_auto_direct_rule(rule):
        return False
    verified = AUTO_DIRECT_VERIFIED.get(_auto_direct_key(rule))
    return verified is None or (time.monotonic() - verified) > AUTO_DIRECT_VERIFY_TTL


def mark_auto_direct_verified(rule):
    AUTO_DIRECT_VERIFIED[_auto_direct_key(rule)] = time.monotonic()


def forget_auto_direct_verified(rule):
    AUTO_DIRECT_VERIFIED.pop(_auto_direct_key(rule), None)


def rule_outbound_is_direct(cfg, rule):
    """按配置里的出口判断一条规则最终是否直连（不依赖运行中的全局 C）。"""
    name = str((rule or {}).get("outbound") or "").strip()
    if name.upper() == DIRECT_ALIAS:
        return True
    if name.upper() == PROXY_ALIAS:
        return False
    for ob in (cfg or {}).get("outbounds") or []:
        if isinstance(ob, dict) and ob.get("name") == name:
            return is_direct_node(ob)
    return False


def _normalize_direct_trial_metadata(rule):
    """清理已经失效的直连试用标记；返回修正数量。

    用户手动接管（manual / 手动修正）、把规则改回代理或关闭 auto 后，
    旧试用不能再影响这条规则。合法的试用保留，并补齐进度字段。
    """
    trial = rule.get("direct_trial")
    if trial is None:
        return 0
    if (not isinstance(trial, dict) or not rule.get("auto")
            or (rule.get("kind") or "proxy") != "direct"
            or rule.get("manual")
            or "手动修正" in str(rule.get("remark") or "")
            or not isinstance(trial.get("before"), dict)):
        rule.pop("direct_trial", None)
        return 1
    fixed = 0
    for key, default in (("attempts", 0), ("successes", 0),
                         ("limit", AUTO_DIRECT_TRIAL_LIMIT)):
        value = trial.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            trial[key] = default
            fixed += 1
    if not isinstance(trial.get("token"), str) or not trial.get("token"):
        trial["token"] = secrets.token_hex(6)
        fixed += 1
    return fixed


def normalize_auto_rule_metadata(cfg):
    """自检自动规则的基础字段，保证 kind 与 outbound 始终一致。

    用户在控制台把自动规则的出口改成直连/代理后，旧版本只更新 outbound，
    可能出现 kind 与实际出口不一致。这里统一按出口推导 kind，返回修正数量。
    """
    fixed = 0
    for r in (cfg or {}).get("rules") or []:
        if not isinstance(r, dict):
            continue
        if not r.get("auto"):
            # 升级成手动 / 关闭自动规则后，旧试用必须一起清掉。
            if r.get("direct_trial") is not None:
                r.pop("direct_trial", None)
                fixed += 1
            continue
        expected = "direct" if rule_outbound_is_direct(cfg, r) else "proxy"
        if r.get("kind") != expected:
            r["kind"] = expected
            fixed += 1
        if not isinstance(r.get("fail_count"), int):
            r["fail_count"] = 0
        if not isinstance(r.get("success_count"), int):
            r["success_count"] = 0
        if not isinstance(r.get("created_at"), (int, float)):
            r["created_at"] = 0
        fixed += _normalize_direct_trial_metadata(r)
    return fixed


def trust_level(rule):
    successes = int(rule.get("success_count") or 0)
    recent = rule.get("recent_results", "")
    ratio = (recent.count("1") / len(recent) if len(recent) >= 20 else
             successes / max(1, successes + int(rule.get("fail_count") or 0)))
    return max(i for i, (minimum, rate, _) in enumerate(TRUST_TIERS)
               if successes >= minimum and ratio >= rate)


async def _probe_direct_connectivity(timeout=CONNECTIVITY_PROBE_TIMEOUT):
    if await _probe_connectivity_host(CONNECTIVITY_PROBE_HOST, timeout / 2):
        return True
    return any(await asyncio.gather(*(_probe_connectivity_host(host, timeout / 2)
                                      for host in ("www.qq.com", "www.bing.com"))))


async def _probe_connectivity_host(host, timeout):
    for port in CONNECTIVITY_PROBE_PORTS:
        writer = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout,
            )
            return True
        except Exception:
            continue
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
    return False


async def direct_internet_ok(force=False, timeout=CONNECTIVITY_PROBE_TIMEOUT,
                             max_age=CONNECTIVITY_CACHE_TTL):
    """多站点直连验证，结果短暂缓存，避免每条失败连接都多探测一次。"""
    now = time.monotonic()
    if (not force and DIRECT_CONNECTIVITY.get("checked")
            and now - DIRECT_CONNECTIVITY.get("at", -1e9) < max_age):
        return bool(DIRECT_CONNECTIVITY.get("ok"))
    async with DIRECT_CONNECTIVITY_LOCK:
        now = time.monotonic()
        was_checked = bool(DIRECT_CONNECTIVITY.get("checked"))
        last_at = DIRECT_CONNECTIVITY.get("at", -1e9)
        if was_checked:
            age = now - last_at
            # 无论是否 force，直连探测最多每秒一次，避免断网时无限重试
            if age < CONNECTIVITY_MIN_PROBE_INTERVAL:
                return bool(DIRECT_CONNECTIVITY.get("ok"))
            if not force and age < max_age:
                return bool(DIRECT_CONNECTIVITY.get("ok"))
        previous = DIRECT_CONNECTIVITY.get("ok")
        ok = await _probe_direct_connectivity(timeout=timeout)
        DIRECT_CONNECTIVITY.update({"checked": True, "ok": ok, "at": time.monotonic()})
        if not ok and (not was_checked or previous is not False):
            if not DIRECT_CONNECTIVITY.get("down_since"):
                DIRECT_CONNECTIVITY["down_since"] = time.time()
            print(f"[net] 直连多个探测站点失败，"
                  f"暂不自动学习代理", flush=True)
            add_notification(
                "warning", "network_down",
                f"直连探测失败，暂停自动学习代理",
                f"直连探测多个探测站点（端口 "
                f"{'/'.join(str(p) for p in CONNECTIVITY_PROBE_PORTS)}）失败，"
                f"暂不根据直连失败调整规则。已配置的代理继续按实际连接结果转发。",
                dedupe_key="network-down", cooldown=30,
            )
        elif ok and was_checked and previous is False:
            down_since = float(DIRECT_CONNECTIVITY.get("down_since") or 0)
            elapsed = max(0.0, time.time() - down_since) if down_since else 0.0
            DIRECT_CONNECTIVITY["down_since"] = 0.0
            duration = f"（直连探测异常约 {fmt_uptime(elapsed)}）" if elapsed >= 1 else ""
            print(f"[net] 直连多个探测站点恢复，继续允许自动学习", flush=True)
            add_notification(
                "info", "network_up",
                "直连探测已恢复",
                f"直连探测多个探测站点恢复{duration}，"
                f"恢复自动学习和故障判定。",
                dedupe_key="network-up", cooldown=30,
            )
        return ok


def _parse_client_proxy_hosts(headers):
    """解析扩展上报的「浏览器直连失败」域名（逗号分隔，去重限长）。"""
    raw = (headers or {}).get(CLIENT_PROXY_HOSTS_HEADER) or ""
    if not raw:
        return []
    hosts, seen = [], set()
    for item in raw.split(","):
        h = normalize_host(item)
        if not h or h in seen or len(h) > 253:
            continue
        if any(ch in h for ch in " \t\r\n"):
            continue
        seen.add(h)
        hosts.append(h)
        if len(hosts) >= MAX_CLIENT_REPORTED_HOSTS:
            break
    return hosts


def _prune_client_direct_failures(now=None):
    now = time.monotonic() if now is None else now
    for h, until in list(CLIENT_DIRECT_FAILURES.items()):
        if until <= now:
            CLIENT_DIRECT_FAILURES.pop(h, None)


def client_reports_direct_failure(host):
    """浏览器是否已报告该域名（或它的父域名）直连失败。"""
    h = normalize_host(host)
    if not h:
        return False
    _prune_client_direct_failures()
    return any(h == reported or h.endswith("." + reported)
               for reported in CLIENT_DIRECT_FAILURES)


def _demote_auto_direct_rule(rule, remark):
    if not is_auto_direct_rule(rule):
        return False
    rule["outbound"] = PROXY_ALIAS
    rule["kind"] = "proxy"
    rule.pop("direct_trial", None)
    rule["demoted_at"] = time.time()
    _switch_state(rule, rule["demoted_at"])
    rule["remark"] = remark
    forget_auto_direct_verified(rule)
    return True


def record_client_direct_failures(hosts):
    """浏览器反馈单独统计，只触发对照复测。"""
    if not hosts:
        return []
    now = time.monotonic()
    for h in hosts:
        CLIENT_DIRECT_FAILURES[h] = now + CLIENT_DIRECT_FAILURE_TTL
    targets = [(h, _target_ip(h)) for h in map(normalize_host, hosts)]
    for rule in C.get("rules", []):
        if (is_auto_direct_rule(rule) and rule.get("enabled", True)
                and not _auto_rule_manual_locked(rule)
                and any(rule_match(rule, h, ip) for h, ip in targets)):
            record_direct_rule_failure(rule, "client")
    return []


def _auto_rule_self_check_candidate(rule):
    """自检时值得重新探测直连的自动规则：当前是代理，但曾直连成功或被浏览器报告降级。"""
    if not isinstance(rule, dict) or not rule.get("auto"):
        return False
    if (rule.get("kind") or "proxy") != "proxy":
        return False
    if rule.get("manual"):
        return False
    remark = str(rule.get("remark") or "")
    if "手动修正" in remark:
        return False
    if rule.get("demoted_at"):
        return True
    if "浏览器直连失败" in remark or "自动降级" in remark:
        return True
    return int(rule.get("success_count") or 0) > 0


async def self_check_auto_rules(probe=True):
    """对所有自动学习的规则做一次自检。

    - 基础字段：kind 必须与实际出口一致（用户手动改出口后尤其容易不一致）；
    - 对“曾被浏览器报告直连失败而改成代理、但曾经直连成功”的规则重新做多次
      完整 HTTPS 请求探测，并与默认代理出口的响应对照；直连稳定可用且结果
      一致才恢复为直连规则，否则保持代理。
    """
    summary = {
        "total": 0, "proxy": 0, "direct": 0,
        "metadata_fixed": 0, "candidates": 0,
        "repaired": 0, "kept_proxy": 0, "skipped": "",
    }
    async with LEARN_LOCK:
        summary["metadata_fixed"] = normalize_auto_rule_metadata(C)
        if summary["metadata_fixed"]:
            bump_config_rev()
            save_config(C)
        auto_rules = [r for r in C.get("rules", [])
                      if isinstance(r, dict) and r.get("auto")]
        summary["total"] = len(auto_rules)
        summary["direct"] = sum(1 for r in auto_rules
                                if (r.get("kind") or "proxy") == "direct")
        summary["proxy"] = summary["total"] - summary["direct"]

    if not probe or not summary["proxy"]:
        print(f"[selfcheck] 自动规则自检：共 {summary['total']} 条"
              f"（代理 {summary['proxy']} / 直连 {summary['direct']}），"
              f"元数据修正 {summary['metadata_fixed']} 条", flush=True)
        return summary

    candidates = []
    for rule in auto_rules:
        if (not _auto_rule_self_check_candidate(rule) or not rule.get("enabled", True)
                or rule.get("next_probe_at") or match_bypass(rule.get("value", ""))):
            continue
        if str(rule.get("type") or "") not in ("domain", "domain-suffix"):
            continue
        host = normalize_host(rule.get("value"))
        if host and not _manual_route_for(host):
            candidates.append((rule, host))
    summary["candidates"] = len(candidates)
    if not candidates:
        print(f"[selfcheck] 自动规则自检：共 {summary['total']} 条"
              f"（代理 {summary['proxy']} / 直连 {summary['direct']}），"
              f"元数据修正 {summary['metadata_fixed']} 条，无需重新探测", flush=True)
        return summary

    if not await direct_internet_ok(force=True):
        summary["skipped"] = "offline"
        summary["kept_proxy"] = len(candidates)
        print(f"[selfcheck] 本机直连多个探测站点失败，"
              f"跳过自动规则直连复测（保留现有 {len(candidates)} 条代理规则）",
              flush=True)
        return summary

    results = await _classify_batch(candidates, 3.0, AUTO_RULE_PERIODIC_CONCURRENCY)

    repaired = 0
    switched = []
    async with LEARN_LOCK:
        for (rule, _host), result in zip(candidates, results):
            if result != "direct":
                continue
            current = _find_rule(rule)
            if current is None or not current.get("auto"):
                continue
            if (current is not rule or not current.get("enabled", True)
                    or current.get("next_probe_at") or _auto_rule_manual_locked(current)):
                continue
            if (current.get("kind") or "proxy") != "proxy":
                continue
            _start_auto_direct_trial(
                current, "self_check", AUTO_SELF_CHECK_REMARK, time.time())
            switched.append(current)
            repaired += 1
        if repaired:
            bump_config_rev()
            save_config(C)
    if switched:
        _notify_direct_trial_started(switched, source="self_check")
    summary["repaired"] = repaired
    summary["kept_proxy"] = len(candidates) - repaired
    print(f"[selfcheck] 自动规则自检：共 {summary['total']} 条"
          f"（代理 {summary['proxy']} / 直连 {summary['direct']}），"
          f"元数据修正 {summary['metadata_fixed']} 条，"
          f"复测 {summary['candidates']} 条：恢复直连 {repaired} 条，"
          f"保持代理 {summary['kept_proxy']} 条", flush=True)
    return summary


async def classify_auto_rule_host(host, timeout=AUTO_DETECT_TIMEOUT, *, details=None):
    """同域名并发复用同一轮结果和摘要，摘要只交给本轮调用者。"""
    async def compare():
        report = {}
        result = await _compare_routes(host, timeout, report)
        return result, report.get(host)

    task = _probe_tasks.get(host)
    if task is None:
        task = asyncio.create_task(compare())
        _probe_tasks[host] = task
        task.add_done_callback(lambda _: _probe_tasks.pop(host, None))
    result, report = await asyncio.shield(task)
    if details is not None and report:
        details[host] = report
    return result


_probe_tasks = {}


async def _classify_batch(candidates, timeout, concurrency, progress=None, *, details=None):
    """同一批次每个域名只探测一组，按规则原顺序返回。"""
    hosts = dict.fromkeys(host for _, host in candidates)
    sem = asyncio.Semaphore(concurrency)
    if progress is not None:
        progress.update(total=len(hosts), done=0)

    async def classify(host):
        async with sem:
            try:
                return await classify_auto_rule_host(host, timeout=timeout, details=details)
            finally:
                if progress is not None:
                    progress["done"] += 1

    results = await asyncio.gather(*(classify(h) for h in hosts), return_exceptions=True)
    by_host = dict(zip(hosts, results))
    return [by_host[h] for _, h in candidates]


async def _compare_routes(host, timeout, details=None):
    direct, proxy = find_direct_outbound(), default_proxy_outbound()
    stop = asyncio.Event()
    proxy_done = asyncio.Event()
    proxy_ok = False
    clock = asyncio.get_running_loop().time
    direct_samples, proxy_samples = [], []

    async def sample(ob, count, label, samples, *, confirm_direct=False):
        responses = []
        for i in range(count if ob else 0):
            if stop.is_set():
                break
            delay = AUTO_DETECT_ATTEMPT_DELAY if i else 0
            # 仅可能降级时保留最后一次直连。代理较晚才确认可用时，
            # 立即用这一份预算复核；代理已先完成则保留正常采样间隔。
            if (confirm_direct and i > 0 and i == count - 1 and proxy
                    and not proxy_done.is_set()
                    and all(x["status"] in DIRECT_PROBE_REJECT_STATUSES for x in responses)):
                started = clock()
                await proxy_done.wait()
                delay = 0 if proxy_ok else max(0, delay - (clock() - started))
            if delay and not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except asyncio.TimeoutError:
                    pass
            if stop.is_set():
                break
            _sample_error.set("无响应")
            started = clock()
            sig = await _https_fetch_signature(ob, host, timeout, label=label)
            if details is not None:
                code = sig["status"] if sig else _sample_error.get()
                samples.append(f"{code}/{round((clock() - started) * 1000)}ms")
            if sig and sig["status"] == 429:
                stop.set()
                return None
            if sig and sig["status"] >= 500:
                stop.set()
                return "server"
            if _probe_response_usable(sig):
                responses.append(sig)
        return responses

    async def sample_proxy():
        nonlocal proxy_ok
        try:
            result = await sample(proxy, AUTO_DETECT_PROXY_ATTEMPTS, "代理", proxy_samples)
            proxy_ok = (isinstance(result, list) and len(result) == AUTO_DETECT_PROXY_ATTEMPTS
                        and all(x["status"] < 400 for x in result))
            return result
        finally:
            proxy_done.set()

    d, p = await asyncio.gather(
        sample(direct, AUTO_DETECT_DIRECT_ATTEMPTS, "直连", direct_samples, confirm_direct=True),
        sample_proxy())
    if d is None or p is None:
        return "limited"
    if "server" in (d, p):
        return "server"
    if not d and not p:
        return "invalid"
    if len(d) == AUTO_DETECT_DIRECT_ATTEMPTS and all(_response_signature_matches(d[0], x, check_body=False)
                           for x in d[1:]):
        if not p or all(_response_signature_matches(x, y) for x in d for y in p):
            return "direct"
        # 地区页面或动态内容不同，不能单凭页面差异推翻直连。
        if not all(x["status"] in DIRECT_PROBE_REJECT_STATUSES for x in d):
            return "unstable"
    if proxy_ok and (not d or all(x["status"] in DIRECT_PROBE_REJECT_STATUSES for x in d)):
        if details is not None:
            details[host] = f"直连 {'、'.join(direct_samples)}，代理 {'、'.join(proxy_samples)}"
        return "proxy"
    return "unstable"


def _auto_rule_manual_locked(rule):
    """规则是否被用户手动修正过（检测不应覆盖用户的选择）。"""
    if not isinstance(rule, dict):
        return False
    if rule.get("manual"):
        return True
    return "手动修正" in str(rule.get("remark") or "")


def _active_direct_trial(rule):
    """返回仍在生效的直连试用状态；没有试用时返回 None。"""
    if not isinstance(rule, dict) or not rule.get("auto"):
        return None
    if (rule.get("kind") or "proxy") != "direct":
        return None
    if _auto_rule_manual_locked(rule):
        return None
    trial = rule.get("direct_trial")
    if not isinstance(trial, dict):
        return None
    return trial


def _start_auto_direct_trial(rule, source, remark, now=None):
    """把代理规则切换为直连，并开启前 50 次消费者调用的试用观察。"""
    now = time.time() if now is None else now
    before = {key: rule[key] for key in AUTO_DIRECT_TRIAL_BEFORE_FIELDS
              if key in rule}
    trial = {
        "token": secrets.token_hex(6),
        "source": source,
        "started_at": now,
        "attempts": 0,
        "successes": 0,
        "limit": AUTO_DIRECT_TRIAL_LIMIT,
        "before": before,
    }
    rule["outbound"] = DIRECT_ALIAS
    rule["kind"] = "direct"
    _switch_state(rule, now)
    rule.pop("demoted_at", None)
    rule["remark"] = remark
    rule["self_check_at"] = now
    rule["direct_trial"] = trial
    rule["last_direct_trial_result"] = "in_progress"
    rule.pop("last_direct_trial_completed_at", None)
    mark_auto_direct_verified(rule)
    return trial


def _direct_trial_source_label(source):
    return {
        "periodic": "每 24 小时自动巡检",
        "self_check": "启动自动规则自检",
        "auto_detect": "手动自动检测",
    }.get(str(source or ""), "自动规则检测")


def _notify_direct_trial_started(rules, source="periodic"):
    """把代理→直连的试用开始写入通知中心。"""
    items = [r for r in (rules or []) if isinstance(r, dict)]
    if not items:
        return None
    shown = items[:AUTO_RULE_PERIODIC_LIST_LIMIT]
    lines = [
        f"{_direct_trial_source_label(source)}：{len(items)} 条自动学习代理规则"
        f"经直连复测通过，已改为直连。",
        f"正在观察每条规则修改后的前 {AUTO_DIRECT_TRIAL_LIMIT} 次消费者连接（调用）；"
        "允许偶发失败，复测确认后才回滚。",
        "代理 → 直连：",
    ]
    lines.extend(f"- {r.get('value') or '—'}" for r in shown)
    if len(items) > len(shown):
        lines.append(f"……另有 {len(items) - len(shown)} 条未列出")
    message = "\n".join(lines)
    if len(message) > AUTO_RULE_PERIODIC_MESSAGE_LIMIT:
        suffix = "\n……（内容过长已截断，完整规则请查看分流规则列表）"
        message = message[:AUTO_RULE_PERIODIC_MESSAGE_LIMIT - len(suffix)].rstrip() + suffix
    title_prefix = "自动规则巡检" if source == "periodic" else (
        "自动规则自检" if source == "self_check" else "自动规则检测")
    return add_notification(
        "warning", "auto_self_check",
        f"{title_prefix}：{len(items)} 条代理规则已改为直连，观察前 "
        f"{AUTO_DIRECT_TRIAL_LIMIT} 次连接",
        message,
        rule=_rule_label(items[0]),
    )


def _rollback_auto_direct_trial(rule, reason, detail=""):
    """直连试用中复测确认直连失效后，恢复试用前的代理规则。"""
    trial = _active_direct_trial(rule)
    if trial is None:
        return False
    now = time.time()
    before = trial.get("before") if isinstance(trial.get("before"), dict) else {}
    for key in AUTO_DIRECT_TRIAL_BEFORE_FIELDS:
        if key in before:
            rule[key] = before[key]
        else:
            rule.pop(key, None)
    if "outbound" not in before:
        rule["outbound"] = PROXY_ALIAS
    if "kind" not in before:
        rule["kind"] = "proxy"
    attempt = int(trial.get("attempts") or 0)
    _switch_state(rule, now)
    rule["demoted_at"] = now
    rule.pop("direct_trial", None)
    rule["last_fail_at"] = now
    rule["last_fail_kind"] = "tls" if reason == "tls" else (
        "client" if reason == "client" else "connect")
    rule["last_direct_trial_result"] = "rolled_back"
    rule["last_direct_trial_rollback_at"] = now
    rule["last_direct_trial_rollback_reason"] = reason
    rule["last_direct_trial_rollback_attempt"] = attempt
    forget_auto_direct_verified(rule)
    bump_config_rev()
    try:
        save_config(C)
    except Exception as e:
        print(f"[selfcheck] 直连试用回滚写入配置失败: {e}", flush=True)

    label = {
        "connect": "TCP 连接失败",
        "tls": "直连 TLS/HTTPS 验证失败",
        "client": "浏览器报告直连失败",
    }.get(str(reason or ""), str(reason or "连接失败"))
    if detail:
        label += f"（{str(detail)[:300]}）"
    value = rule.get("value") or "—"
    notice = add_notification(
        "warning", "auto_self_check",
        f"自动规则回滚：{value} 直连试用失败，已恢复代理",
        f"规则 {_rule_label(rule) or value} 在改为直连后的第 {attempt} 次消费者调用失败："
        f"{label}。\n"
        f"已立即回滚：kind=proxy，outbound={rule.get('outbound') or PROXY_ALIAS}，"
        f"并清除直连试用状态（保留历史计数）。\n"
        f"来源：{_direct_trial_source_label(trial.get('source'))}。",
        rule=_rule_label(rule),
    )
    print(f"[selfcheck] 直连试用失败，已回滚 {value}：{label}", flush=True)
    return notice


def _complete_auto_direct_trial(rule, trial=None):
    """消费者调用成功率达标：结束试用并确认保留直连。"""
    trial = trial if isinstance(trial, dict) else (rule.get("direct_trial") or {})
    if not isinstance(trial, dict) or not trial:
        return False
    now = time.time()
    limit = int(trial.get("limit") or AUTO_DIRECT_TRIAL_LIMIT)
    source = str(trial.get("source") or "")
    rule.pop("direct_trial", None)
    rule["last_direct_trial_result"] = "passed"
    rule["last_direct_trial_completed_at"] = now
    if source == "periodic":
        rule["remark"] = AUTO_RULE_PERIODIC_REMARK_CONFIRMED
    SUCCESS_DIRTY.discard(rule.get("id") or f"obj-{id(rule)}")
    bump_config_rev()
    try:
        save_config(C)
    except Exception as e:
        print(f"[selfcheck] 直连试用通过状态写入配置失败: {e}", flush=True)
    value = rule.get("value") or "—"
    add_notification(
        "info", "auto_self_check",
        f"直连试用通过：{value} 观察期达标",
        f"规则 {_rule_label(rule) or value} 改为直连后的连接成功率达标，"
        f"已结束观察并确认保留直连分流（kind=direct，outbound=DIRECT）。",
        rule=_rule_label(rule),
    )
    print(f"[selfcheck] 直连试用通过：{value} 观察期达标",
          flush=True)
    return True


def _auto_rule_undo_snapshot(rule):
    return {k: rule[k] for k in AUTO_RULE_UNDO_FIELDS if k in rule}


def _auto_rule_undo_matches(rule, snapshot):
    snap = snapshot if isinstance(snapshot, dict) else {}
    for key in AUTO_RULE_UNDO_MATCH_FIELDS:
        if key == "manual":
            if bool(rule.get("manual")) != bool(snap.get("manual")):
                return False
        elif key in snap:
            if key not in rule or rule.get(key) != snap.get(key):
                return False
        elif key in rule:
            return False
    return True


def _manual_route_for(host):
    """不要对被手动规则接管的目标另行发起直连对照探测。"""
    ip = _target_ip(host)
    for rule in route_candidates(host, ip):
        if rule.get("enabled", True) and rule_match(rule, host, ip):
            return not rule.get("auto") or _auto_rule_manual_locked(rule)
    return False


def _auto_rule_detect_host(rule):
    """返回可做 TLS 检测的主机名；无法检测的规则返回空字符串。"""
    if not isinstance(rule, dict):
        return ""
    if str(rule.get("type") or "").lower() not in ("domain", "domain-suffix"):
        return ""
    host = normalize_host(rule.get("value")).lstrip(".")
    if not host or any(ch in host for ch in "*/ \t\r\n"):
        return ""
    return host


def _auto_detect_list_line(items, label, fmt):
    lines = []
    for item in items[:AUTO_DETECT_LIST_LIMIT]:
        lines.append(fmt(item))
    if len(items) > AUTO_DETECT_LIST_LIMIT:
        lines.append(f"……{label}另有 {len(items) - AUTO_DETECT_LIST_LIMIT} 条未列出")
    return lines


def _auto_detect_notification_message(summary):
    d2p = summary.get("direct_to_proxy") or []
    p2d = summary.get("proxy_to_direct") or []
    invalid_rules = summary.get("invalid_rules") or []
    lines = []
    if summary.get("offline"):
        lines.append(
            f"本机直连网络不可用，已跳过本次检测（自动规则 {summary.get('total', 0)} 条）。"
            "恢复联网后请重新检测。")
    else:
        lines.append(
            f"共检测 {summary.get('checked', 0)} 条自动规则："
            f"有效 {summary.get('valid', 0)} 条，无效 {summary.get('invalid', 0)} 条，"
            f"已切换出口 {summary.get('changed', 0)} 条，跳过 {summary.get('skipped', 0)} 条。")
        if summary.get("checked", 0) == 0:
            lines.append("没有可检测的自动规则（仅域名类规则可检测；已停用、手动修正或非域名规则会跳过）。")
        # 发生直连/代理归属变化的规则优先展示。
        if d2p or p2d:
            lines.append("【已切换出口｜优先展示】")
            lines.extend(_auto_detect_list_line(
                d2p, "直连→代理",
                lambda x: f"直连 → 代理：{x.get('value') or '—'}"
                          f"（{x.get('detail') or '直连不可用或响应异常，代理可用'}）"))
            lines.extend(_auto_detect_list_line(
                p2d, "代理→直连",
                lambda x: f"代理 → 直连：{x.get('value') or '—'}"
                          f"（直连多次检测通过且与代理一致；观察前 50 次消费者调用，"
                          f"复测确认后回滚）"))
        if invalid_rules:
            lines.append("【检测无效｜直连与代理均不可用】")
            lines.extend(_auto_detect_list_line(
                invalid_rules, "无效规则",
                lambda x: f"{x.get('value') or '—'}（保持{'直连' if x.get('kind') == 'direct' else '代理'}）"))
        if summary.get("waiting"):
            lines.append(f"结果待确认 {summary['waiting']} 条，暂时保持原出口。")
        elif not d2p and not p2d and not invalid_rules and summary.get("checked", 0) > 0:
            lines.append("未发现需要切换出口或无效的规则。")
        reasons = summary.get("skipped_reasons") or {}
        parts = []
        if reasons.get("disabled"):
            parts.append(f"已停用 {reasons['disabled']} 条")
        if reasons.get("manual"):
            parts.append(f"手动指定出口 {reasons['manual']} 条")
        if reasons.get("unsupported"):
            parts.append(f"非域名规则 {reasons['unsupported']} 条")
        if reasons.get("bypass"):
            parts.append(f"绕过代理 {reasons['bypass']} 条")
        if reasons.get("no_recent_traffic"):
            parts.append(f"近 3 天无流量 {reasons['no_recent_traffic']} 条")
        if parts:
            lines.append("跳过：" + "、".join(parts))
    message = "\n".join(lines)
    if len(message) > AUTO_DETECT_MESSAGE_LIMIT:
        suffix = "\n……（内容过长已截断，完整规则请查看分流规则列表）"
        message = message[:AUTO_DETECT_MESSAGE_LIMIT - len(suffix)].rstrip() + suffix
    return message


def _notify_auto_detect_result(summary, undo=None):
    changed = int(summary.get("changed") or 0)
    invalid = int(summary.get("invalid") or 0)
    offline = bool(summary.get("offline"))
    if offline:
        title = "自动规则检测已跳过：直连探测不可用"
    elif changed:
        title = f"自动规则检测：{changed} 条规则已切换出口"
    elif invalid:
        title = f"自动规则检测：{invalid} 条规则无效"
    else:
        title = "自动规则检测完成"
    add_notification(
        "warning" if (offline or changed or invalid) else "info",
        "auto_detect", title,
        _auto_detect_notification_message(summary),
        undo=undo,
    )


async def detect_auto_rules(probe=True, notify=True, timeout=AUTO_DETECT_TIMEOUT, *, recent_only=False, progress=None):
    """手动检测所有可检测的自动学习规则是否仍然有效。

    对域名规则同时验证直连与默认代理出口：
    - 直连可用：代理规则改回直连规则；
    - 直连不可用、代理可用：直连规则改为代理规则；
    - 两者都不可用：保持原出口并标记为无效。

    已停用、被用户手动修正、非域名类型或命中绕过列表的规则会跳过。
    检测结果（已切换的规则优先）写入页面通知。
    """
    started_at = time.time()
    summary = {
        "total": 0, "checked": 0, "valid": 0, "invalid": 0, "changed": 0,
        "skipped": 0, "skipped_reasons": {}, "metadata_fixed": 0,
        "direct_to_proxy": [], "proxy_to_direct": [], "invalid_rules": [],
        "offline": False, "duration": 0.0,
    }
    async with LEARN_LOCK:
        fixed = normalize_auto_rule_metadata(C)
        summary["metadata_fixed"] = fixed
        if fixed:
            bump_config_rev()
            try:
                save_config(C)
            except Exception as e:
                print(f"[detect] 自动规则元数据写入配置失败: {e}", flush=True)
        auto_rules = [r for r in C.get("rules", [])
                      if isinstance(r, dict) and r.get("auto")]
    summary["total"] = len(auto_rules)
    reasons = {k: 0 for k in ("disabled", "manual", "unsupported", "bypass")}
    candidates = []
    reasons["no_recent_traffic"] = 0
    for rule in auto_rules:
        if not rule.get("enabled", True):
            reasons["disabled"] += 1
            continue
        if _auto_rule_manual_locked(rule):
            reasons["manual"] += 1
            continue
        host = _auto_rule_detect_host(rule)
        if not host:
            reasons["unsupported"] += 1
            continue
        if match_bypass(host):
            reasons["bypass"] += 1
            continue
        if _manual_route_for(host):
            reasons["manual"] += 1
            continue
        if recent_only and not auto_rule_has_recent_traffic(rule, now=started_at):
            reasons["no_recent_traffic"] += 1
            continue
        candidates.append((rule, host))
    summary["skipped_reasons"] = reasons
    summary["skipped"] = sum(reasons.values())
    if not probe or not candidates:
        summary["checked"] = 0
        summary["skipped"] += len(candidates)
        summary["duration"] = round(time.time() - started_at, 2)
        if notify:
            _notify_auto_detect_result(summary)
        print(f"[detect] 自动规则检测：没有可检测的规则（共 {summary['total']} 条，"
              f"跳过 {summary['skipped']} 条）", flush=True)
        return summary

    if not await direct_internet_ok(force=True):
        summary["offline"] = True
        summary["checked"] = 0
        summary["skipped"] += len(candidates)
        summary["duration"] = round(time.time() - started_at, 2)
        if notify:
            _notify_auto_detect_result(summary)
        print("[detect] 本机直连网络不可用，跳过自动规则检测", flush=True)
        return summary

    snapshots = {id(r): (r.get("kind"), r.get("last_check_at"), r.get("last_success_at"))
                 for r, _ in candidates}
    details = {}
    results = await _classify_batch(candidates, timeout, AUTO_DETECT_CONCURRENCY, progress,
                                    details=details)

    now = time.time()
    d2p, p2d, invalid_rules, undo_changes = [], [], [], []
    valid = 0
    waiting = 0
    changed_any = False
    async with LEARN_LOCK:
        for (rule, host), result in zip(candidates, results):
            if isinstance(result, BaseException):
                print(f"[detect] {host} 检测异常: {type(result).__name__}: {result}",
                      flush=True)
                result = "invalid"
            current = _find_rule(rule)
            if current is None or not current.get("auto") \
                    or not current.get("enabled", True) \
                    or _auto_rule_manual_locked(current) \
                    or _auto_rule_detect_host(current) != host:
                summary["skipped"] += 1
                continue
            kind_before, checked_before, success_before = snapshots[id(rule)]
            if (current is not rule or current.get("kind") != kind_before
                    or current.get("last_check_at") != checked_before
                    or (result == "proxy" and current.get("last_success_at") != success_before)):
                summary["skipped"] += 1
                continue
            before = _auto_rule_undo_snapshot(current)
            kind = current.get("kind") or "proxy"
            decision = _review_result(current, result, now)
            if decision == "wait" and result != "invalid":
                changed_any = True
                if result == "proxy" and kind == "proxy":
                    current["last_check_result"] = "ok"
                    valid += 1
                else:
                    waiting += 1
                continue
            if result == "invalid":
                current["last_check_result"] = "invalid"
                invalid_rules.append({
                    "id": current.get("id") or "",
                    "type": current.get("type") or "",
                    "value": current.get("value") or host,
                    "kind": kind,
                })
                changed_any = True
                continue
            target_kind = "direct" if result == "direct" else "proxy"
            if kind == target_kind:
                current["last_check_result"] = "ok"
                if target_kind == "direct":
                    mark_auto_direct_verified(current)
                valid += 1
                changed_any = True
                continue
            if target_kind == "direct":
                _start_auto_direct_trial(
                    current, "auto_detect", AUTO_DETECT_REMARK_DIRECT, now)
                current["last_check_result"] = "proxy_to_direct"
                current["last_check_from"] = "proxy"
                p2d.append({
                    "id": current.get("id") or "",
                    "type": current.get("type") or "",
                    "value": current.get("value") or host,
                })
            else:
                current["outbound"] = PROXY_ALIAS
                current["kind"] = "proxy"
                _switch_state(current, now)
                current["demoted_at"] = now
                current["remark"] = AUTO_DETECT_REMARK_PROXY
                current["last_check_result"] = "direct_to_proxy"
                current["last_check_from"] = "direct"
                current.pop("direct_trial", None)
                forget_auto_direct_verified(current)
                d2p.append({
                    "detail": details.get(host, ""),
                    "id": current.get("id") or "",
                    "type": current.get("type") or "",
                    "value": current.get("value") or host,
                })
            undo_changes.append({
                "id": current.get("id") or "",
                "value": current.get("value") or host,
                "before": before,
                "after": _auto_rule_undo_snapshot(current),
            })
            valid += 1
            changed_any = True
        if changed_any:
            bump_config_rev()
            try:
                save_config(C)
            except Exception as e:
                print(f"[detect] 自动规则检测结果写入配置失败: {e}", flush=True)
    summary.update({
        "checked": len(candidates),
        "valid": valid, "waiting": waiting,
        "invalid": len(invalid_rules),
        "changed": len(d2p) + len(p2d),
        "direct_to_proxy": d2p,
        "proxy_to_direct": p2d,
        "invalid_rules": invalid_rules,
        "duration": round(time.time() - started_at, 2),
    })
    if notify:
        undo = ({"type": "auto_detect", "changes": undo_changes}
                if undo_changes else None)
        _notify_auto_detect_result(summary, undo=undo)
    print(f"[detect] 自动规则检测：共检测 {summary['checked']} 条，"
          f"有效 {summary['valid']} 条，无效 {summary['invalid']} 条，"
          f"切换出口 {summary['changed']} 条"
          f"（直连→代理 {len(d2p)} / 代理→直连 {len(p2d)}），"
          f"跳过 {summary['skipped']} 条", flush=True)
    return summary


def auto_rule_last_traffic_at(rule):
    """这条规则最近一次确认有流量的时间（秒时间戳）。"""
    latest = 0.0
    for key in ("last_traffic_at", "last_success_at"):
        try:
            value = float((rule or {}).get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > latest:
            latest = value
    return latest


def auto_rule_has_recent_traffic(rule, now=None):
    """只把最近 3 天内有流量的自动学习规则纳入 24 小时巡检。"""
    now = time.time() if now is None else now
    latest = auto_rule_last_traffic_at(rule)
    return latest > 0 and now - latest <= AUTO_RULE_PERIODIC_TRAFFIC_WINDOW


async def auto_rule_periodic_self_check(probe=True, notify=True,
                                        timeout=AUTO_RULE_PERIODIC_TIMEOUT,
                                        now=None):
    """每 24 小时运行的自动规则巡检。

    只检查「自动学习、当前是代理、已启用、未被手动修正、最近 3 天有流量」
    的域名类规则。直连复测通过后改为直连并开启 50 次消费者调用试用；任意
    一次复测确认后回滚，回滚和切换都会写入通知。
    """
    global AUTO_RULE_PERIODIC_SUMMARY
    started_at = time.time()
    now_ts = started_at if now is None else now
    summary = {
        "total": 0, "candidates": 0, "checked": 0,
        "switched": 0, "switched_rules": [], "kept_proxy": 0,
        "invalid": 0, "invalid_rules": [], "skipped": 0,
        "skipped_reasons": {}, "metadata_fixed": 0,
        "offline": False, "duration": 0.0, "at": now_ts,
        "next_in": AUTO_RULE_PERIODIC_INTERVAL,
    }
    async with LEARN_LOCK:
        summary["metadata_fixed"] = normalize_auto_rule_metadata(C)
        if summary["metadata_fixed"]:
            bump_config_rev()
            try:
                save_config(C)
            except Exception as e:
                print(f"[selfcheck] 巡检元数据写入配置失败: {e}", flush=True)
        auto_rules = [r for r in C.get("rules", [])
                      if isinstance(r, dict) and r.get("auto")]
    summary["total"] = len(auto_rules)

    reasons = {key: 0 for key in (
        "direct", "disabled", "manual", "unsupported", "bypass",
        "no_recent_traffic", "scheduled", "recently_checked")}
    candidates = []
    for rule in auto_rules:
        if (rule.get("kind") or "proxy") != "proxy":
            reasons["direct"] += 1
            continue
        if not rule.get("enabled", True):
            reasons["disabled"] += 1
            continue
        if _auto_rule_manual_locked(rule):
            reasons["manual"] += 1
            continue
        host = _auto_rule_detect_host(rule)
        if not host:
            reasons["unsupported"] += 1
            continue
        if match_bypass(host):
            reasons["bypass"] += 1
            continue
        if _manual_route_for(host):
            reasons["manual"] += 1
            continue
        if rule.get("next_probe_at"):
            reasons["scheduled"] += 1
            continue
        if not auto_rule_has_recent_traffic(rule, now=now_ts):
            reasons["no_recent_traffic"] += 1
            continue
        # 重启不重置周期。按最早到期时间唤醒，避免刚重启又多等一整天。
        last = rule.get("last_periodic_check_at")
        if isinstance(last, (int, float)) and 0 < last <= now_ts:
            wait = AUTO_RULE_PERIODIC_INTERVAL - (now_ts - last)
            if wait > 0:
                reasons["recently_checked"] += 1
                summary["next_in"] = min(summary["next_in"], max(60, wait))
                continue
        candidates.append((rule, host))

    summary["skipped_reasons"] = reasons
    summary["candidates"] = len(candidates)
    summary["skipped"] = sum(reasons.values())
    if not probe or not candidates:
        summary["duration"] = round(time.time() - started_at, 2)
        AUTO_RULE_PERIODIC_SUMMARY = summary
        print(f"[selfcheck] 24小时巡检：共 {summary['total']} 条自动规则，"
              f"候选 {summary['candidates']} 条，未发现需要复测的规则", flush=True)
        return summary

    if not await direct_internet_ok(force=True):
        summary["offline"] = True
        summary["duration"] = round(time.time() - started_at, 2)
        AUTO_RULE_PERIODIC_SUMMARY = summary
        if notify:
            add_notification(
                "warning", "auto_self_check",
                "自动规则巡检已跳过：直连探测不可用",
                f"本机直连网络不可用，已跳过本次每 24 小时自动巡检；"
                f"{len(candidates)} 条候选规则保持原代理出口，等待下个周期重试。",
            )
        print("[selfcheck] 本机直连网络不可用，跳过 24 小时自动规则巡检",
              flush=True)
        return summary

    stamps = {id(r): r.get("last_check_at") for r, _ in candidates}
    results = await _classify_batch(candidates, timeout, AUTO_RULE_PERIODIC_CONCURRENCY)

    switched_rules, invalid_rules = [], []
    kept_proxy = 0
    async with LEARN_LOCK:
        for (rule, host), result in zip(candidates, results):
            if isinstance(result, BaseException):
                print(f"[selfcheck] {host} 巡检异常: "
                      f"{type(result).__name__}: {result}", flush=True)
                result = "invalid"
            current = _find_rule(rule)
            if (current is not rule or current.get("next_probe_at")
                    or current.get("last_check_at") != stamps[id(rule)]
                    or match_bypass(host)):
                summary["skipped"] += 1
                continue
            if not current.get("auto") \
                    or not current.get("enabled", True) \
                    or _auto_rule_manual_locked(current) \
                    or _auto_rule_detect_host(current) != host \
                    or (current.get("kind") or "proxy") != "proxy" \
                    or not auto_rule_has_recent_traffic(current, now=now_ts):
                summary["skipped"] += 1
                continue
            current["last_periodic_check_at"] = now_ts
            SUCCESS_DIRTY.add(_auto_direct_key(current))
            current["last_periodic_check_result"] = (
                "proxy_to_direct" if result == "direct"
                else ("ok" if result == "proxy" else result))
            if result == "direct":
                _start_auto_direct_trial(
                    current, "periodic", AUTO_RULE_PERIODIC_REMARK_DIRECT, now_ts)
                switched_rules.append(current)
            elif result == "invalid":
                invalid_rules.append({
                    "id": current.get("id") or "",
                    "type": current.get("type") or "",
                    "value": current.get("value") or host,
                })
                kept_proxy += 1
            else:
                kept_proxy += 1
        if switched_rules:
            bump_config_rev()
            try:
                save_config(C)
            except Exception as e:
                print(f"[selfcheck] 巡检结果写入配置失败: {e}", flush=True)

    summary.update({
        "checked": len(candidates),
        "switched": len(switched_rules),
        "switched_rules": [{
            "id": r.get("id") or "",
            "type": r.get("type") or "",
            "value": r.get("value") or "",
        } for r in switched_rules],
        "kept_proxy": kept_proxy,
        "invalid": len(invalid_rules),
        "invalid_rules": invalid_rules,
        "duration": round(time.time() - started_at, 2),
    })
    if notify and switched_rules:
        _notify_direct_trial_started(switched_rules, source="periodic")
    AUTO_RULE_PERIODIC_SUMMARY = summary
    print(f"[selfcheck] 24小时巡检：共 {summary['total']} 条自动规则，"
          f"检查 {summary['checked']} 条近 3 天有流量的代理规则："
          f"改为直连试用 {summary['switched']} 条，保持代理 {summary['kept_proxy']} 条，"
          f"无效 {summary['invalid']} 条，跳过 {summary['skipped']} 条", flush=True)
    return summary


async def _run_auto_rule_detection(recent_only):
    global AUTO_DETECT_RUNNING, AUTO_DETECT_SUMMARY, AUTO_DETECT_TASK
    try:
        AUTO_DETECT_SUMMARY = await detect_auto_rules(
            recent_only=recent_only, progress=AUTO_DETECT_PROGRESS)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[detect] 自动规则检测失败: {type(e).__name__}: {e}", flush=True)
        AUTO_DETECT_SUMMARY = {"error": f"{type(e).__name__}: {e}"}
        add_notification("warning", "auto_detect", "自动规则检测失败",
                         f"检测过程中出现错误：{type(e).__name__}: {e}")
    finally:
        AUTO_DETECT_RUNNING = False
        AUTO_DETECT_TASK = None


def start_auto_rule_detection(recent_only=False):
    """启动后台检测任务；已在检测中时返回 False。"""
    global AUTO_DETECT_RUNNING, AUTO_DETECT_TASK
    if AUTO_DETECT_RUNNING:
        return False
    AUTO_DETECT_RUNNING = True
    AUTO_DETECT_PROGRESS.update(done=0, total=0, recent_only=recent_only)
    try:
        AUTO_DETECT_TASK = asyncio.create_task(_run_auto_rule_detection(recent_only))
    except Exception:
        AUTO_DETECT_RUNNING = False
        raise
    return True


SUCCESS_DIRTY = set()
SUCCESS_FLUSH_SECONDS = 20


def _find_rule(rule):
    rid = (rule or {}).get("id")
    if isinstance(rid, str) and rid:
        index = _current_route_index()
        if index is not None:
            pos = index.by_id.get(rid)
            if pos is not None and index.rules[pos].get("id") == rid:
                return index.rules[pos]
    for r in C.get("rules", []):
        if isinstance(r, dict) and ((rid and r.get("id") == rid) or r is rule):
            return r
    return None


def record_rule_traffic(rule, at=None):
    """记录联动规则和自动学习规则最近一次建立消费者连接的时间。

    联动规则也在发起请求时计时。自动规则的巡检时间戳按 30 秒节流，
    由 success_counter_flusher 合并落盘，避免每条连接都写一次配置。
    """
    target = _find_rule(rule)
    if not isinstance(target, dict):
        return False
    now = time.time() if at is None else at
    if not target.get("auto"):
        if target.get("action_group"):
            target["last_traffic_at"] = now
            RULE_TRAFFIC_DIRTY.add(target["id"])
            return True
        return False
    try:
        previous = float(target.get("last_traffic_at") or 0)
    except (TypeError, ValueError):
        previous = 0.0
    if previous and 0 <= now - previous < AUTO_RULE_TRAFFIC_MARK_INTERVAL:
        return False
    target["last_traffic_at"] = now
    RULE_TRAFFIC_DIRTY.add(target.get("id") or f"obj-{id(target)}")
    return True


def record_direct_rule_success(rule):
    """命中自动直连规则且连接成功时累加成功次数。

    成功次数不做逐请求落盘，只标记 dirty，由 success_counter_flusher 定时合并写入，
    避免每条连接都写一次配置文件。
    """
    target = _find_rule(rule)
    if not target or not is_auto_direct_rule(target) or _auto_rule_manual_locked(target):
        return
    now = time.time()
    target["success_count"] = int(target.get("success_count") or 0) + 1
    target["last_success_at"] = now
    target["recent_results"] = (target.get("recent_results", "") + "1")[-100:]
    _reset_streak(target)
    if target.get("confirm_at"):
        target.update(confirm_at=0, next_probe_at=0, probe_state="")
    SUCCESS_DIRTY.add(target.get("id") or f"obj-{id(target)}")
    trial = _active_direct_trial(target)
    if trial is not None:
        _trial_sample(target, trial, True)


async def success_counter_flusher():
    while True:
        await asyncio.sleep(SUCCESS_FLUSH_SECONDS)
        if not SUCCESS_DIRTY and not RULE_TRAFFIC_DIRTY:
            continue
        try:
            save_counters(DATA_DIR, C["rules"])
            SUCCESS_DIRTY.clear()
            RULE_TRAFFIC_DIRTY.clear()
        except Exception as e:
            print(f"[learn] 成功次数/规则流量时间写入配置失败: {e}", flush=True)


def _reset_streak(rule):
    rule.update(consecutive_failures=0, client_streak=0, tls_streak=0,
                last_event_at=0, burst=0, fault_level=-1)


def _switch_state(rule, now):
    _reset_streak(rule)
    history = [t for t in rule.get("switch_history", []) if t > now - 86400]
    rule.update(switch_history=history + [now], confirm_at=0, recovery_step=0,
                next_probe_at=0, probe_state="", cooldown_until=0)
    if rule["kind"] == "proxy":
        delay = 21600 if len(history) >= 2 else RECOVERY_DELAYS[0]
        rule.update(next_probe_at=now + delay, cooldown_until=now + delay,
                    demote_reason="直连复测失败，代理两次验证通过")


def _schedule_probe(rule, now):
    if not rule.get("next_probe_at") or rule.get("probe_state") == "unstable":
        rule.update(next_probe_at=now, probe_state="pending", review_retries=0)


def _trial_sample(rule, trial, success):
    trial["attempts"] += 1
    trial["successes"] += int(success)
    failures = trial["attempts"] - trial["successes"]
    if failures >= 5 or rule["consecutive_failures"] >= 3:
        _schedule_probe(rule, time.time())
    elif trial["attempts"] >= trial["limit"]:
        if failures <= 2 or trial["limit"] >= 100:
            _complete_auto_direct_trial(rule, trial)
        else:
            trial["limit"] = 100


def record_direct_rule_failure(rule, reason="connect", detail=""):
    r = _find_rule(rule)
    if (not r or not r.get("enabled", True) or not is_auto_direct_rule(r)
            or _auto_rule_manual_locked(r)):
        return False
    now = time.time()
    if r.get("fault_level", -1) < 0:
        r["fault_level"] = trust_level(r)
    r.update(last_fail_at=now, last_fail_kind=reason)
    SUCCESS_DIRTY.add(r.get("id") or f"obj-{id(r)}")
    if reason == "client":
        r["client_fail_count"] = r.get("client_fail_count", 0) + 1
        r["client_streak"] = r.get("client_streak", 0) + 1
        if r["client_streak"] >= 3:
            _schedule_probe(r, now)
        return False
    r["fail_count"] = r.get("fail_count", 0) + 1
    if r.get("event_kind") == reason and 0 <= now - r.get("last_event_at", 0) < 5:
        r["burst"] = r.get("burst", 1) + 1
        if r["burst"] >= 5:
            _schedule_probe(r, now)
        return False
    recent = (r.get("recent_results", "") + "0")[-100:]
    r.update(recent_results=recent, last_event_at=now, event_kind=reason, burst=1,
             consecutive_failures=r.get("consecutive_failures", 0) + 1,
             tls_streak=r.get("tls_streak", 0) + 1 if reason == "tls" else 0)
    trial = _active_direct_trial(r)
    if trial:
        _trial_sample(r, trial, False)
    if ((not trial and r["consecutive_failures"] >= TRUST_TIERS[r["fault_level"]][2])
            or (len(recent) >= 20 and recent[-20:].count("0") >= 5)
            or r["tls_streak"] >= 2):
        _schedule_probe(r, now)
    return False


def _review_result(r, result, now):
    """记录对照结果，返回可执行的方向或 wait。"""
    direct = is_auto_direct_rule(r)
    r.update(last_check_at=now, last_check_result=result, probe_state=result,
             next_probe_at=0)
    if result == "direct":
        r.update(confirm_at=0, probe_state="direct", review_retries=0)
        _reset_streak(r)
        if direct:
            mark_auto_direct_verified(r)
            trial = _active_direct_trial(r)
            if trial and trial["attempts"] - trial["successes"] >= 5:
                trial.update(attempts=0, successes=0, limit=50)
        return result
    if not direct:
        step = r.get("recovery_step", 0) + 1
        if r.get("demoted_at") and step < len(RECOVERY_DELAYS):
            r.update(recovery_step=step, next_probe_at=max(r.get("cooldown_until", 0),
                                                          now + RECOVERY_DELAYS[step]))
        return "wait"
    if result != "proxy":
        retries = r.get("review_retries", 0) + 1
        delay = 60 if result == "unstable" else 600
        r.update(confirm_at=0, review_retries=retries,
                 next_probe_at=now + delay if retries <= 2 else 0)
        return "wait"
    level = r.get("fault_level", -1)
    if level < 0:
        level = trust_level(r)
    if level >= 3:
        due = r.get("confirm_at") or now + 30
        if now < due:
            r.update(fault_level=level, confirm_at=due, next_probe_at=due, probe_state="confirm")
            return "wait"
    return "proxy"


async def _review_due_rule(r, host):
    stamp = (r.get("kind"), r.get("next_probe_at"), r.get("last_success_at"))
    details = {}
    result = await classify_auto_rule_host(host, details=details)
    async with LEARN_LOCK:
        if (_find_rule(r) is not r or _auto_rule_manual_locked(r)
                or not r.get("enabled", True) or _auto_rule_detect_host(r) != host
                or stamp[:2] != (r.get("kind"), r.get("next_probe_at"))):
            return
        if stamp[2] != r.get("last_success_at") and result != "direct":
            r.update(next_probe_at=0, probe_state="", confirm_at=0)
            return
        now = time.time()
        action = _review_result(r, result, now)
        if action == "proxy":
            if _active_direct_trial(r):
                _rollback_auto_direct_trial(r, r.get("last_fail_kind", "connect"))
                return
            _demote_auto_direct_rule(r, "自动降级：直连复测失败，代理两次验证通过")
            add_notification("warning", "auto_self_check", f"{host} 已转为代理",
                             details.get(host) or r["remark"])
            bump_config_rev()
        elif action == "direct" and r["kind"] == "proxy":
            _start_auto_direct_trial(r, "periodic", AUTO_RULE_PERIODIC_REMARK_DIRECT, now)
            _notify_direct_trial_started([r])
            bump_config_rev()
        save_config(C)


async def review_worker():
    delay = 1
    while True:
        await asyncio.sleep(delay)
        try:
            now = time.time()
            due = [(r, _auto_rule_detect_host(r)) for r in C.get("rules", [])
                   if r.get("auto") and r.get("enabled", True)
                   and 0 < r.get("next_probe_at", 0) <= now
                   and not _auto_rule_manual_locked(r)
                   and (is_auto_direct_rule(r) or auto_rule_has_recent_traffic(r))]
            due = [(r, h) for r, h in due if h and not match_bypass(h) and not _manual_route_for(h)]
            due.sort(key=lambda pair: pair[0]["next_probe_at"])
            if due and not await direct_internet_ok():
                # 断网时只降低后台复测频率，消费者请求仍使用原有恢复检查。
                delay = min(delay * 2, 60)
                continue
            delay = 1
            if due:
                await asyncio.gather(*(_review_due_rule(r, h) for r, h in due[:8]))
        except Exception as exc:
            print(f"[review] 复测异常: {exc}", flush=True)
            await asyncio.sleep(10)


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

    if t in ("hysteria","singbox"):
        target={"host":host,"port":port}
        session=_test_session(ob)
        if session is not None:
            return await session.connect(target)
        return await _managed_pool(ob).connect(ob,target)

    r, w = await asyncio.open_connection(resolve_host(ob["server"]), int(ob["port"]))
    try:
        if t == "socks5":
            await socks5_handshake(r, w, host, port, ob.get("username", ""), ob.get("password", ""))
        else:
            await http_connect_handshake(r, w, host, port, ob.get("username", ""), ob.get("password", ""))
    except BaseException:
        w.close()
        raise
    return r, w


# Latest actual failover observations (never publish connection parameters).
_FAILED_OUTBOUNDS = {}
_HEALTH = None
_HEALTH_TASK = None
_HEALTH_SUCCEEDED = set()
_HEALTH_ID_CACHE = {}
_HEALTH_PROGRESS = dict(running=False,total=0,done=0,results=[],cancelled=False)
def _health_id(ob):
    return hashlib.sha256((str(ob.get("name"))+"|"+node_content_fingerprint(ob)).encode()).hexdigest()
def _health_store():
    global _HEALTH
    if _HEALTH is None:
        try:
            with open(os.path.join(DATA_DIR,"node_health.json"),encoding="utf8") as f:
                _HEALTH = json.load(f)
            if not isinstance(_HEALTH,dict):
                _HEALTH = {}
        except (OSError,ValueError):
            _HEALTH = {}
    return _HEALTH
def _health_save():
    path = os.path.join(DATA_DIR,"node_health.json")
    os.makedirs(DATA_DIR,exist_ok=True)
    with open(path+".tmp","w",encoding="utf8") as f:
        json.dump(_health_store(),f)
    os.replace(path+".tmp",path)
def _legacy_health_candidates(events, stats, outbounds, now, snapshots=()):
    """Conservative migration: only explicit route/failover events, not speed failures.

    Historical logs identify nodes by name, not by connection fingerprint.
    A unique current name is a candidate for *verification*, not proof of
    current unavailability. Later explicit success supersedes the failure.
    """
    by_name = {}
    duplicate = set()
    for ob in outbounds:
        if is_direct_node(ob) or not ob.get("name"):
            continue
        name = ob["name"]
        if name in by_name:
            duplicate.add(name)
        by_name[name] = ob
    for name in duplicate:
        by_name.pop(name, None)
    failure, success = {}, {}
    def stamp(table, name, at):
        if name in by_name:
            table[name] = max(table.get(name, 0.), at)
    for e in events:
        if not isinstance(e,dict):
            continue
        try:
            at = float(e.get("at") or 0)
        except (TypeError,ValueError):
            continue
        if not now-7*86400 <= at <= now+60:
            continue
        cat, name = e.get("category"), e.get("node")
        title, msg = str(e.get("title") or ""), str(e.get("message") or "")
        # Quota events do not mean connection failure.
        reason = msg.split("；",1)[0]
        quota = "流量已达上限" in reason or "quota" in reason.lower()
        if cat in ("custom_switch","default_switch"):
            stamp(success,name,at)
            old = None
            if cat == "default_switch":
                undo = e.get("undo") or {}
                if isinstance(undo,dict) and undo.get("after") == name:
                    old = undo.get("before")
            prefix = ("默认代理已自动切换：" if cat=="default_switch" else "自定义节点已自动切换：")
            suffix = " → " + str(name)
            if old is None and title.startswith(prefix) and title.endswith(suffix):
                old = title[len(prefix):-len(suffix)]
            if not quota:
                stamp(failure,old,at)
        elif cat in ("custom_unavailable","default_unavailable","default_switch_failed") and not quota:
            stamp(failure,name,at)
        elif cat=="custom_drop" and title.startswith("自定义节点不可用且"):
            if not quota:
                stamp(failure,name,at)
            # Older custom drop messages explicitly list failed candidate names.
            # The default-switch failure summary records only a count, not names.
            marker = "备用节点尝试失败："
            if marker in msg:
                detail = msg.split(marker,1)[1].split("；规则",1)[0]
                for candidate in by_name:
                    if detail.startswith(candidate+"（") or ("、"+candidate+"（") in detail:
                        stamp(failure,candidate,at)
    # Success in old positive-speed measurements is an explicit connectivity
    # observation. Negative speed measurements are not proxy-failover events.
    for name, item in stats.items():
        if isinstance(item, dict):
            try:
                stamp(success,name,float(item.get("last_ok_at") or 0))
            except (TypeError,ValueError):
                pass
    result={}
    for name, at in failure.items():
        if success.get(name,0)>=at:
            continue
        ob = by_name[name]
        ident = _health_id(ob)
        # Last snapshot before or at the event can prove a same-name identity
        # conflict, but only when the current node was updated after the event.
        # A missing snapshot is not treated as evidence of a conflict.
        prior = [(t, identities[name]) for t, identities in snapshots if t<=at and name in identities]
        updated = ob.get("updated_at")
        if prior and _valid_node_timestamp(updated) and updated>at:
            if max(prior,key=lambda x:x[0])[1] != ident:
                continue
        result[ident] = {"failed_at":at,"source":"history"}
    return result


def _migrate_legacy_health():
    store = _health_store()
    if store.get("_legacy_v1"):
        return
    snapshots=[]
    for path in _backup_candidates():
        try:
            with open(path,encoding="utf8") as f:
                cfg=json.load(f)
            if not isinstance(cfg,dict):
                continue
            identities={}
            duplicates=set()
            for ob in cfg.get("outbounds",[]):
                if not isinstance(ob,dict) or is_direct_node(ob) or not ob.get("name"):
                    continue
                name=ob["name"]
                if name in identities:
                    duplicates.add(name)
                identities[name]=_health_id(ob)
            for name in duplicates:
                identities.pop(name,None)
            snapshots.append((os.path.getmtime(path),identities))
        except (OSError,ValueError,TypeError):
            continue
    imported=_legacy_health_candidates(NOTIFICATIONS,NODE_STATS,C.get("outbounds",[]),time.time(),snapshots)
    # Any existing record (including the empty tombstone from a live success)
    # takes precedence over name-only historical evidence.
    added=0
    for ident,row in imported.items():
        if ident not in store:
            store[ident]=row
            added+=1
    store["_legacy_v1"]={"at":time.time(),"imported":added}
    try:
        _health_save()
    except OSError as e:
        # Keep source files untouched and retry on next process startup.
        print(f"[health] legacy migration not persisted: {e}",flush=True)
    print(f"[health] historical candidates imported: {added}",flush=True)


def _health_live_id(ob):
    # Config PUT swaps objects; rev also guards in-place configuration updates.
    name=ob.get("name")
    cached=_HEALTH_ID_CACHE.get(name)
    if cached and cached[0] is ob and cached[1]==CONFIG_REV:
        return cached[2]
    ident=_health_id(ob)
    _HEALTH_ID_CACHE[name]=(ob,CONFIG_REV,ident)
    return ident
def node_invalid(ob):
    return bool(ob and not is_direct_node(ob) and _health_store().get(_health_live_id(ob),{}).get("disabled_at"))
def _health_observe(ob,ok):
    if not ob or is_direct_node(ob):
        return
    current = find_outbound(ob.get("name"))
    if current is None or (current is not ob and _health_id(current)!=_health_id(ob)):
        return
    ident = _health_live_id(ob)
    if ok and _HEALTH_PROGRESS["running"]:
        _HEALTH_SUCCEEDED.add(ident)
    rec = _health_store().get(ident)
    if ok and not (rec and rec.get("failed_at")):
        return
    rec = _health_store().setdefault(ident,{})
    if rec.get("disabled_at"):
        return
    if ok:
        rec.pop("failed_at",None)
    else:
        now=time.time()
        if now-float(rec.get("failed_at",0))<1:
            return
        rec["failed_at"]=now
        rec["source"]="live"
    try:
        _health_save()
    except OSError as e:
        print(f"[health] write failed: {e}",flush=True)
def _health_list(now=None, *, invalid_only=False):
    now=time.time() if now is None else now
    candidates,invalid,available=[],[],[]
    for ob in C.get("outbounds",[]):
        if is_direct_node(ob):
            continue
        ident=_health_live_id(ob) if invalid_only else _health_id(ob)
        rec=_health_store().get(ident,{})
        if invalid_only and not rec.get("disabled_at"):
            continue
        item=dict(name=ob["name"],id=ident,failed_at=rec.get("failed_at",0),
                  source=rec.get("source","live"))
        if rec.get("disabled_at"):
            invalid.append(dict(item, disabled_at=rec["disabled_at"],
                                reason=rec.get("disabled_reason", "health"),
                                failures=rec.get("failover_times", [])))
        elif item["failed_at"] and item["failed_at"]>=now-7*86400:
            candidates.append(item)
        elif not invalid_only:
            available.append(dict(name=ob["name"],id=ident,source="group"))
    return dict(candidates=sorted(candidates,key=lambda x:-x["failed_at"]),available=available,invalid=invalid,task=_HEALTH_PROGRESS)
def _health_error_results(lines, kind, message):
    return dict(error_kind=kind, error=message, results=[
        dict(target=line, ok=False, confirmed_failure=False, attempted=False) for line in lines])


def _private_health_config(ob, port, user, pw):
    if ob["type"] == "singbox":
        outbound = parse_node_config(ob.get("config"))
        # Only the selected outbound may serve CONNECT. Composite routes cannot
        # prove which candidate was tested. Never import a direct fallback.
        if (outbound.get("type") in ("direct","block","selector","urltest","dns","group")
                or outbound.get("detour") or not outbound.get("server")):
            raise ValueError("not a dedicated outbound")
        if HOST_ALIAS:
            outbound["server"] = resolve_host(outbound["server"])
        cfg = build_singbox_config(outbound, port)
        cfg["log"] = {"level":"info","timestamp":False}
        cfg["inbounds"][0].update(tag="health-in",users=[dict(username=user,password=pw)])
        cfg["outbounds"] = [outbound]
        return cfg
    cfg = json.loads(build_hysteria_config(ob, port))
    cfg["lazy_start"] = True
    cfg["socks5"].update(user=user, password=pw)
    return cfg


async def _health_target(ob, line, target, session):
    t0 = time.monotonic()
    row = dict(target=line, ok=False, attempted=False, confirmed_failure=False)
    async def run():
        w = None
        try:
            row["attempted"] = True
            if session:
                r, w = await session.connect(target)
            else:
                # Only validated native HTTP/SOCKS proxies reach this branch.
                r, w = await asyncio.open_connection(resolve_host(ob["server"]),int(ob["port"]))
                handshake = socks5_handshake if ob["type"] == "socks5" else http_connect_handshake
                await handshake(r,w,target["host"],target["port"],ob.get("username",""),ob.get("password",""))
            if target.get("scheme"):
                # GET, not HEAD (some working sites refuse HEAD). Only read the
                # status line; do not download the response body or follow redirects.
                code = await _http_status_probe(r, w, target, method="GET", verify=True)
                row["http_status"] = code
                if not 200 <= code < 400:
                    row.update(error=f"目标返回 HTTP {code}", confirmed_failure=True)
                    return
            row["ok"] = True
        finally:
            if w:
                w.close()
    try:
        await asyncio.wait_for(run(), 14)
    except ProbeSetupError as exc:
        row.update(attempted=False,error_kind=exc.kind,error=str(exc))
    except (asyncio.TimeoutError, TimeoutError):
        row.update(error="经该节点访问目标超时",confirmed_failure=True)
    except ssl.SSLError:
        row.update(error="目标 TLS 握手或证书验证失败",confirmed_failure=True)
    except Exception as exc:
        confirmed = confirmed_network_error(exc)
        if isinstance(exc, TargetRefused):
            msg = str(exc)
        elif isinstance(exc, asyncio.IncompleteReadError):
            msg = "代理或目标在响应前断开"
        elif isinstance(exc, ConnectionError):
            msg = "代理或目标连接被拒绝或断开"
        else:
            msg = "经该节点访问目标失败" if confirmed else "本地检测发生异常"
        row.update(error=msg,confirmed_failure=confirmed)
        if not confirmed:
            row["error_kind"] = "unknown"
    if session and not session.alive():
        row.update(ok=False, confirmed_failure=False, error_kind="tester_error", error="本地检测客户端提前退出")
    row["latency_ms"] = round((time.monotonic() - t0) * 1000)
    return row


_HEALTH_SITE_CONCURRENCY = 8


async def _health_probe(ob, lines):
    targets = [parse_target(line) for line in lines]
    if not lines or len(lines) > MAX_TEST_TARGETS or not all(targets):
        return _health_error_results(lines, "config_error", "检测目标格式或数量不合法")
    kind = ob.get("type")
    if kind not in ("singbox", "hysteria", "http", "socks5"):
        return _health_error_results(lines, "config_error", "该类型不能作为独立待检代理")
    if kind in ("http", "socks5"):
        try:
            if not ob.get("server") or not 1 <= int(ob["port"]) <= 65535:
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            return _health_error_results(lines,"config_error","节点地址或端口不合法")

    async def probe(session):
        sem = asyncio.Semaphore(_HEALTH_SITE_CONCURRENCY)
        async def one(line,target):
            async with sem:
                return await _health_target(ob,line,target,session)
        results = await asyncio.gather(*(one(line,t) for line,t in zip(lines,targets)))
        resp = dict(results=results)
        if session:
            resp["tester"] = dict(ready=True, start_attempts=session.attempt)
        problem = next((r for r in results if r.get("error_kind")),None)
        if problem:
            resp.update(error_kind=problem["error_kind"],error=problem["error"])
        return resp

    if kind in ("http","socks5"):
        return await probe(None)
    def config(port,user,pw):
        try:
            return _private_health_config(ob,port,user,pw)
        except Exception as exc:
            raise ProbeSetupError("config_error","节点配置无法生成独立检测客户端") from exc
    try:
        async with _managed_test_slot("manual"):
            async with private_client(kind,config,SB_BIN if kind=="singbox" else HY_BIN,popen_kwargs) as session:
                return await probe(session)
    except ProbeSetupError as exc:
        return _health_error_results(lines,exc.kind,str(exc))
    except OSError:
        return _health_error_results(lines,"tester_error","无法创建本次检测的本地客户端或临时文件")


async def _health_run(ids):
    try:
        for ident in ids:
            ob=next((o for o in C.get("outbounds",[]) if _health_id(o)==ident),None)
            name=ob.get("name") if ob else ""
            row=dict(name=name,id=ident,status="unknown",results=[],attempted_count=0)
            if ob and not node_invalid(ob):
                if name==C.get("final_outbound"):
                    row["status"]="protected"
                else:
                    try:
                        lines=test_target_lines(C.get("test_target") or os.environ.get("TEST_TARGET") or DEFAULT_TEST_TARGET) or [DEFAULT_TEST_TARGET]
                        response=await _health_probe(ob,lines)
                        row.update(response)
                        results=row["results"]
                        row["attempted_count"]=sum(r.get("attempted") is True for r in results)
                        if find_outbound(name) is not ob or _health_id(ob)!=ident:
                            row.update(error_kind="config_changed",error="检测期间节点配置已变化")
                        elif any(r.get("attempted") and r.get("ok") is True for r in results):
                            row["status"]="healthy"
                            _observe_failover(ob,True)
                        elif (not row.get("error_kind") and [r.get("target") for r in results]==lines and
                              all(r.get("attempted") is True and r.get("confirmed_failure") is True for r in results)):
                            if not await direct_internet_ok(max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
                                row.update(error_kind="local_network",error="本机联网对照也失败，未判定节点失效")
                            elif (name!=C.get("final_outbound") and find_outbound(name) is ob and
                                  _health_id(ob)==ident and ident not in _HEALTH_SUCCEEDED and not node_invalid(ob)):
                                old=_health_store().get(ident)
                                _health_store()[ident]=dict(old or {},disabled_at=time.time())
                                try:
                                    _health_save()
                                except OSError:
                                    if old is None:
                                        _health_store().pop(ident,None)
                                    else:
                                        _health_store()[ident]=old
                                    raise
                                row["status"]="invalid"
                                bump_config_rev()
                            else:
                                row.update(error_kind="state_changed",error="检测期间节点状态已变化")
                    except Exception:
                        row.update(error_kind="unknown",error="未完整取得或保存检测结果")
            _HEALTH_PROGRESS["results"].append(row)
            _HEALTH_PROGRESS["done"]+=1
    except asyncio.CancelledError:
        _HEALTH_PROGRESS["cancelled"]=True
    finally:
        _HEALTH_SUCCEEDED.clear()
        _HEALTH_PROGRESS["running"]=False

async def _health_request(req):
    global _HEALTH_TASK
    action,ids=req.get("action"),req.get("ids",[])
    if action=="cancel":
        if _HEALTH_TASK and not _HEALTH_TASK.done():
            _HEALTH_TASK.cancel()
            await asyncio.gather(_HEALTH_TASK,return_exceptions=True)
        _HEALTH_PROGRESS.update(running=False,cancelled=True)
        return _health_list(),200
    if _HEALTH_PROGRESS["running"]:
        return {"error":"health task running"},409
    if not isinstance(ids,list) or not all(isinstance(i,str) for i in ids):
        return {"error":"invalid ids"},400
    ids=list(dict.fromkeys(ids))
    if action=="restore":
        valid={x["id"] for x in _health_list()["invalid"]}
        previous={}
        for ident in set(ids)&valid:
            rec = _health_store()[ident]
            previous[ident] = rec.copy()
            for key in ("disabled_at", "disabled_reason", "failover_times", "failover_group", "cooldown_from"):
                rec.pop(key, None)
        try:
            _health_save()
        except OSError:
            for ident, record in previous.items():
                _health_store()[ident] = record
            raise
        _prune_failover_observations()
        bump_config_rev()
    elif action=="test":
        current=_health_list()
        candidates={x["id"] for x in current["candidates"]+current["available"]}
        if not ids or not set(ids)<=candidates:
            return {"error":"stale health selection"},409
        _HEALTH_PROGRESS.update(running=True,total=len(ids),done=0,results=[],cancelled=False)
        _HEALTH_TASK=asyncio.create_task(_health_run(ids))
    else:
        return {"error":"invalid action"},400
    return _health_list(),200


def _fail_identity(ob):
    return node_group(ob), node_content_fingerprint(ob)

def _failover_record(ob):
    rec = _health_store().get(_health_live_id(ob), {})
    return rec if rec.get("failover_group") == node_group(ob) else {}


def _failover_blocked(ob):
    if not ob or node_invalid(ob):
        return True
    stamp = _failover_record(ob).get("cooldown_from")
    return bool(stamp and time.time() - stamp < 60 * C.get("failover_cooldown_minutes", 10))


def _demote_if_due(ob, rec):
    if (rec.get("disabled_at") or ob["name"] == C.get("final_outbound")
            or len(rec.get("failover_times", ())) < C.get("failover_failure_limit", 3)):
        return False
    rec.update(disabled_at=time.time(), disabled_reason="failover")
    _FAILED_OUTBOUNDS.pop(ob["name"], None)
    return True


def _persist_observations():
    try:
        _health_save()
    except OSError as exc:
        print(f"[health] write failed: {exc}", flush=True)


def _observe_failover(ob, ok):
    name = ob.get("name")
    if not name or is_direct_node(ob) or node_invalid(ob):
        return
    current = find_outbound(name)
    if current is None or (current is not ob and _fail_identity(current) != _fail_identity(ob)):
        return
    if ok:
        if name in _FAILED_OUTBOUNDS:
            _FAILED_OUTBOUNDS.pop(name)
            _failover_record(ob).pop("failover_times", None)
        _health_observe(ob, True)
        return
    rec = _health_store().setdefault(_health_live_id(ob), {})
    now = time.time()
    times = _failover_record(ob).get("failover_times", [])
    times.append(now)
    rec.update(failed_at=now, source="live", failover_times=times,
               failover_group=node_group(ob), cooldown_from=now)
    _FAILED_OUTBOUNDS[name] = _fail_identity(ob)
    if _demote_if_due(ob, rec):
        bump_config_rev()
    _persist_observations()


def _prune_failover_observations():
    # Rebuild the live index on startup and configuration changes.
    _HEALTH_ID_CACHE.clear()
    _FAILED_OUTBOUNDS.clear()
    changed = False
    for ob in C.get("outbounds", ()):
        if is_direct_node(ob):
            continue
        rec = _health_store().get(_health_live_id(ob), {})
        if rec.get("disabled_at"):
            continue
        if "failover_group" in rec and rec["failover_group"] != node_group(ob):
            for key in ("failover_times", "failover_group", "cooldown_from"):
                rec.pop(key, None)
            changed = True
        if _demote_if_due(ob, rec):
            changed = True
        elif rec.get("failover_times"):
            _FAILED_OUTBOUNDS[ob["name"]] = _fail_identity(ob)
    if changed:
        _persist_observations()


async def _establish_with_timeout(ob,host,port,timeout):
    # A wait_for cancellation can race with the child returning a leased
    # StreamWriter. Explicit ownership and cleanup prevent orphan leases.
    task=asyncio.create_task(establish(ob,host,port))
    try:
        return await asyncio.wait_for(asyncio.shield(task),timeout)
    except BaseException:
        def discard(done):
            try:
                _,writer=done.result()
                writer.close()
            except BaseException:
                pass
        task.add_done_callback(discard)
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        raise


async def _connect_candidate(ob, host, port):
    if _failover_blocked(ob):
        raise ConnectionError("候选已失效或处于冷却期")
    try:
        streams = await _connect(ob, host, port)
    except Exception as exc:
        if not isinstance(exc, ProbeSetupError):
            _observe_failover(ob, False)
        raise
    if _failover_blocked(ob):
        streams[1].close()
        raise ConnectionError("候选连接期间进入冷却或失效")
    return streams

async def _connect(ob, host, port, timeout=15, *, defer_success=False):
    if node_invalid(ob):
        raise ConnectionError("disabled outbound")
    try:
        streams = await _establish_with_timeout(ob,host,port,timeout)
    except Exception as exc:
        if DIRECT_CONNECTIVITY.get("ok") and not isinstance(exc,ProbeSetupError):
            _health_observe(ob, False)
        raise
    guard=_TUNNEL_STREAM_GUARD.get()
    if guard is not None and guard[0] is asyncio.current_task():
        guard[1].append(streams[1])
    if not defer_success:
        _observe_failover(ob, True)
    return streams


async def _proxy_fallback(ob, target, port, err_msg, learn_proxy=False):
    """直连不可用时改走默认代理出口，返回 (reader, writer, outbound, error)。"""
    proxy = default_proxy_outbound() if C.get("auto_learn", True) else None
    if not proxy:
        return None, None, ob, f"{err_msg}；未配置默认代理出口"
    exceeded, quota = quota_exceeded_for(proxy)
    if exceeded:
        _notify_default_quota(proxy, quota, target, port, context="自动学习回退")
        if C.get("auto_failover", True):
            schedule_default_proxy_failover(proxy, target, port, RuntimeError("quota"))
        return None, None, ob, f"{err_msg}；默认代理出口 {proxy.get('name')} 已达流量上限"
    try:
        r, w = await _connect(proxy, target, port)
    except Exception as proxy_err:
        if not await direct_internet_ok(
                max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
            return None, None, ob, f"{err_msg}；代理连接也失败（{type(proxy_err).__name__}），直连探测不可用，暂不切换"
        schedule_default_proxy_failover(proxy, target, port, proxy_err)
        return None, None, ob, (f"{err_msg}；默认代理出口 {proxy.get('name')} 也失败"
                                f"（{type(proxy_err).__name__}: {proxy_err}）")
    if learn_proxy and await direct_internet_ok(
            max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
        learned = await learn_route(target, proxy["name"], "proxy")
        if not learned:
            # 同域名并发请求可能刚被另一消费者学成代理规则。
            _, current = select_outbound(target)
            candidate = current.get("rule")
            if candidate and candidate.get("auto") and not candidate.get("manual") and candidate.get("kind") == "proxy":
                learned = candidate
        if learned:
            # 本次连接实际使用的是刚学会的代理规则；open_tunnel 成功后要
            # 把这次流量记到它名下，供后续「最近 3 天有流量」巡检筛选。
            _CURRENT_TUNNEL_RULE.set(learned)
    return r, w, proxy, None


def _rule_label(rule):
    if not rule:
        return ""
    value = rule.get("value") or ""
    return f"{rule.get('type') or ''} {value}".strip()


def _fallback_proxy_candidates(exclude_name, limit=3):
    """自定义节点或默认节点不可用时的备用代理，跳过已超限节点。

    只会在故障节点所在分组内挑选备用节点，避免自动切换跨分组。
    """
    candidates = []
    seen = {exclude_name}
    exclude_ob = find_outbound(exclude_name)
    group = node_group(exclude_ob) if exclude_ob else None
    default = default_proxy_outbound()
    if (default and not _failover_blocked(default) and default.get("name") not in seen
            and (group is None or node_group(default) == group)):
        candidates.append(default)
        seen.add(default.get("name"))
    for ob in rank_failover_candidates(exclude=exclude_name, group=group):
        name = ob.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        candidates.append(ob)
        if len(candidates) >= limit + 4:
            break
    usable = []
    for ob in candidates:
        exceeded, _ = quota_exceeded_for(ob)
        if exceeded:
            continue
        usable.append(ob)
        if len(usable) >= limit:
            break
    return usable


def _notify_default_quota(ob, status, target, port, context):
    if not status:
        return
    name = ob.get("name") or "默认代理"
    period = status.get("period")
    used_mb = status.get("used", 0) / 1048576.0
    limit_mb = status.get("limit_mb", -1)
    add_notification(
        "warning", "quota",
        f"默认代理流量已达上限：{name}",
        f"周期 {period} 已用 {used_mb:.1f} MB / 上限 {limit_mb:.0f} MB；"
        f"{context} {target}:{port} 被拦截。",
        node=name,
        dedupe_key=f"default-quota:{name}:{period}:{int(status.get('period_start') or 0)}",
        cooldown=3600,
    )


def _notify_default_quota_drop(ob, target, port):
    name = (ob or {}).get("name") or "默认代理"
    add_notification(
        "warning", "quota_drop",
        f"默认代理已停止转发：{name}",
        f"节点流量已达上限，且未开启自动切换；{target}:{port} 的连接已丢弃。",
        node=name,
        dedupe_key=f"default-quota-drop:{name}",
        cooldown=600,
    )


def _save_manual_failover(rule, failed, candidate):
    """连接期间规则或节点可能已被替换，只提交仍有效的切换。"""
    name = failed["name"]
    if (not rule or rule.get("auto") or not rule.get("enabled", True)
            or rule.get("outbound") != name
            or not any(r is rule for r in C.get("rules", []))
            or find_outbound(name) is not failed
            or find_outbound(candidate["name"]) is not candidate
            or not failed.get("auto_switch", True)
            or node_group(failed) != node_group(candidate)):
        return False
    rule["outbound"] = candidate["name"]
    try:
        save_config(C)
    except Exception as exc:
        rule["outbound"] = name
        print(f"[custom] 保存规则出口失败: {exc}", flush=True)
        return False
    bump_config_rev()
    _retire_failed_managed(failed)
    return True


# 仅在内存保留最近一次匹配的目标，不把用户访问的子域名写入配置。
_ACTION_TARGETS = {}
_ACTION_BUSY = set()


def _action_members(group_id):
    return [r for r in C["rules"] if not r.get("auto") and r.get("enabled", True)
            and r.get("action_group") == group_id]


def _action_target(rule):
    target = _ACTION_TARGETS.get(rule.get("id"))
    if target and rule_match(rule, target[0]):
        return target
    if rule["type"] in ("domain", "domain-suffix"):
        return normalize_host(rule["value"].lstrip(".")), 443
    return None


async def _action_probe(node, target):
    try:
        _, writer = await _establish_with_timeout(node, *target, FAILOVER_PROBE_TIMEOUT)
        writer.close()
        return True
    except Exception:
        return False


async def _covers_targets(node, targets):
    for start in range(0, len(targets), 4):
        if not all(await asyncio.gather(*(
                _action_probe(node, t) for t in targets[start:start + 4]))):
            return False
    return True


def _action_idle(members):
    minutes = C.get("action_idle_minutes", 60)
    latest = max(auto_rule_last_traffic_at(r) for r in members)
    return time.time() - latest >= minutes * 60


def _commit_action(members, candidate):
    old = [r["outbound"] for r in members]
    for r in members:
        r["outbound"] = candidate["name"]
    try:
        save_config(C)
    except Exception:
        for r, name in zip(members, old):
            r["outbound"] = name
        raise
    bump_config_rev()


async def _run_action(members, failed=None, request=None):
    """同步模式复用本次请求的连接。空闲模式仅探测成员正在使用的出口。"""
    first = members[0]
    group_id, label = first["action_group"], first["action_name"]
    mode = "sync" if failed else "idle"
    names = {r["outbound"] for r in members}
    if not failed and (len(names) < 2 or not _action_idle(members)):
        return
    sources = [find_outbound(n) for n in names]
    if (any(r.get("action_mode") != mode for r in members)
            or any(not ob or is_direct_node(ob) for ob in sources)
            or len({node_group(ob) for ob in sources}) != 1):
        if failed:
            add_notification("error", "action_conflict", f"{label} 无法同步",
                             "成员出口不在同一代理分组，请重新批量选择出口。",
                             dedupe_key=f"action:{group_id}")
        return
    targets = list(dict.fromkeys(_action_target(r) for r in members))
    if request and request not in targets:
        targets.append(request)
    group = node_group(sources[0])
    candidates = rank_failover_candidates(group=group, exclude=failed and failed["name"])
    if not failed:
        # 优先保留使用人数最多的节点，减少需要更换出口的规则数。
        candidates = [ob for ob in candidates if ob["name"] in names]
        candidates.sort(key=lambda ob: -sum(r["outbound"] == ob["name"] for r in members))
    revision = CONFIG_REV
    fallback = None
    for ob in candidates:
        if revision != CONFIG_REV or (not failed and not _action_idle(members)):
            return fallback
        if _failover_blocked(ob):
            continue
        stream = None
        if request:
            try:
                stream = await _connect_candidate(ob, *request)
            except Exception:
                continue
            if not fallback:
                fallback = (*stream, ob, None)
        if None in targets:
            if fallback:
                break
            return
        if not await _covers_targets(ob, [t for t in targets if t != request]):
            if stream and stream[1] is not fallback[1]:
                # 首个可用连接留作临时回退，其他失败候选及时释放。
                stream[1].close()
            continue
        if (revision != CONFIG_REV or find_outbound(ob["name"]) is not ob
                or (not failed and not _action_idle(members))):
            return fallback
        if _failover_blocked(ob) or quota_exceeded_for(ob)[0]:
            continue
        try:
            _commit_action(members, ob)
        except Exception as exc:
            add_notification("error", "action_conflict", f"{label} 出口保存失败",
                             f"已保留原配置，请检查配置文件。{type(exc).__name__}",
                             dedupe_key=f"action-save:{group_id}")
            return fallback
        if failed:
            _retire_failed_managed(failed)
        reason = "原出口不可用" if failed else "全组已空闲"
        add_notification("info", "action_switch", f"{label} 已统一到 {ob['name']}",
                         f"{reason}，{len(members)} 条规则均已验证连通。")
        return (*stream, ob, None) if stream else None
    if failed and revision == CONFIG_REV:
        cause = ("部分规则还没有可探测的目标，请先访问对应网站。" if None in targets else
                 f"{group_caption(group)}没有能连通全部 {len(members)} 条规则的节点，请拆组或补充节点。")
        result = "本次临时走 " + fallback[2]["name"] if fallback else "本次连接失败"
        add_notification("error", "action_conflict", f"{label} 无法同步",
                         f"{cause}出口未改，{result}。", dedupe_key=f"action:{group_id}")
    return fallback


async def check_idle_actions():
    groups = {}
    config = C
    for r in config["rules"]:
        if (r.get("action_mode") == "idle" and r.get("action_group")
                and not r.get("auto") and r.get("enabled", True)):
            groups.setdefault(r["action_group"], []).append(r)
    for group_id, members in groups.items():
        if C is not config:
            break
        if group_id not in _ACTION_BUSY and len(members) > 1:
            _ACTION_BUSY.add(group_id)
            try:
                await _run_action(members)
            finally:
                _ACTION_BUSY.discard(group_id)


async def idle_action_task():
    deadline = time.monotonic() + 60
    while True:
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        deadline = time.monotonic() + 60
        try:
            await check_idle_actions()
        except Exception as exc:
            print(f"[action] 空闲检查失败: {exc}", flush=True)


async def _connect_custom_rule(ob, rule, target, port, watch=None):
    """自定义分流节点的连接：按节点自己的 auto_switch 和流量上限处理。"""
    action = (rule or {}).get("action_mode")
    if action and not rule.get("auto"):
        _ACTION_TARGETS[rule["id"]] = (target, port)
        record_rule_traffic(rule)
    rule_text = _rule_label(rule)
    name = (ob or {}).get("name") or str((rule or {}).get("outbound") or "")
    if ob is None:
        add_notification(
            "warning", "custom_missing",
            f"自定义节点不存在：{name}",
            f"规则 {rule_text or '—'} 指向的节点已不存在，连接已丢弃。",
            node=name, rule=rule_text,
            dedupe_key=f"custom-missing:{name}",
            cooldown=300,
        )
        return None, None, None, "自定义节点不存在，连接已丢弃"

    auto_switch = bool(ob.get("auto_switch", True))
    if (watch is not None and auto_switch and rule and not rule.get("auto")
            and action != "sync" and port == 443 and not _is_ip(target)
            and re.fullmatch(r"[a-zA-Z0-9._-]+", target)):
        watch.extend((ob, rule, target))
    exceeded, status = quota_exceeded_for(ob)
    fail_reason = ""
    summary = "流量已达上限"
    if exceeded:
        used_mb = status.get("used", 0) / 1048576.0
        limit_mb = status.get("limit_mb", -1)
        period = status.get("period")
        if not auto_switch:
            add_notification(
                "warning", "quota_drop",
                f"自定义节点已停止代理：{name}",
                f"周期 {period} 已用 {used_mb:.1f} MB / 上限 {limit_mb:.0f} MB；"
                f"规则 {rule_text or '—'} 的连接已丢弃。",
                node=name, rule=rule_text,
                dedupe_key=f"custom-quota-drop:{name}:{period}:{int(status.get('period_start') or 0)}",
                cooldown=600,
            )
            return None, None, ob, "节点流量已达上限，连接已丢弃"
        fail_reason = "流量已达上限"
    else:
        try:
            if watch:
                r, w = await _connect(ob, target, port, defer_success=True)
            else:
                r, w = await _connect(ob, target, port)
            return r, w, ob, None
        except Exception as e:
            if not await direct_internet_ok(
                    max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
                return None, None, ob, f"自定义代理连接失败（{type(e).__name__}），直连探测不可用，暂不切换"
            if auto_switch and not isinstance(e, ProbeSetupError):
                _observe_failover(ob, False)
            summary = _sample_error_name(e)
            fail_reason = f"{type(e).__name__}: {e}"
            if not auto_switch:
                add_notification(
                    "warning", "custom_drop",
                    f"{name} 不可用，连接已丢弃",
                    f"未开启自动切换；规则 {rule_text or '—'} 的该连接已丢弃（{fail_reason}）。",
                    node=name, rule=rule_text,
                    dedupe_key=f"custom-drop:{name}",
                    cooldown=600,
                )
                return None, None, ob, fail_reason

    if action == "sync":
        group_id = rule["action_group"]
        members = _action_members(group_id)
        if (group_id not in _ACTION_BUSY and any(r is rule for r in members)
                and rule["outbound"] == name and find_outbound(name) is ob):
            _ACTION_BUSY.add(group_id)
            try:
                result = await _run_action(members, ob, (target, port))
                return result or (None, None, ob, "联动组没有可用出口")
            finally:
                _ACTION_BUSY.discard(group_id)
        # 其他并发请求仅临时借用备用连接，不能单独写回。
    if rule and not rule.get("auto"):
        candidates = rank_failover_candidates(exclude=name, group=node_group(ob))
    else:
        candidates = _fallback_proxy_candidates(name)
    attempt_errors = []
    if watch:
        # Ordinary connection failures also need proof before persisting a fallback.
        candidates = candidates[:FAILOVER_MAX_CANDIDATES]
    for cand in candidates:
        cand_name = cand.get("name")
        try:
            if watch:
                if _failover_blocked(cand) or quota_exceeded_for(cand)[0]:
                    continue
                ok, result = await _quick_probe_outbound(cand, _failover_probe_target(target, port))
                if not ok:
                    if result.get("confirmed_failure") and not _failover_blocked(cand):
                        _observe_failover(cand, False)
                    raise ConnectionError(result.get("error", "HTTPS 复测失败"))
            r, w = await _connect_candidate(cand, target, port)
            if watch:
                watch[0] = cand
            if action == "sync":
                return r, w, cand, None
            saved = _save_manual_failover(rule, ob, cand)
            outcome = "已保存新出口" if saved else "仅本次借用"
            prefix = f"{rule['action_name']} · " if action == "idle" else ""
            event = "流量达上限，自动切换" if exceeded else "自动切换"
            add_notification(
                "info", "custom_switch",
                f"{prefix}{event} · {name} → {cand_name}",
                outcome if exceeded else f"{summary}，{outcome}。",
                node=cand_name, rule=rule_text,
                dedupe_key=f"custom-switch:{name}:{cand_name}:{rule_text}",
                cooldown=120,
            )
            return r, w, cand, None
        except Exception as e:
            attempt_errors.append(f"{cand_name}（{type(e).__name__}: {e}）")
            print(f"[custom] 备用节点 {cand_name} 连接失败: {e}", flush=True)

    group_no = node_group(ob)
    destination = f"[{target}]:{port}" if ":" in target and not target.startswith("[") else f"{target}:{port}"
    if candidates:
        title = f"自定义节点不可用且同分组备用节点均失败：{name}"
        detail = (f"同分组（{group_caption(group_no)}）备用节点尝试失败："
                  f"{'、'.join(attempt_errors)}")
    else:
        title = f"自定义节点不可用且同分组没有其他可用代理：{name}"
        detail = f"同分组（{group_caption(group_no)}）内没有其他可用代理节点可切换"
    add_notification(
        "warning", "custom_drop",
        title,
        f"访问目标：{destination}\n原因：{fail_reason}\n{detail}；规则 {rule_text or '—'} 的连接已丢弃。",
        node=name, rule=rule_text,
        dedupe_key=f"custom-drop:{name}",
        cooldown=300,
    )
    return None, None, ob, (f"自定义节点不可用，连接已丢弃（{fail_reason}；"
                            f"同分组（{group_caption(group_no)}）没有可用备用节点）")


async def _connect_default_quota(ob, target, port, context="默认代理"):
    """默认代理流量达到上限：按全局 auto_failover 决定是否换节点。"""
    name = ob.get("name") or "默认代理"
    exceeded, status = quota_exceeded_for(ob)
    if not exceeded:
        return None
    if not C.get("auto_failover", True):
        _notify_default_quota_drop(ob, target, port)
        return None, None, ob, "默认代理流量已达上限，连接已丢弃"
    for cand in _fallback_proxy_candidates(name):
        cand_name = cand.get("name")
        try:
            r, w = await _connect_candidate(cand, target, port)
            if _switch_default_proxy(name, cand_name, {"host": target, "port": port}):
                add_notification(
                    "info", "default_switch",
                    f"默认代理已自动切换：{name} → {cand_name}",
                    f"原因：{name} 流量已达上限；{target}:{port} 的连接已改走 {cand_name}。",
                    node=cand_name,
                    dedupe_key=f"default-switch:{name}:{cand_name}",
                    cooldown=120,
                    undo={"type": "default_switch",
                          "before": name, "after": cand_name},
                )
            return r, w, cand, None
        except Exception as e:
            print(f"[quota] 默认代理备用节点 {cand_name} 连接失败: {e}", flush=True)
    _notify_default_quota(ob, status, target, port, context)
    schedule_default_proxy_failover(ob, target, port, RuntimeError("quota"))
    return None, None, ob, "默认代理流量已达上限，等待自动切换"


async def _open_tunnel_impl(host, port, response_watch=None):
    """按分流规则建立隧道，返回 (reader, writer, outbound, error)。

    - 未命中规则时一律先直连；443 端口必须再通过一次真实 TLS 握手才算
      「直连成功」，否则改走默认代理出口并学习一条代理规则；
    - 直连失败且开启自动学习时改走默认代理出口，成功后学习一条代理规则；
    - 命中自动直连规则时同样复核 TLS：旧版本只按 TCP 学到的坏规则会在这里
      本次请求临时改走代理。
    """
    target = normalize_host(host) or host
    ob, meta = select_outbound(target)
    matched_rule = meta.get("rule") if meta.get("reason") == "rule" else None
    if FORCED.get() and (meta["reason"] == "fallback" or (meta.get("follow_default") and is_direct_node(ob)) or
                         (is_auto_direct_rule(meta.get("rule")) and
                          not _auto_rule_manual_locked(meta["rule"]))):
        ob = default_proxy_outbound()
        if not ob:
            return None, None, None, "强制代理未配置默认代理节点"
        _FORCED_MATCHED_RULE.set(matched_rule)
        meta = {"reason": "rule", "follow_default": True}
    _CURRENT_TUNNEL_RULE.set(meta.get("rule") if meta.get("reason") == "rule" else None)

    if meta.get("reason") == "rule":
        rule = meta.get("rule")
        follow_default = bool(meta.get("follow_default"))
        if ob is None:
            # 自定义规则指向的节点已被删除
            return await _connect_custom_rule(None, rule, target, port)
        is_direct = (ob.get("type") or "direct") == "direct"
        # 直连探测仅保护学习和故障判定，不能据此拒绝正常代理请求。
        # 明确指定了某个代理节点：按节点自己的上限 / 自动切换设置处理，
        # 不走全局「默认出口故障切换」。
        if not follow_default and not is_direct:
            return await _connect_custom_rule(ob, rule, target, port, response_watch)
        auto_direct = is_auto_direct_rule(rule) and not _auto_rule_manual_locked(rule)
        if (auto_direct and is_direct and rule.get("confirm_at")
                and default_proxy_outbound()):
            return await _proxy_fallback(ob, target, port, "直连等待二次确认")
        direct_ob = auto_direct and is_direct
        if not is_direct:
            quota_result = await _connect_default_quota(ob, target, port, context="分流规则")
            if quota_result is not None:
                return quota_result
        try:
            r, w = await _connect(ob, target, port)
        except Exception as direct_err:
            if not auto_direct:
                if not await direct_internet_ok(
                        max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
                    return None, None, ob, (
                        f"{type(direct_err).__name__}: {direct_err}；直连探测不可用，暂不切换")
                # 只有「默认代理出口」规则才使用全局自动切换；自定义节点
                # 即使名称恰好等于当前默认节点，也由节点自己的设置决定。
                if not is_direct and follow_default:
                    schedule_default_proxy_failover(ob, target, port, direct_err)
                return None, None, ob, f"{type(direct_err).__name__}: {direct_err}"
            # 自动学习的直连规则连 TCP 都失败：记录失败次数，并临时改走默认代理出口。
            online = await direct_internet_ok(max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE)
            if online:
                record_direct_rule_failure(
                    rule, reason="dns" if isinstance(direct_err, socket.gaierror) else "connect")
                print(f"[route] {target}:{port} 直连规则失败: "
                      f"{type(direct_err).__name__}: {direct_err}，改用默认代理出口",
                      flush=True)
                return await _proxy_fallback(
                    ob, target, port,
                    f"直连规则失败（{type(direct_err).__name__}: {direct_err}）")
            # 直连探测失败不代表代理不可用。不计失败、不降级，只回退本次请求。
            return await _proxy_fallback(ob, target, port, "直连及网络探测失败")

        if direct_ob:
            # 旧版本只按 TCP 成功就学直连，可能留下「TCP 通但 TLS 被重置」的规则。
            # 443 端口在使用前复核一次真实 TLS 握手；失败时临时改走代理。
            if port == 443 and auto_direct_needs_probe(rule):
                if await _shared_direct_check(ob, target):
                    mark_auto_direct_verified(rule)
                else:
                    try:
                        w.close()
                    except Exception:
                        pass
                    online = await direct_internet_ok(
                        max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE)
                    if online:
                        forget_auto_direct_verified(rule)
                        reason = _probe_failure.get()
                        if reason in ("limited", "server"):
                            rule.update(probe_state=reason, next_probe_at=time.time() + 600)
                            SUCCESS_DIRTY.add(_auto_direct_key(rule))
                            mark_auto_direct_verified(rule)
                        else:
                            record_direct_rule_failure(rule, reason=reason)
                    return await _proxy_fallback(ob, target, port, "直连 HTTPS 复核未通过")
            record_direct_rule_success(rule)
        return r, w, ob, None

    if meta.get("reason") == "fallback" and C.get("auto_learn", True):
        try:
            r, w = await _connect(ob, target, port)
        except Exception as direct_err:
            print(f"[route] {target}:{port} 直连失败: "
                  f"{type(direct_err).__name__}: {direct_err}", flush=True)
            online = await direct_internet_ok(max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE)
            return await _proxy_fallback(
                ob, target, port,
                f"直连失败（{type(direct_err).__name__}: {direct_err}）",
                learn_proxy=online)
        # TCP 连上不代表能用：443 端口额外做一次真实 TLS 握手验证
        if port == 443 and not await _shared_direct_check(ob, target):
            try:
                w.close()
            except Exception:
                pass
            online = await direct_internet_ok(max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE)
            msg = "直连 HTTPS 复核未通过"
            return await _proxy_fallback(
                ob, target, port,
                msg,
                learn_proxy=online and _probe_failure.get() not in ("server", "limited"))
        learned = await learn_route(
            target, (find_direct_outbound() or {}).get("name") or DIRECT_ALIAS, "direct")
        if learned:
            _CURRENT_TUNNEL_RULE.set(learned)
        if learned and is_auto_direct_rule(learned):
            # 刚完成 TLS 探测，后续请求在 TTL 内不必重复握手
            mark_auto_direct_verified(learned)
        return r, w, ob, None

    try:
        r, w = await _connect(ob, target, port)
        return r, w, ob, None
    except Exception as e:
        if not await direct_internet_ok(
                max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
            return None, None, ob, f"{type(e).__name__}: {e}；直连探测不可用"
        return None, None, ob, f"{type(e).__name__}: {e}"


async def open_tunnel(host, port, *, traffic_capture=None, response_watch=None):
    """兼容原有返回值的消费者入口；成功后把本次流量记到命中的规则上。"""
    _CURRENT_TUNNEL_RULE.set(None)
    _FORCED_MATCHED_RULE.set(None)
    opened=[]; kept=None
    guard_token=_TUNNEL_STREAM_GUARD.set((asyncio.current_task(),opened))
    try:
        r, w, ob, err = await _open_tunnel_impl(host, port, response_watch)
        if err is None:
            if FORCED.get() and ob and not is_direct_node(ob):
                if len(FORCED_SUCCESSES) >= 4096:
                    del FORCED_SUCCESSES[next(iter(FORCED_SUCCESSES))]
                FORCED_SUCCESSES[normalize_host(host)] = time.monotonic() + 300
            rule = _CURRENT_TUNNEL_RULE.get()
            byte_rule = rule or _FORCED_MATCHED_RULE.get()
            if traffic_capture is not None and ob and not is_direct_node(ob) and isinstance(byte_rule, dict):
                # 把实际代理出口对应的规则计数器绑定到消费者连接；后续编辑不串账。
                try:
                    traffic_capture.append(RULE_BYTES.bind(byte_rule))
                except Exception:
                    pass
            if ob and C.get("rule_share_enabled"):
                RECENT_ROUTES.record(normalize_host(host), ob, rule or {}, FORCED.get())
            if isinstance(rule, dict):
                # 自动规则只统计成功连接。联动组按请求和建连两者的较晚时间计时。
                record_rule_traffic(rule)
        if err is None:
            kept=w
        return r, w, ob, err
    finally:
        for stream in opened:
            if stream is not kept:
                try: stream.close()
                except Exception: pass
        _TUNNEL_STREAM_GUARD.reset(guard_token)
        _CURRENT_TUNNEL_RULE.set(None)
        _FORCED_MATCHED_RULE.set(None)


FIRST_RESPONSE_TIMEOUT = 10
_ZERO_RX = {}
_ZERO_RX_TASKS = {}


def _record_zero_rx(ob, rule, host):
    key = (rule.get("id"), ob["name"])
    if _MANAGED_TEST_ENDING or key in _ZERO_RX_TASKS or rule.get("outbound") != ob["name"]:
        return
    if len(_ZERO_RX) >= 4096 and key not in _ZERO_RX:
        _ZERO_RX.pop(next(iter(_ZERO_RX)))
    samples = _ZERO_RX.setdefault(key, deque(maxlen=3))
    now = time.monotonic()
    samples.append(now)
    if len(samples) == 3 and now - samples[0] <= 60:
        _ZERO_RX_TASKS[key] = asyncio.create_task(
            _check_zero_rx(key, samples, ob, rule, host))


async def _check_zero_rx(key, samples, ob, rule, host):
    def current():
        selected, meta = select_outbound(host)
        return (_ZERO_RX.get(key) is samples and rule.get("outbound") == ob["name"]
                and rule.get("enabled", True) and not rule.get("auto")
                and rule.get("action_mode") != "sync" and ob.get("auto_switch", True)
                and selected is ob and meta.get("rule") is rule)

    try:
        if not current() or not await direct_internet_ok(max_age=CONNECTIVITY_FAILURE_CHECK_MAX_AGE):
            return
        target = _failover_probe_target(host, 443)
        # Test the live managed client. A separate healthy process could mask a stalled one.
        result = await _test_one_target(ob, target, managed=False)
        if not current():
            return
        if result.get("ok"):
            _observe_failover(ob, True)
            return
        if not result.get("confirmed_failure"):
            return
        candidates = rank_failover_candidates(exclude=ob["name"], group=node_group(ob))
        for cand in candidates[:FAILOVER_MAX_CANDIDATES]:
            if not current():
                return
            if (_failover_blocked(cand) or quota_exceeded_for(cand)[0]
                    or find_outbound(cand["name"]) is not cand):
                continue
            ok, _ = await _quick_probe_outbound(cand, target)
            if not current():
                return
            if (not ok or _failover_blocked(cand) or quota_exceeded_for(cand)[0]
                    or find_outbound(cand["name"]) is not cand or node_group(cand) != node_group(ob)):
                continue
            # A working control distinguishes a broken route from a site outage.
            # Concurrent rules sharing the same node count only once during cooldown.
            if not _failover_blocked(ob):
                _observe_failover(ob, False)
            _observe_failover(cand, True)
            saved = _save_manual_failover(rule, ob, cand)
            add_notification("info" if saved else "warning", "custom_switch",
                             f"自动切换 · {ob['name']} → {cand['name']}" if saved else "自动切换未保存",
                             f"{host}:443 连续零下行，原出口复测失败，备用出口 HTTPS 响应正常。"
                             + ("已保存新出口。" if saved else "未保存新出口。"),
                             node=cand["name"], rule=_rule_label(rule))
            return
        add_notification("warning", "custom_drop", f"连续零下行 · {ob['name']}",
                         f"{host}:443 复测失败，同组无可验证的备用出口，保留原规则。",
                         node=ob["name"], rule=_rule_label(rule),
                         dedupe_key=f"zero-rx:{key}", cooldown=300)
    except Exception as exc:
        print(f"[custom] 零下行复测异常: {exc}", flush=True)
    finally:
        if _ZERO_RX.get(key) is samples:
            _ZERO_RX.pop(key)
        _ZERO_RX_TASKS.pop(key, None)


async def _forward_tunnel(reader, writer, up_r, up_w, ob, rule_bytes, watch):
    name = ob["name"]
    kind = "direct" if is_direct_node(ob) else "proxy"
    timer = None
    received = False
    client_done = False

    def missing():
        if timer and not timer.cancelled():
            timer.cancel()
            if not received and not client_done:
                _record_zero_rx(*watch)

    def upload(n):
        nonlocal timer
        if watch and not received and timer is None:
            timer = asyncio.get_running_loop().call_later(FIRST_RESPONSE_TIMEOUT, missing)
        add_traffic(name, "tx", n, kind, rule_bytes=rule_bytes)

    def download(n):
        nonlocal received
        if watch and not received:
            received = True
            if timer:
                timer.cancel()
            _ZERO_RX.pop((watch[1].get("id"), name), None)
            _observe_failover(ob, True)
        add_traffic(name, "rx", n, kind, rule_bytes=rule_bytes)

    async def forward(uploading):
        nonlocal client_done
        if uploading:
            await pipe(reader, up_w, upload)
            client_done = True
        else:
            await pipe(up_r, writer, download)
            missing()

    try:
        await asyncio.gather(forward(True), forward(False))
    finally:
        if timer:
            timer.cancel()


async def pipe(src, dst, on_bytes=None):
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
            if on_bytes:
                try:
                    on_bytes(len(data))
                except Exception:
                    pass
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
        up_r, up_w = await _establish_with_timeout(ob,host,port,15)
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"
    try:
        await asyncio.gather(pipe(client_r, up_w), pipe(up_r, client_w))
        return up_r, up_w, None
    finally:
        up_w.close()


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
    up_w=None
    try:
        capture = []
        watch = []
        up_r, up_w, ob, err = await open_tunnel(host, port, traffic_capture=capture, response_watch=watch)
        rule_bytes = capture[0] if capture else None
        if err:
            print(f"[socks5] {host}:{port} 失败: {err}", flush=True)
            writer.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            return

        writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        await writer.drain()
        print(f"[socks5] {host}:{port} -> {ob['name']}", flush=True)
        await _forward_tunnel(reader, writer, up_r, up_w, ob, rule_bytes, watch)
    finally:
        STATS["active"] -= 1
        if up_w is not None:
            try: up_w.close()
            except Exception: pass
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
    up_w=None
    try:
        capture = []
        watch = [] if is_connect else None
        up_r, up_w, ob, err = await open_tunnel(host, port, traffic_capture=capture, response_watch=watch)
        rule_bytes = capture[0] if capture else None
        if err:
            print(f"[http] {host}:{port} 失败: {err}", flush=True)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return

        if is_connect:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            print(f"[http] CONNECT {host}:{port} -> {ob['name']}", flush=True)
            await _forward_tunnel(reader, writer, up_r, up_w, ob, rule_bytes, watch)
            return

        # 普通 HTTP：经隧道后用 origin-form 转发
        print(f"[http] {method} {host}:{port}{path} -> {ob['name']}", flush=True)
        node_name = ob["name"]
        node_kind = "direct" if (ob.get("type") or "direct") == "direct" else "proxy"
        drop = {"proxy-connection", "proxy-authorization", "connection"}
        out = [f"{method} {path} HTTP/1.1"]
        for k, v in headers.items():
            if k.lower() not in drop:
                out.append(f"{k}: {v}")
        out.append("Connection: close")
        head_out = ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")
        # 普通请求只转发声明的字节数，按上游可写速度读取，避免缓存整份上传。
        cl = headers.get("content-length")
        length = int(cl) if cl is not None else len(rest)
        if length < 0:
            raise ValueError("非法 Content-Length")
        initial = rest[:length]
        up_w.write(head_out)
        if initial:
            up_w.write(initial)
        await up_w.drain()
        add_traffic(node_name, "tx", len(head_out) + len(initial), node_kind, rule_bytes=rule_bytes)

        remaining = length - len(initial)
        while remaining:
            chunk = await reader.read(min(65536, remaining))
            if not chunk:
                raise ConnectionError("上传中断")
            up_w.write(chunk)
            await up_w.drain()
            add_traffic(node_name, "tx", len(chunk), node_kind, rule_bytes=rule_bytes)
            remaining -= len(chunk)

        while True:
            data = await up_r.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
            add_traffic(node_name, "rx", len(data), node_kind, rule_bytes=rule_bytes)
    except Exception as e:
        print(f"[http] 转发异常: {e}", flush=True)
    finally:
        STATS["active"] -= 1
        if up_w is not None:
            try: up_w.close()
            except Exception: pass
        try:
            writer.close()
        except Exception:
            pass


async def handle_forced_proxy(reader, writer):
    token = FORCED.set(True)
    try:
        await handle_proxy(reader, writer)
    finally:
        FORCED.reset(token)


async def handle_proxy(reader, writer):
    task = asyncio.current_task()
    PROXY_TASKS.add(task)
    try:
        await _handle_proxy_client(reader, writer)
    finally:
        PROXY_TASKS.discard(task)
        writer.close()


async def _handle_proxy_client(reader, writer):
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


async def send_json(writer, obj, status=200, extra=""):
    body = json.dumps(obj, ensure_ascii=False).encode()
    reason = {
        200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
        409: "Conflict", 404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large",
        429: "Too Many Requests", 500: "Internal Server Error",
    }.get(int(status), "OK")
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Cache-Control: no-store\r\n"
        f"{extra}Connection: close\r\n\r\n".encode() + body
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


def _share_token_from(path, headers):
    """从查询参数 / 请求头里取共享密码；查询参数优先，方便扩展只配一个地址。"""
    raw = path.split("?", 1)[1] if "?" in path else ""
    if raw:
        qs = parse_qs(raw, keep_blank_values=True)
        for key in ("password", "token", "key"):
            values = qs.get(key)
            if values:
                return values[0]
    if headers.get("x-share-token-encoded"):
        return unquote(headers["x-share-token-encoded"])
    for key in ("x-share-token", "x-share-password"):
        value = headers.get(key)
        if value:
            return value
    auth = headers.get("authorization") or ""
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return ""


def _share_peer_key(writer):
    peer = writer.get_extra_info("peername")
    if isinstance(peer, (tuple, list)) and peer:
        return str(peer[0])
    return str(peer or "")


def _share_throttled(peer):
    item = SHARE_FAILS.get(peer)
    if not item:
        return False
    if time.monotonic() - item[1] > SHARE_FAIL_WINDOW:
        SHARE_FAILS.pop(peer, None)
        return False
    return item[0] >= SHARE_FAIL_LIMIT


def _share_note_failure(peer):
    now = time.monotonic()
    item = SHARE_FAILS.get(peer)
    if item is None or now - item[1] > SHARE_FAIL_WINDOW:
        if len(SHARE_FAILS) > 1024:
            SHARE_FAILS.clear()
        SHARE_FAILS[peer] = [1, now]
    else:
        item[0] += 1


async def serve_rule_share(writer, method, path, headers):
    """规则同步及客户端失败事件入口。

    这个接口故意不要求控制台 Basic 认证，因为扩展只会配置一个带密码的地址；
    密码本身就是凭据。支持 query（?password=）、Bearer 和 X-Share-Token。
    """
    cors = ("Access-Control-Allow-Origin: *\r\n"
            "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
            "Access-Control-Allow-Headers: Authorization, X-Share-Token, "
            "X-Client-Proxy-Hosts, X-Client-Event-Ids, X-Rule-Version, X-Share-Token-Encoded, X-Route-Host, If-None-Match\r\n"
            "Access-Control-Expose-Headers: ETag\r\n"
            "Access-Control-Allow-Private-Network: true\r\n"
            "Access-Control-Max-Age: 86400\r\n")
    if method == "OPTIONS":
        await send_raw(writer, "204 No Content", "text/plain; charset=utf-8", b"", cors)
        return
    events = path.split("?", 1)[0] == "/api/client/events"
    if method != ("POST" if events else "GET"):
        await send_json(writer, {"error": "请求方法不支持"}, 405, cors)
        return

    expected = str(C.get("rule_share_token") or "")
    if not C.get("rule_share_enabled") or not expected:
        await send_json(writer, {"error": "规则共享未开启"}, 403, cors)
        return

    peer = _share_peer_key(writer)
    if _share_throttled(peer):
        await send_json(writer, {"error": "密码错误次数过多，请稍后再试"}, 429, cors)
        return

    provided = _share_token_from(path, headers)
    if not provided or not secrets.compare_digest(provided.encode("utf-8"),
                                                  expected.encode("utf-8")):
        _share_note_failure(peer)
        await send_json(writer, {"error": "密码错误"}, 401, cors)
        return
    SHARE_FAILS.pop(peer, None)
    if path.split("?", 1)[0] == "/api/client/status":
        host = normalize_host(headers.get("x-route-host", ""))
        await send_json(writer, {"online": True, "default_node": C.get("final_outbound"),
                                 "recent": RECENT_ROUTES.lookup(host)}, extra=cors)
        return

    # 扩展上报的浏览器直连失败域名：分别计数并触发后台复测，
    # 并在后续学习时避免再把已经失败过的域名学成直连。
    reported = _parse_client_proxy_hosts(headers)
    if reported:
        async with LEARN_LOCK:
            ids = headers.get("x-client-event-ids", "").split(",")
            now = time.monotonic()
            for key, expiry in list(CLIENT_EVENTS.items()):
                if expiry <= now:
                    del CLIENT_EVENTS[key]
            fresh = []
            for host, event in zip(reported, ids if len(ids) == len(reported) else [""] * len(reported)):
                key = (host, event[:80])
                if key not in CLIENT_EVENTS:
                    fresh.append(host)
                    if len(CLIENT_EVENTS) >= 10000:
                        del CLIENT_EVENTS[next(iter(CLIENT_EVENTS))]
                    CLIENT_EVENTS[key] = now + (86400 if event else CLIENT_DIRECT_FAILURE_TTL)
            record_client_direct_failures(fresh)
        # 只学习本机强制代理近期实际连通过的目标，单独的外部报告不足以添加规则。
        if C.get("auto_learn", True) and default_proxy_outbound():
            for host in fresh:
                if FORCED_SUCCESSES.pop(host, 0) > now:
                    await learn_route(host)

    if events:
        await send_json(writer, {"ok": True}, extra=cors)
        return
    v2 = headers.get("x-rule-version") == "2"
    cached = _share_cache.get(v2)
    if not cached or cached[0] is not C:
        payload = build_rule_share_payload()
        if v2:
            payload["policy"] = list(client_policy(C, resolve_rule_outbound, is_direct_node))
            payload["version"] = 2
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
        _share_cache[v2] = (C, body, etag)
    else:
        _, body, etag = cached
    extra = cors + f'ETag: {etag}\r\nCache-Control: no-cache\r\n'
    if headers.get("if-none-match") == etag:
        # 扩展定时轮询时带上 If-None-Match 就能拿到 304，省掉重复传输。
        await send_raw(writer, "304 Not Modified", "application/json; charset=utf-8",
                       b"", extra)
        return
    await send_raw(writer, "200 OK", "application/json; charset=utf-8", body, extra)


def config_version():
    # 统计刷新不应导致正在编辑的配置失效。
    rules = [{k: v for k, v in r.items() if k not in RUNTIME_FIELDS} for r in C["rules"]]
    return hashlib.sha256(json.dumps(dict(C, rules=rules), sort_keys=True).encode()).hexdigest()



def _migration_history():
    return dict(node_stats=NODE_STATS, node_health=_health_store(), notifications=NOTIFICATIONS,
                traffic=_traffic_payload(), rule_traffic=RULE_BYTES.export_data())


def _restore_migration(cfg, history, outbounds_changed):
    global NODE_STATS, _HEALTH, NOTIFICATIONS, TRAFFIC, TRAFFIC_SERIES, TRAFFIC_DIRTY, RULE_BYTES
    health, traffic = history["node_health"], history["traffic"]
    if not isinstance(health, dict) or not isinstance(history["node_stats"], dict):
        raise ValueError("节点历史格式错误")
    for record in health.values():
        if not isinstance(record, dict) or not isinstance(record.get("failover_times", []), list):
            raise ValueError("健康记录格式错误")
        stamps = [record.get(k, 0) for k in ("failed_at", "disabled_at", "cooldown_from")]
        for value in stamps + record.get("failover_times", []):
            if type(value) not in (int, float) or value < 0:
                raise ValueError("健康记录时间错误")
    final = next(o for o in cfg["outbounds"] if o["name"].strip() == cfg["final_outbound"])
    if health.get(_health_id(final), {}).get("disabled_at"):
        raise ValueError("默认出口已失效")
    stats = _parse_node_stats(history["node_stats"])
    if len(stats) != len(history["node_stats"]) or not isinstance(history["notifications"], list):
        raise ValueError("测速或通知记录格式错误")
    notices = _parse_notifications(history["notifications"])
    if len(notices) != len(history["notifications"]):
        raise ValueError("通知记录不完整")
    if traffic["version"] != 2 or not isinstance(traffic["nodes"], dict):
        raise ValueError("流量记录格式错误")
    for kind in TRAFFIC_KINDS:
        if not isinstance(traffic["global"][kind]["buckets"], list):
            raise ValueError("流量时间序列格式错误")
    nodes, series = _parse_traffic(traffic, time.time())
    if len(nodes) != len(traffic["nodes"]):
        raise ValueError("节点流量记录不完整")
    files = {"node_health.json": health, "node_stats.json": stats, "notifications.json": notices,
             "traffic_stats.json": traffic, "rule_traffic.json": history["rule_traffic"]}
    os.makedirs(DATA_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix=".migration-") as stage:
        for name, data in files.items():
            with open(os.path.join(stage, name), "w", encoding="utf8") as f:
                json.dump(data, f, ensure_ascii=False, allow_nan=False)
        counters = RuleTraffic(stage)
        counters.load()
        counters.sync_rules(cfg["rules"])
        if not counters.read_ok or len(counters.counters) != len(history["rule_traffic"]["rules"]):
            raise ValueError("规则流量与配置不匹配")
        save_config(cfg, stage)
        if outbounds_changed:
            create_node_backup(C)
        # 先校验全部文件，再替换。写入失败时恢复已经替换的文件。
        replaced = []
        try:
            for name in [*files, "rule_stats.json", "config.json"]:
                dest = os.path.join(DATA_DIR, name)
                src = os.path.join(stage, name)
                old = src + ".old" if os.path.exists(dest) else None
                if old:
                    shutil.copy2(dest, old)
                os.replace(src, dest)
                replaced.append((dest, old))
        except OSError:
            for dest, old in reversed(replaced):
                if old:
                    os.replace(old, dest)
                else:
                    os.unlink(dest)
            raise
    counters.path = os.path.join(DATA_DIR, "rule_traffic.json")
    RULE_BYTES, NODE_STATS, _HEALTH, NOTIFICATIONS = counters, stats, health, notices
    TRAFFIC, TRAFFIC_SERIES, TRAFFIC_DIRTY = nodes, series, False
    _ACTION_TARGETS.clear()
    NOTIFY_DEDUPE.clear()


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
        if not 0 <= cl <= 16 * 1024 * 1024:
            await send_json(writer, {"error": "请求大小超出限制"}, 413)
            return
        if cl:
            body = await asyncio.wait_for(reader.readexactly(cl), 30)

        route = path.split("?", 1)[0]

        # 规则共享接口用独立密码鉴权，不走控制台 Basic 认证。
        if route in (RULE_SHARE_PATH, "/api/client/events", "/api/client/status"):
            await serve_rule_share(writer, method, path, headers)
            return

        if not check_auth(headers):
            await send_raw(writer, "401 Unauthorized", "text/plain; charset=utf-8",
                           "需要认证".encode(),
                           'WWW-Authenticate: Basic realm="Proxy Console"\r\n')
            return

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

        migration = route == "/api/migration"
        if migration and method == "GET":
            if not RULE_BYTES.read_ok:
                await send_json(writer, {"error": RULE_BYTES.error}, 409)
                return
            await send_json(writer, dict(config=C, history=_migration_history()))
            return

        # ---- 读配置 ----
        if route == "/api/config" and method == "GET":
            await send_json(writer, dict(C, _version=config_version()))
            return

        # ---- 手动规则排序：只更新顺序，不覆盖其他配置 ----
        if route == "/api/rules/manual-order" and method == "POST":
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeError):
                await send_json(writer, {"error": "排序请求不是有效 JSON"}, 400)
                return
            if not isinstance(data, dict) or not isinstance(data.get("_version"), str):
                await send_json(writer, {"error": "必须提供当前配置版本"}, 400)
                return
            if data["_version"] != config_version():
                await send_json(writer, {"error": "配置已更新，本次拖动未保存，请重新选择"}, 409)
                return
            # The payload is a complete permutation of existing manual slots.
            # Preserve every automatic rule, including interleaved positions and
            # runtime metadata. Do not accept any modified rule fields.
            rules = C.get("rules", [])
            slots = [i for i, r in enumerate(rules) if not r.get("auto")]
            order = data.get("order")
            if (not isinstance(order, list) or len(order) != len(slots)
                    or any(type(i) is not int for i in order) or set(order) != set(slots)):
                await send_json(writer, {"error": "排序必须完整且仅包含手动规则，不能重复或丢失"}, 400)
                return
            if order != slots:
                reordered = list(rules)
                for dest, source in zip(slots, order):
                    reordered[dest] = rules[source]
                new = dict(C, rules=reordered)
                # No await between version check and atomic persistence; a
                # competing web/automatic task cannot interleave on this loop.
                try:
                    save_config(new)
                except Exception as exc:
                    await send_json(writer, {"error": f"排序写入失败: {exc}"}, 500)
                    return
                C = new
                bump_config_rev()
            await send_json(writer, {"ok": True, "config_rev": CONFIG_REV, "_version": config_version()})
            return

        # ---- 写配置 ----
        if (route == "/api/config" or migration) and method == "PUT":
            try:
                new = json.loads(body.decode("utf-8"))
            except Exception as e:
                await send_json(writer, {"error": f"JSON 解析失败: {e}"}, 400)
                return

            if not isinstance(new, dict):
                await send_json(writer, {"error": "配置必须是对象"}, 400)
                return
            if migration:
                if RULE_BYTES.writing or _HEALTH_PROGRESS["running"] or AUTO_DETECT_RUNNING:
                    await send_json(writer, {"error": "检测或统计保存中，请稍后重试"}, 409)
                    return
                history, new = new.get("history"), new.get("config")
                if not isinstance(history, dict) or not isinstance(new, dict) or not new.get("_version"):
                    await send_json(writer, {"error": "迁移数据不完整"}, 400)
                    return
                if not all(isinstance(new.get(k, ""), str) for k in ("web_username", "web_password")):
                    await send_json(writer, {"error": "控制台凭据格式错误"}, 400)
                    return
            version = new.pop("_version", None)
            if version is not None and version != config_version():
                await send_json(writer, {"error": "配置已更新，请保留编辑内容并刷新后重试"}, 409)
                return
            if not migration and version and isinstance(new.get("rules"), list):
                by_id = {r["id"]: r for r in C["rules"] if r.get("id")}
                for rule in new["rules"]:
                    old = by_id.get(str(rule.get("id"))) if isinstance(rule, dict) else None
                    if old:
                        rule.update({k: old[k] for k in RUNTIME_FIELDS if k in old})
            # 兼容旧版前端 / 脚本：缺少新字段时补默认值，避免保存时清空绕过列表
            new.setdefault("bypass_domains", list(DEFAULT_BYPASS_DOMAINS))
            new.setdefault("auto_learn", True)
            new.setdefault("follow_default_proxy", True)
            new.setdefault("auto_failover", True)
            for key, default in FAILOVER_SETTINGS.items():
                new.setdefault(key, C.get(key, default))
            new.setdefault("action_idle_minutes", C.get("action_idle_minutes", 60))
            # 旧前端不认识分组名称时，保留当前值而不是清空。
            new.setdefault("group_names", C.get("group_names", {}))
            new["group_names"] = normalize_group_names(new.get("group_names"))
            # 旧前端不认识规则共享字段时，保留当前值而不是清空密码。
            new.setdefault("rule_share_enabled", C.get("rule_share_enabled", False))
            new.setdefault("rule_share_token", C.get("rule_share_token", ""))
            # 旧前端不认识邮件通知字段时，保留当前值。
            for key in ("notify_email_enabled", "smtp_host", "smtp_port", "smtp_tls",
                        "smtp_user", "smtp_password", "notify_email_from", "notify_email_to"):
                new.setdefault(key, C.get(key, DEFAULT_CONFIG.get(key)))
            if isinstance(new.get("rule_share_token"), str):
                new["rule_share_token"] = new["rule_share_token"].strip()

            # 旧前端 / 旧脚本可能仍把规则的代理出口写成具体节点名，
            # 跟着默认代理的模式下统一归一化为 PROXY 别名再校验和保存。
            normalize_rule_outbounds(new)

            final = next((o for o in new.get("outbounds", []) if isinstance(o,dict) and o.get("name")==new.get("final_outbound")),None)
            if not migration and node_invalid(final):
                await send_json(writer,{"error":"恢复失效节点后才可设为默认出口"},409)
                return
            err = validate_config(new)
            if err:
                await send_json(writer, {"error": err}, 400)
                return
            # 手动编辑规则（改出口 / 标记 manual）后，及时清掉已失效的直连试用，
            # 防止旧试用在用户接管后还触发自动回滚。
            normalize_auto_rule_metadata(new)
            assign_rule_identities(new["rules"], None if migration else C.get("rules", []))

            # 节点列表有变化时，先把保存前的旧配置留一份，供「节点恢复」使用。
            # 必须在 stamp_node_updates 之前比较，否则 updated_at 变化会被误判成节点改动。
            for ob in new.get("outbounds") or []:
                if isinstance(ob, dict):
                    normalize_node_quota(ob)
                    normalize_node_location(ob)
                    normalize_node_group(ob)
            outbounds_changed = (outbounds_fingerprint(new.get("outbounds")) !=
                                 outbounds_fingerprint(C.get("outbounds")))
            if outbounds_changed and not migration:
                try:
                    backup_name = create_node_backup(C)
                    print(f"[web] 节点变更前已备份配置: {backup_name}", flush=True)
                except Exception as e:
                    print(f"[web] 节点备份失败（不影响保存）: {e}", flush=True)

            # 只有节点内容真的变了才刷新该节点的最后更新日期
            if migration:
                ensure_node_timestamps(new, time.time())
            else:
                stamp_node_updates(new, C)

            restart = (new.get("proxy_listen") != C.get("proxy_listen") or
                       new.get("web_listen") != C.get("web_listen"))
            try:
                if migration:
                    _restore_migration(new, history, outbounds_changed)
                else:
                    save_config(new)
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
                await send_json(writer, {"error": f"数据格式错误: {e}"}, 400)
                return
            except Exception as e:
                await send_json(writer, {"error": f"写入失败: {e}"}, 500)
                return

            C = new
            _prune_failover_observations()
            AUTO_DIRECT_VERIFIED.clear()  # 规则可能被替换，旧的 TLS 校验结果作废
            bump_config_rev()
            reconcile_hysteria()
            reconcile_singbox()
            # 新节点 / 导入的节点如果还没有国家、地区，后台自动定位（不阻塞保存）。
            _schedule_node_locations()
            print("[web] 配置已更新并持久化", flush=True)
            await send_json(writer, {"ok": True, "restart_required": restart,
                                     "config_rev": CONFIG_REV, "_version": config_version()})
            return

        # ---- 状态 ----
        if route == "/api/status" and method == "GET":
            failures = {name: _failover_record(ob).get("failover_times", [])
                        for name in sorted(_FAILED_OUTBOUNDS)
                        if (ob := find_outbound(name)) and not node_invalid(ob)}
            await send_json(writer, {
                "running": True,
                "proxy_listen": C.get("proxy_listen"),
                "web_listen": C.get("web_listen"),
                "failover_failed_nodes": list(failures),
                "failover_failure_times": failures,
                "node_health_invalid": _health_list(invalid_only=True)["invalid"],
                "connections": STATS["active"],
                "managed_clients": {"singbox":_SB_POOL.snapshot(),"hysteria":_HY_POOL.snapshot(),
                                    "rule_proxy_nodes":len(_effective_proxy_names()),
                                    "test_tasks":len(_MANAGED_TEST_TASKS)},
                "total_connections": STATS["total"],
                "uptime": fmt_uptime(time.time() - START_TIME),
                "config_rev": CONFIG_REV,
                **_status_rule_counts(),
                "notif_unread": unread_notification_count(),
                "auto_detect_running": AUTO_DETECT_RUNNING,
                "periodic_check": periodic_status(),
            })
            return

        # ---- 自动学习规则检测 ----
        if route == "/api/auto-rules/detect":
            if method == "POST":
                scope = parse_qs(urlparse(path).query).get("scope", ["all"])[0]
                if scope not in ("recent", "all"):
                    await send_json(writer, {"error": "不支持的检测范围"}, 400)
                    return
                started = start_auto_rule_detection(recent_only=scope == "recent")
                await send_json(writer, {"ok": True, "started": started,
                                         "running": True})
                return
            if method == "GET":
                await send_json(writer, {"running": AUTO_DETECT_RUNNING,
                                         "progress": AUTO_DETECT_PROGRESS,
                                         "summary": AUTO_DETECT_SUMMARY})
                return

        # ---- 通知中心 ----
        if route == "/api/notifications" and method == "GET":
            try:
                limit = int((parse_qs(urlparse(path).query).get("limit") or ["100"])[0])
            except (TypeError, ValueError):
                limit = 100
            await send_json(writer, notification_payload(limit))
            return
        if route == "/api/notifications/read" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            ids = req.get("ids") if isinstance(req, dict) else None
            mark_notifications_read(ids)
            await send_json(writer, {"ok": True, "unread": unread_notification_count()})
            return
        if route == "/api/notifications/undo" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            nid = req.get("id") if isinstance(req, dict) else ""
            result = await undo_notification(nid)
            await send_json(writer, result, 200 if result.get("ok") else 400)
            return
        if route == "/api/notifications/clear" and method == "POST":
            clear_notifications()
            await send_json(writer, {"ok": True, "unread": 0})
            return
        if route == "/api/notify/test" and method == "POST":
            ok, error = await send_test_email()
            await send_json(writer, {"ok": ok, "error": error},
                            200 if ok else 400)
            return

        # ---- 出站节点流量统计（代理/直连分开，累计 + 近期均速 + 最近 2 天 1 分钟序列）----
        if route == "/api/rule-traffic" and method == "GET":
            await send_json(writer, RULE_BYTES.snapshot(C.get("rules", [])))
            return

        if route == "/api/traffic-stats" and method == "GET":
            await send_json(writer, traffic_snapshot())
            return

        if route == "/api/node-health" and method in ("GET","POST"):
            if method=="GET":
                await send_json(writer,_health_list())
            else:
                try:
                    req=json.loads(body.decode("utf8") or "{}")
                    result,code=await _health_request(req)
                except Exception as e:
                    result,code={"error":str(e)},400
                await send_json(writer,result,code)
            return

        # ---- 连通性测试 ----
        if route == "/api/test" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            result = await _test_until_disconnect(reader,test_outbound(req.get("outbound", "")))
            if result is not None:
                await send_json(writer, result)
            return

        # ---- 分享链接（节点二维码）----
        if route == "/api/share" and method == "GET":
            links = {}
            for ob in C.get("outbounds", []):
                link, note = build_share_link(ob)
                links[ob.get("name")] = {"link": link, "note": note}
            await send_json(writer, {"links": links})
            return

        # ---- 节点导出：按名称生成可被「节点导入」直接接收的 sing-box 出站 JSON ----
        if route == "/api/nodes/export" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception as e:
                await send_json(writer, {"error": f"JSON 解析失败: {e}"}, 400)
                return
            names = req.get("names") if isinstance(req, dict) else None
            if not isinstance(names, list):
                names = []
            by_name = {}
            for ob in C.get("outbounds", []) or []:
                if isinstance(ob, dict):
                    by_name[str(ob.get("name") or "")] = ob
            grouped = isinstance(req, dict) and req.get("include_groups") is True
            if grouped and len(names) > MAX_BUNDLE_NODES:
                await send_json(writer, {"error": f"每个节点包最多 {MAX_BUNDLE_NODES} 个节点，请分批导出"}, 400)
                return
            out, group_rows, skipped, seen = [], [], [], set()
            for raw_name in names[:2000]:
                name = str(raw_name or "").strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                ob = by_name.get(name)
                if ob is None:
                    skipped.append({"name": name, "reason": "节点不存在"})
                    continue
                try:
                    exported = node_to_export_outbound(ob)
                    out.append(exported)
                    if grouped:
                        group_rows.append((exported, node_group(ob)))
                except Exception as e:
                    skipped.append({"name": name, "reason": str(e)})
            payload = grouped_node_export(group_rows, normalize_group_names(C.get("group_names"))) if grouped else out
            text = json.dumps(payload, ensure_ascii=False, indent=2) if out else ""
            if grouped and len(text.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
                await send_json(writer, {"error": "节点包超过 2MB，请分批导出"}, 400)
                return
            await send_json(writer, {
                "text": text,
                "count": len(out),
                "skipped": skipped,
            })
            return

        # ---- 节点备份列表 / 立即备份 ----
        if route == "/api/node-backups" and method == "GET":
            try:
                await send_json(writer, list_node_backups())
            except Exception as e:
                await send_json(writer, {"error": f"读取备份失败: {e}"}, 500)
            return
        if route == "/api/node-backups" and method == "POST":
            try:
                name = create_node_backup(C, manual=True)
            except Exception as e:
                await send_json(writer, {"error": f"备份失败: {e}"}, 500)
                return
            await send_json(writer, {"ok": True, "name": name})
            return

        # ---- 节点导入（粘贴链接 / JSON / 订阅地址）----
        if route == "/api/nodes/parse" and method == "POST":
            if len(body) > MAX_IMPORT_TEXT_BYTES * 3:
                await send_json(writer, {"error": "导入内容过大"}, 413)
                return
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception as e:
                await send_json(writer, {"error": f"JSON 解析失败: {e}"}, 400)
                return
            text = req.get("text") if isinstance(req, dict) else None
            force_sub = bool(req.get("subscription")) if isinstance(req, dict) else False
            try:
                result = await parse_node_import(text, force_subscription=force_sub)
            except ValueError as e:
                await send_json(writer, {"error": str(e)}, 400)
                return
            except Exception as e:
                await send_json(writer, {"error": f"解析失败: {e}"}, 500)
                return
            await send_json(writer, result)
            return

        # ---- 节点国家 / 地区定位（只查询，不直接改配置）----
        if route == "/api/nodes/geolocate" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception as e:
                await send_json(writer, {"error": f"JSON 解析失败: {e}"}, 400)
                return
            nodes = req.get("nodes") if isinstance(req, dict) else None
            if not isinstance(nodes, list):
                nodes = []
            nodes = [n for n in nodes[:MAX_IMPORT_NODES] if isinstance(n, dict)]
            results = await _geolocate_hosts_async(
                [node_location_host(n) for n in nodes])
            await send_json(writer, {"results": results})
            return

        # ---- 批量测速（连通性 + 下载速度）----
        if route == "/api/speedtest" and method == "GET":
            await send_json(writer, {"targets": speed_target_lines()})
            return

        if route == "/api/speedtest" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            names = req.get("outbounds")
            if not isinstance(names, list) or not names:
                names = [ob.get("name") for ob in C.get("outbounds", [])]
            names = [str(n).strip() for n in names if str(n or "").strip()][:64]
            if not names:
                await send_json(writer, {"error": "没有可测速的节点"}, 400)
                return
            unknown = [n for n in names if find_outbound(n) is None]
            if unknown:
                await send_json(writer, {"error": f"节点不存在: {', '.join(unknown[:5])}"}, 400)
                return
            targets = req.get("targets")
            if "targets" in req and (not isinstance(targets, list) or not targets
                                      or any(not isinstance(t, str) for t in targets)):
                await send_json(writer, {"error": "请至少选择一个测试地址"}, 400)
                return
            result = await speed_test_until_disconnect(reader, names, targets)
            if result is not None:
                await send_json(writer, result, 200 if result["ok"] else 400)
            return

        # ---- 同步浏览器里的历史测速结果（供默认代理故障切换排序）----
        if route == "/api/speed-history" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            raw = req.get("results") if isinstance(req, dict) else None
            if not isinstance(raw, dict):
                await send_json(writer, {"error": "results 必须是对象"}, 400)
                return
            known = {ob.get("name") for ob in C.get("outbounds", [])}
            items = []
            for name, item in list(raw.items())[:256]:
                if name not in known or not isinstance(item, dict) or not item.get("ok"):
                    continue
                try:
                    kbps = float(item.get("kbps") or 0)
                except (TypeError, ValueError):
                    continue
                if kbps <= 0:
                    continue
                items.append({"name": name, **item})
            record_speed_results(items)
            await send_json(writer, {"ok": True, "count": len(items)})
            return

        # ---- 视频测速（取真实 googlevideo 流）----
        if route == "/api/videotest" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                req = {}
            names = req.get("outbounds")
            if not isinstance(names, list) or not names:
                names = [ob.get("name") for ob in C.get("outbounds", [])]
            names = [str(n).strip() for n in names if str(n or "").strip()][:32]
            if not names:
                await send_json(writer, {"error": "没有可测速的节点"}, 400)
                return
            unknown = [n for n in names if find_outbound(n) is None]
            if unknown:
                await send_json(writer, {"error": f"节点不存在: {', '.join(unknown[:5])}"}, 400)
                return
            result=await _test_until_disconnect(reader,run_video_test(names))
            if result is not None:
                await send_json(writer,result)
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
    for key, default in FAILOVER_SETTINGS.items():
        value = cfg.get(key, default)
        if type(value) is not int or not 1 <= value <= 9007199254740991:
            return f"{key} 必须是正整数"
    minutes = cfg.get("action_idle_minutes", 60)
    if type(minutes) is not int or minutes < 1:
        return "一致行动时间必须为正整数分钟"
    if not isinstance(cfg.get("auto_failover", True), bool):
        return "auto_failover 必须是布尔值"
    if not isinstance(cfg.get("rule_share_enabled", False), bool):
        return "rule_share_enabled 必须是布尔值"
    share_token = cfg.get("rule_share_token", "")
    if not isinstance(share_token, str):
        return "rule_share_token 必须是字符串"
    if len(share_token) > MAX_SHARE_TOKEN_LEN:
        return f"共享密码最多 {MAX_SHARE_TOKEN_LEN} 个字符"
    if any(ord(c) < 32 or ord(c) == 127 for c in share_token):
        return "共享密码不能包含控制字符"
    if cfg.get("rule_share_enabled") and not share_token.strip():
        return "开启规则共享前请先设置共享密码"

    group_names = cfg.get("group_names", {})
    if not isinstance(group_names, dict):
        return "group_names 必须是对象"
    for key, value in group_names.items():
        try:
            group_no = int(str(key))
        except (TypeError, ValueError):
            return f"分组名称的分组序号不合法：{key}"
        if group_no < 1:
            return f"分组名称的分组序号不合法：{key}"
        if not isinstance(value, str):
            return f"分组 {group_no} 的分组名称必须是字符串"
        if len(value) > MAX_GROUP_NAME_LEN:
            return f"分组 {group_no} 的分组名称最多 {MAX_GROUP_NAME_LEN} 个字符"

    if not isinstance(cfg.get("notify_email_enabled", False), bool):
        return "notify_email_enabled 必须是布尔值"
    if not isinstance(cfg.get("smtp_tls", True), bool):
        return "smtp_tls 必须是布尔值"
    for key in ("smtp_host", "smtp_user", "smtp_password",
                "notify_email_from", "notify_email_to"):
        if not isinstance(cfg.get(key, ""), str):
            return f"{key} 必须是字符串"
    try:
        smtp_port = int(cfg.get("smtp_port") or 587)
    except (TypeError, ValueError):
        return "smtp_port 必须是 1-65535 的整数"
    if not (1 <= smtp_port <= 65535):
        return "smtp_port 必须是 1-65535 的整数"
    if cfg.get("notify_email_enabled"):
        if not str(cfg.get("smtp_host") or "").strip():
            return "开启邮件通知前请填写 SMTP 服务器"
        if not str(cfg.get("notify_email_to") or "").strip():
            return "开启邮件通知前请填写收件邮箱"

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
        quota_mb = ob.get("quota_mb", -1)
        if isinstance(quota_mb, bool) or not isinstance(quota_mb, (int, float)):
            return f"节点 {n} 的流量上限必须是数字（-1 表示无限制）"
        if quota_mb < -1:
            return f"节点 {n} 的流量上限不能小于 -1"
        period = ob.get("quota_period", DEFAULT_QUOTA_PERIOD)
        if period not in QUOTA_PERIODS:
            return f"节点 {n} 的流量周期不合法"
        for key in ("quota_up", "quota_down", "auto_switch"):
            if not isinstance(ob.get(key, True), bool):
                return f"节点 {n} 的 {key} 必须是布尔值"
        group = ob.get("group", DEFAULT_NODE_GROUP)
        if isinstance(group, bool) or not isinstance(group, int) or group < 1:
            return f"节点 {n} 的分组序号必须是大于 0 的整数"
        if quota_mb >= 0 and not ob.get("quota_up", True) and not ob.get("quota_down", True):
            return f"节点 {n} 设置了流量上限，请至少勾选上传或下载其中一项"
        for key in NODE_LOCATION_FIELDS:
            if key in ob and not isinstance(ob.get(key), str):
                return f"节点 {n} 的 {key} 必须是字符串"
            if isinstance(ob.get(key), str) and len(ob.get(key)) > 120:
                return f"节点 {n} 的 {key} 过长"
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
    actions = {}
    proxies = {o["name"] for o in cfg["outbounds"] if not is_direct_node(o)}
    for r in cfg.get("rules", []):
        if any(k in r for k in ("action_mode", "action_group", "action_name")):
            key, label, mode = (r.get(k) for k in ("action_group", "action_name", "action_mode"))
            if str(r.get("outbound")) not in proxies:
                return "联动规则需要指定具体代理节点"
            if (r.get("auto") or mode not in ("sync", "idle")
                    or not isinstance(key, str) or not 1 <= len(key.strip()) <= 80
                    or not isinstance(label, str) or not 1 <= len(label.strip()) <= 32
                    or actions.setdefault(key, (mode, label)) != (mode, label)):
                return "请检查手动规则的联动模式和组名"
        outbound = r.get("outbound")
        ob_name = str(outbound or "").strip()
        if ob_name.upper() not in (PROXY_ALIAS, DIRECT_ALIAS) and ob_name not in names:
            return f"规则 {r.get('value') or r.get('type')} 指向了不存在的节点"
        if r.get("type") != "final" and not (r.get("value") or "").strip():
            return "规则匹配值不能为空"
    return None


def stamp_node_updates(new_cfg, old_cfg):
    """按节点内容是否变化维护 updated_at；DIRECT 也记录，前端自行决定是否展示。"""
    now = time.time()
    old_nodes = {}
    for ob in (old_cfg or {}).get("outbounds") or []:
        if not isinstance(ob, dict):
            continue
        name = str(ob.get("name") or "").strip()
        if name:
            old_nodes[name] = ob
    for ob in new_cfg.get("outbounds") or []:
        if not isinstance(ob, dict):
            continue
        name = str(ob.get("name") or "").strip()
        if not name:
            continue
        prev = old_nodes.get(name)
        if prev is None:
            ob["updated_at"] = now
            continue
        # updated_at 本身不参与比较，避免前端每次保存都刷新所有节点的时间。
        a = {k: v for k, v in ob.items() if k != "updated_at"}
        b = {k: v for k, v in prev.items() if k != "updated_at"}
        if a != b:
            ob["updated_at"] = now
        elif _valid_node_timestamp(prev.get("updated_at")):
            ob["updated_at"] = prev["updated_at"]
        else:
            ob["updated_at"] = now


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


async def _http_status_probe(reader, writer, target, timeout=8, *, method="HEAD", verify=False):
    """在已建立的隧道里做一次真实的 HTTP(S) 请求，返回状态码。

    仅测试 TCP 连接会产生误报：很多代理会先返回连接成功，等真正转发时才断开。
    """
    host = target["host"]
    port = target["port"]
    path = target["path"] or "/"
    host_disp = f"[{host}]" if ":" in host else host
    host_header = host_disp if port in (80, 443) else f"{host_disp}:{port}"
    req = (
        f"{method} {path} HTTP/1.1\r\n"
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
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    sslobj = ctx.wrap_bio(
        incoming, outgoing, server_side=False,
        server_hostname=host if verify or not _is_ip(host) else None,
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
    if isinstance(e, ProbeSetupError):
        return f"本地客户端：{e}"
    if _managed_pool(ob):
        if not _managed_alive(ob):
            return f"本地代理客户端未就绪：{e}"
        return f"经代理访问目标失败：{e}"
    if isinstance(e, ssl.SSLError):
        return f"TLS 连接失败：{e}"
    if isinstance(e, asyncio.TimeoutError):
        return "连接超时：目标或上游在限定时间内无响应"
    if isinstance(e, (ConnectionError, OSError)):
        return f"连接失败：{e}"
    return f"{type(e).__name__}: {e}"


def _managed_alive(ob):
    pool=_managed_pool(ob)
    if not pool:
        return False
    session=_test_session(ob)
    return session.alive() if session is not None else pool.alive(ob["name"])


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
                    r, w = await _establish_with_timeout(ob,target["host"],target["port"],6)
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
            "confirmed_failure": not isinstance(e,ProbeSetupError) and isinstance(e,(ConnectionError,OSError,asyncio.TimeoutError)) and (not managed or _managed_alive(ob)),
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
    try:
        async with _managed_test_scope(ob):
            results = await asyncio.gather(*[run_line(line) for line in lines])
    except (ProbeSetupError,OSError) as exc:
        results=[{"target":line,"ok":False,"latency_ms":0,"error":str(exc),"confirmed_failure":False} for line in lines]
    resp = {
        "ok": all(r["ok"] for r in results),
        "results": results,
        "latency_ms": int((time.time() - t0) * 1000),
    }
    if any(r.get("ok") for r in results):
        _observe_failover(ob, True)
    # 单目标时保留旧版字段，兼容已有调用方
    if len(results) == 1:
        r0 = results[0]
        if r0["ok"]:
            resp["http_status"] = r0.get("http_status")
        else:
            resp["error"] = r0.get("error", "")
    return resp


# ------------------------------------------------------------------
# 批量测速：连通性 + 实际下载速度
# ------------------------------------------------------------------
SPEED_MAX_BYTES = 2 * 1024 * 1024      # 每个节点最多下载 2MB 用于估算速度
SPEED_BUDGET = 12.0                    # 单个节点总耗时上限（秒）
SPEED_CONNECT_TIMEOUT = 8.0            # 建连（含拉起客户端）等待上限（秒）
SPEED_CONCURRENCY = 1                  # 串行测速：并发会互相抢带宽，测出来的速度偏低


def speed_test_target():
    """测速目标：取第一个带 scheme 的测试目标，默认 YouTube 首页。"""
    raw = C.get("test_target") or os.environ.get("TEST_TARGET") or DEFAULT_TEST_TARGET
    for line in test_target_lines(raw) or [DEFAULT_TEST_TARGET]:
        target = parse_target(line)
        if target and target.get("scheme"):
            return target
    return parse_target(DEFAULT_TEST_TARGET)


def _parse_http_status(head):
    line = head.split(b"\r\n", 1)[0]
    if not line.startswith(b"HTTP/"):
        raise ConnectionError(f"未收到 HTTP 响应：{line[:80]!r}")
    parts = line.split()
    if len(parts) < 2 or not parts[1].isdigit():
        raise ConnectionError(f"HTTP 状态行异常：{line[:80]!r}")
    return int(parts[1])


async def _speed_probe(ob, target, max_bytes=SPEED_MAX_BYTES, budget=SPEED_BUDGET,
                       connect_timeout=SPEED_CONNECT_TIMEOUT):
    """经节点真实 GET 一次目标，统计首字节延迟与平均下载速度。

    只测 TCP 会被“能连上但不转发”的免费节点骗到，所以这里一定读到响应体。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    host, port = target["host"], target["port"]

    def left():
        return max(0.1, deadline - loop.time())

    host_disp = f"[{host}]" if ":" in host else host
    host_header = host_disp if port in (80, 443) else f"{host_disp}:{port}"
    request = (
        f"GET {target.get('path') or '/'} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        "User-Agent: Mozilla/5.0 (ProxyConsole-SpeedTest)\r\n"
        "Accept: text/html,application/xhtml+xml,*/*\r\n"
        "Accept-Encoding: identity\r\n"
        "Connection: close\r\n\r\n"
    ).encode("latin-1", "replace")

    t0 = time.time()
    writer = None
    try:
        reader, writer = await _establish_with_timeout(ob,host,port,connect_timeout)

        incoming = outgoing = sslobj = None
        if target.get("scheme") == "https":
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
                raise ConnectionError("上游关闭了连接")
            incoming.write(data)

        async def send(data):
            if sslobj is None:
                writer.write(data)
                await writer.drain()
                return
            try:
                sslobj.write(data)
            except ssl.SSLWantWriteError:
                await flush_out()
                sslobj.write(data)
            await flush_out()

        async def recv(n):
            if sslobj is None:
                return await asyncio.wait_for(reader.read(n), left())
            while True:
                try:
                    return sslobj.read(n)
                except ssl.SSLWantReadError:
                    await feed_in()
                except ssl.SSLWantWriteError:
                    await flush_out()

        if sslobj is not None:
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

        await send(request)

        head = b""
        while b"\r\n\r\n" not in head and len(head) < 65536:
            chunk = await recv(4096)
            if not chunk:
                break
            head += chunk
        status = _parse_http_status(head)
        latency_ms = int((time.time() - t0) * 1000)

        received = len(head.split(b"\r\n\r\n", 1)[1]) if b"\r\n\r\n" in head else 0
        body0 = time.time()
        while received < max_bytes:
            try:
                chunk = await recv(65536)
            except (asyncio.TimeoutError, ConnectionError):
                break
            if not chunk:
                break
            received += len(chunk)
        seconds = round(max(0.001, time.time() - body0), 2)
        kbps = round(received / 1024.0 / max(seconds, 0.001), 1)
        ok = 200 <= status < 400 and received > 0
        return {
            "ok": ok,
            "status": status,
            "latency_ms": latency_ms,
            "bytes": received,
            "seconds": seconds,
            "kbps": kbps,
            "error": "" if ok else f"HTTP {status}，没有收到有效内容",
        }
    except asyncio.TimeoutError:
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                "error": "超时：节点在限定时间内没有返回数据"}
    except Exception as e:
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                "error": describe_test_error(ob, e)}
    finally:
        if writer:
            try:
                writer.close()
            except Exception:
                pass


def speed_target_lines():
    raw = C.get("test_target") or os.environ.get("TEST_TARGET") or DEFAULT_TEST_TARGET
    return test_target_lines(raw) or [DEFAULT_TEST_TARGET]


async def _test_until_disconnect(reader, operation):
    # 控制台每个连接只处理一个请求；断开即取消测试，释放私有客户端。
    test = asyncio.create_task(operation)
    disconnected = asyncio.create_task(reader.read(1))
    try:
        done, _ = await asyncio.wait((test, disconnected), return_when=asyncio.FIRST_COMPLETED)
        return test.result() if test in done else None
    finally:
        for task in (test, disconnected):
            task.cancel()
        await asyncio.gather(test, disconnected, return_exceptions=True)


async def speed_test_until_disconnect(reader, names, targets):
    return await _test_until_disconnect(reader,run_speed_test(names,targets))


async def run_speed_test(names, selected_targets=None):
    lines = speed_target_lines()
    if selected_targets is not None:
        if not selected_targets or any(t not in lines for t in selected_targets):
            return {"ok": False, "error": "测试地址已变更，请重新选择", "results": []}
        lines = [line for line in lines if line in selected_targets]
    if len(lines) > MAX_TEST_TARGETS:
        return {"ok": False, "error": f"测试目标最多 {MAX_TEST_TARGETS} 个", "results": []}

    # 只有第一个 HTTP(S) 目标做真实下载测速（算速度），
    # 其余目标只做轻量连通性探测，避免为了测速把每个地址都下载一遍。
    targets_parsed = []
    speed_index = None
    for i, line in enumerate(lines):
        target = parse_target(line)
        if target and speed_index is None and target.get("scheme"):
            speed_index = i
        if target:
            target["target"] = line
        targets_parsed.append((line, target))
    # 仅旧客户端沿用回退下载。显式选择 TCP 时不能额外访问未选地址。
    fallback_speed_target = (speed_test_target()
                             if selected_targets is None and speed_index is None else None)

    sem = asyncio.Semaphore(SPEED_CONCURRENCY)

    async def probe_one(ob, managed, i, line, target):
        if target is None:
            return {
                "target": line,
                "scheme": None,
                "ok": False,
                "latency_ms": 0,
                "status": None,
                "error": "测试目标格式不合法（示例：www.youtube.com:443 或 https://www.youtube.com/）",
            }
        if i == speed_index:
            r = await _speed_probe(ob, target)
            return {
                "target": line,
                "scheme": target.get("scheme"),
                "ok": bool(r.get("ok")),
                "latency_ms": int(r.get("latency_ms") or 0),
                "status": r.get("status"),
                "error": r.get("error") or "",
                "bytes": int(r.get("bytes") or 0),
                "seconds": float(r.get("seconds") or 0),
                "kbps": float(r.get("kbps") or 0),
            }
        r = await _test_one_target(ob, target, managed)
        return {
            "target": line,
            "scheme": target.get("scheme"),
            "ok": bool(r.get("ok")),
            "latency_ms": int(r.get("latency_ms") or 0),
            "status": r.get("http_status"),
            "error": r.get("error") or "",
        }

    async def one(name):
        ob = find_outbound(name)
        if not ob:
            return {"name": name, "ok": False, "error": "节点不存在", "targets": []}
        kind = ob.get("type", "direct")
        managed = kind in ("hysteria", "singbox")
        try:
            async with sem:
                async with _managed_test_scope(ob):
                    targets = await asyncio.gather(
                        *[probe_one(ob, managed, i, line, target)
                          for i, (line, target) in enumerate(targets_parsed)])
                    if fallback_speed_target is not None:
                        speed_res = await _speed_probe(ob, fallback_speed_target)
                    elif speed_index is not None:
                        speed_res = targets[speed_index]
                    else:
                        speed_res = {}
        except Exception as e:
            return {"name": name, "ok": False,
                    "error": describe_test_error(ob, e), "targets": []}

        # 第一个目标就是卡片上直接显示的那条；ok 表示全部目标都通过
        primary = targets[0] if targets else {}
        fail_err = next((t.get("error") for t in targets
                         if not t.get("ok") and t.get("error")), "")
        all_ok = bool(targets) and all(t.get("ok") for t in targets)
        return {
            "name": name,
            "ok": all_ok,
            "latency_ms": int(primary.get("latency_ms") or 0),
            "status": primary.get("status"),
            "scheme": primary.get("scheme"),
            "error": "" if all_ok else (fail_err or "连通性测试失败"),
            "kbps": speed_res.get("kbps") or 0,
            "bytes": speed_res.get("bytes") or 0,
            "seconds": speed_res.get("seconds") or 0,
            "targets": targets,
        }

    results = await asyncio.gather(*[one(n) for n in names])
    record_speed_results(results, at=time.time())
    primary_line = targets_parsed[0][0] if targets_parsed else ""
    return {
        "ok": True,
        "target": primary_line,
        "targets": lines,
        "results": results,
    }


# ------------------------------------------------------------------
# 测速历史 + 默认代理自动切换
# ------------------------------------------------------------------
NODE_STATS = {}


def load_node_stats():
    """加载 data/node_stats.json；文件不存在或损坏时从空历史开始。"""
    global NODE_STATS
    stats = {}
    try:
        with open(NODE_STATS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        NODE_STATS = stats
        return stats
    except Exception as e:
        print(f"[failover] 读取测速历史失败: {e}", flush=True)
        NODE_STATS = stats
        return stats
    NODE_STATS = _parse_node_stats(raw)
    return NODE_STATS


def _parse_node_stats(raw):
    stats = {}
    if isinstance(raw, dict):
        for name, item in raw.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                continue
            try:
                stats[name] = {
                    "last_kbps": float(item.get("last_kbps") or 0),
                    "best_kbps": float(item.get("best_kbps") or 0),
                    "latency_ms": int(item.get("latency_ms") or 0),
                    "last_ok_at": float(item.get("last_ok_at") or 0),
                    "last_fail_at": float(item.get("last_fail_at") or 0),
                    "last_tested_at": float(item.get("last_tested_at") or 0),
                    "last_error": str(item.get("last_error") or "")[:200],
                }
            except (TypeError, ValueError):
                continue
    return stats


def save_node_stats():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = NODE_STATS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(NODE_STATS, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, NODE_STATS_PATH)
    except Exception as e:
        print(f"[failover] 写入测速历史失败: {e}", flush=True)


def _epoch_seconds(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v > 1e12:          # 前端 Date.now() 是毫秒
        v /= 1000.0
    return v


def record_speed_results(results, at=None):
    """把一次测速结果合并进本地历史，供故障切换按速度排序。

    只保留最近一次成功速度和历史最佳速度；旧数据不会覆盖更新的结果。
    """
    now = _epoch_seconds(at) or time.time()
    changed = False
    for item in results or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        stats = NODE_STATS.setdefault(name, {})
        ts = _epoch_seconds(item.get("at")) or now
        stats["last_tested_at"] = max(float(stats.get("last_tested_at") or 0), ts)
        if item.get("ok"):
            try:
                kbps = float(item.get("kbps") or 0)
            except (TypeError, ValueError):
                kbps = 0.0
            if kbps > 0:
                if ts >= float(stats.get("last_ok_at") or 0):
                    stats["last_ok_at"] = ts
                    stats["last_kbps"] = round(kbps, 1)
                    stats["latency_ms"] = int(item.get("latency_ms") or 0)
                stats["best_kbps"] = round(
                    max(float(stats.get("best_kbps") or 0), kbps), 1)
        elif ts >= float(stats.get("last_fail_at") or 0):
            stats["last_fail_at"] = ts
            stats["last_error"] = str(item.get("error") or "")[:200]
        changed = True
    if changed:
        save_node_stats()


def rank_failover_candidates(exclude=None, group=None):
    """按历史测速速度从快到慢排列同分组其他代理节点，没有历史的排后面。

    默认切到故障节点所在分组；传入 group 可显式指定只在该分组内挑选。
    """
    if group is None and exclude:
        exclude_ob = find_outbound(exclude)
        if exclude_ob:
            group = node_group(exclude_ob)
    scored = []
    for index, ob in enumerate(C.get("outbounds", [])):
        name = (ob.get("name") or "").strip()
        if not name or name == exclude or (ob.get("type") or "direct") == "direct" or _failover_blocked(ob):
            continue
        if group is not None and node_group(ob) != group:
            continue
        exceeded, _ = quota_exceeded_for(ob)
        if exceeded:
            continue
        st = NODE_STATS.get(name) or {}
        kbps = float(st.get("last_kbps") or 0) or float(st.get("best_kbps") or 0)
        last_ok = float(st.get("last_ok_at") or 0)
        last_fail = float(st.get("last_fail_at") or 0)
        healthy = 1 if last_ok >= last_fail else 0
        scored.append((kbps, healthy, last_ok, -index, ob))
    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return [item[-1] for item in scored]


def failover_test_target():
    """配置里有显式 HTTPS URL 就用它，否则用内置的 204 健康检查地址。"""
    raw = C.get("test_target") or os.environ.get("TEST_TARGET") or DEFAULT_TEST_TARGET
    for line in test_target_lines(raw) or [DEFAULT_TEST_TARGET]:
        if "://" not in line:
            continue          # 裸 host:443 不代表一定是 HTTPS 站点
        target = parse_target(line)
        if target and target.get("scheme") == "https":
            return target
    return parse_target(FAILOVER_TEST_TARGET)


def _failover_probe_target(host, port):
    """优先用刚才失败的目标复测；IP 或非 HTTP(S) 目标改用公共健康检查 URL。"""
    if port in (80, 443) and host and not _is_ip(host):
        return {"host": host, "port": port,
                "scheme": "https" if port == 443 else "http", "path": "/",
                "target": f"{host}:{port}"}
    return failover_test_target()


async def _quick_probe_outbound(ob, target, timeout=FAILOVER_PROBE_TIMEOUT):
    """对候选节点做一次真实的 HTTP(S) 探测；managed 节点给两次启动机会。"""
    kind = ob.get("type", "direct")
    attempts = 2 if kind in ("hysteria", "singbox") else 1
    last = {"ok": False, "error": "探测失败"}
    try:
        async with _managed_test_scope(ob,lane="route"):
            for i in range(attempts):
                try:
                    res = await asyncio.wait_for(
                        _test_one_target(ob, target, managed=False), timeout)
                except asyncio.TimeoutError:
                    res = {"ok":False,"error":"探测超时","confirmed_failure":not _managed_pool(ob) or _managed_alive(ob)}
                except Exception as e:
                    res = {"ok":False,"error":f"{type(e).__name__}: {e}","confirmed_failure":not isinstance(e,ProbeSetupError) and confirmed_network_error(e)}
                if res.get("ok"):
                    return True, res
                last = res
                if i + 1 < attempts:
                    await asyncio.sleep(0.8)
            return False, last

    except (ProbeSetupError,OSError) as exc:
        return False,{"ok":False,"error":describe_test_error(ob,exc),"confirmed_failure":False}

async def _pick_failover_candidate(candidates, target):
    """按历史速度顺序探测候选，返回第一个连通的节点；都失败返回 None。"""
    for ob in candidates[:FAILOVER_MAX_CANDIDATES]:
        if _failover_blocked(ob):
            continue
        cand = ob.get("name")
        st = NODE_STATS.get(cand) or {}
        speed = float(st.get("last_kbps") or 0)
        hint = f"（历史 {speed:.0f} KB/s）" if speed > 0 else ""
        print(f"[failover] 测试候选 {cand}{hint}"
              f"（{target['host']}:{target['port']}）...", flush=True)
        ok, res = await _quick_probe_outbound(ob, target)
        if _failover_blocked(ob):
            continue
        if ok or res.get("confirmed_failure") is not False:
            _observe_failover(ob,ok)
        if ok:
            return ob
        print(f"[failover] 候选 {cand} 不可用: {res.get('error', '')}", flush=True)
    return None


def _switch_default_proxy(failed_name, cand, target):
    """把默认出口切到 cand；如果用户期间手动改过默认出口或关闭了自动切换则放弃。

    自动切换只允许发生在同一分组内，跨分组一律拒绝。
    """
    if not C.get("auto_failover", True):
        return False
    if C.get("final_outbound") != failed_name:
        return False
    failed_ob = find_outbound(failed_name)
    cand_ob = find_outbound(cand)
    if (failed_ob is not None and cand_ob is not None
            and node_group(failed_ob) != node_group(cand_ob)):
        print(f"[failover] 拒绝跨分组切换：{failed_name}（分组 "
              f"{node_group(failed_ob)}）→ {cand}（分组 {node_group(cand_ob)}）",
              flush=True)
        return False
    if _failover_blocked(cand_ob):
        return False
    C["final_outbound"] = cand
    if failed_ob and _demote_if_due(failed_ob, _failover_record(failed_ob)):
        _persist_observations()
    bump_config_rev()
    _retire_failed_managed(failed_ob)
    try:
        save_config(C)
    except Exception as e:
        print(f"[failover] 切换后写入配置失败: {e}", flush=True)
    FAILOVER_STATE.update({"at_mono": time.monotonic(), "at": time.time(),
                           "ok": True, "from": failed_name, "to": cand})
    print(f"[failover] 默认代理已从 {failed_name} 切换为 {cand}"
          f"（{target['host']}:{target['port']} 连通）", flush=True)
    return True


FAILOVER_TASK = None
FAILOVER_LOCK = asyncio.Lock()
FAILOVER_STATE = {"at_mono": 0.0, "at": 0.0, "ok": False, "from": "", "to": ""}


def schedule_default_proxy_failover(proxy, host, port, error):
    """默认代理连接失败时，在后台按历史速度寻找可替代节点并切换。"""
    global FAILOVER_TASK
    if not C.get("auto_failover", True):
        return
    name = (proxy or {}).get("name")
    if not name or name != C.get("final_outbound"):
        return
    if FAILOVER_TASK is not None and not FAILOVER_TASK.done():
        return
    reason = f"{host}:{port} {type(error).__name__}: {error}"
    print(f"[failover] 默认代理 {name} 连接失败（{reason}），"
          f"开始按测速历史寻找替代节点", flush=True)
    try:
        FAILOVER_TASK = asyncio.create_task(
            _failover_default_proxy(name, host, port, reason))
    except RuntimeError:
        FAILOVER_TASK = None      # 事件循环正在关闭


async def _failover_default_proxy(failed_name, host=None, port=0, reason=""):
    """默认代理失败后的自动切换主体。

    1. 先用同一个目标复测旧默认，恢复则不切换；
    2. 按历史测速速度从快到慢测试候选，第一个能连通的设为新的默认出口；
    3. 切换会写入 config.json 并 bump 配置版本，Web 控制台下一次轮询即可看到。
    """
    global FAILOVER_TASK
    try:
        async with FAILOVER_LOCK:
            if not C.get("auto_failover", True):
                return
            if C.get("final_outbound") != failed_name:
                return
            old = find_outbound(failed_name)
            if not old or (old.get("type") or "direct") == "direct":
                return
            now = time.monotonic()
            interval = FAILOVER_MIN_INTERVAL if FAILOVER_STATE.get("ok") \
                else FAILOVER_RETRY_INTERVAL
            if now - float(FAILOVER_STATE.get("at_mono") or 0) < interval:
                return

            target = _failover_probe_target(host, port)
            ok, result = await _quick_probe_outbound(old,target)
            recorded_failure = not ok and result.get("confirmed_failure") is not False
            if ok or recorded_failure:
                _observe_failover(old, ok)
            if ok:
                FAILOVER_STATE.update({"at_mono": now, "at": time.time(), "ok": True,
                                       "from": failed_name, "to": failed_name})
                print(f"[failover] 默认代理 {failed_name} 复测可用"
                      f"（{target['host']}:{target['port']}），不切换", flush=True)
                return

            candidates = rank_failover_candidates(exclude=failed_name)
            if not candidates:
                FAILOVER_STATE.update({"at_mono": now, "at": time.time(), "ok": False})
                group_no = node_group(old)
                print(f"[failover] 分组 {group_no} 内没有其他代理节点可切换"
                      f"（默认 {failed_name} 不可用）", flush=True)
                add_notification(
                    "warning", "default_unavailable",
                    f"默认代理节点不可用：{failed_name}",
                    f"原因：{reason or '连接失败'}；探测 "
                    f"{target['host']}:{target['port']} 确认该节点不可用，"
                    f"且同分组（{group_caption(group_no)}）内没有其他代理节点可切换。",
                    node=failed_name,
                    dedupe_key=f"default-unavailable:{failed_name}",
                    cooldown=300,
                )
                return

            probe_target = target
            chosen = await _pick_failover_candidate(candidates, probe_target)
            if chosen is None:
                # 失败的目标本身可能不可达：用公共健康检查地址再确认旧默认是否真的挂了
                neutral = failover_test_target()
                same_endpoint = (neutral["host"], neutral["port"]) == \
                                (target["host"], target["port"])
                if not same_endpoint:
                    ok, result = await _quick_probe_outbound(old,neutral)
                    # 同一轮公共目标复核只补记未确认的失败，成功仍清零。
                    if ok or (not recorded_failure and result.get("confirmed_failure") is not False):
                        _observe_failover(old, ok)
                    if ok:
                        FAILOVER_STATE.update({"at_mono": time.monotonic(),
                                               "at": time.time(), "ok": True,
                                               "from": failed_name, "to": failed_name})
                        print(f"[failover] 默认代理 {failed_name} 在公共健康检查地址可用，"
                              f"判定为 {target['host']}:{target['port']} 自身不可达，不切换",
                              flush=True)
                        return
                    print(f"[failover] 旧默认在公共健康检查地址也不可用，"
                          f"改用公共地址测试候选", flush=True)
                    probe_target = neutral
                    chosen = await _pick_failover_candidate(candidates, probe_target)

            if chosen is not None:
                chosen_name = chosen.get("name")
                if _switch_default_proxy(failed_name, chosen_name, probe_target):
                    add_notification(
                        "info", "default_switch",
                        f"默认代理已自动切换：{failed_name} → {chosen_name}",
                        f"原出口连接失败，已通过 {probe_target['host']}:{probe_target['port']} 验证。",
                        node=chosen_name,
                        dedupe_key=f"default-failover-switch:{failed_name}:{chosen_name}",
                        cooldown=120,
                        undo={"type": "default_switch",
                              "before": failed_name, "after": chosen_name},
                    )
                return

            FAILOVER_STATE.update({"at_mono": time.monotonic(),
                                   "at": time.time(), "ok": False})
            print(f"[failover] 所有候选均不可用，保留默认代理 {failed_name}", flush=True)
            add_notification(
                "warning", "default_switch_failed",
                f"默认代理节点不可用，自动切换失败：{failed_name}",
                f"原因：{reason or '连接失败'}；已测试 "
                f"{min(len(candidates), FAILOVER_MAX_CANDIDATES)} 个候选节点均不可用，"
                f"暂时保留 {failed_name}，{int(FAILOVER_RETRY_INTERVAL)} 秒后自动重试。",
                node=failed_name,
                dedupe_key=f"default-switch-failed:{failed_name}",
                cooldown=60,
            )
    except Exception as e:
        print(f"[failover] 自动切换异常: {type(e).__name__}: {e}", flush=True)
    finally:
        FAILOVER_TASK = None


# ------------------------------------------------------------------
# 出站节点流量统计
#   · 每条经过本机代理的连接按实际使用的出站节点累计上传 / 下载字节；
#   · 代理（非 DIRECT）和直连分开累计，页面分别展示；
#   · 全局按 1 分钟一个桶记录最近 2 天的流量速度，供折线图使用；
#   · 节点只保留生命周期累计和最近 5 分钟的采样，用于卡片均速。
# 统计的是代理进程真实转发的字节数，测速连接不经过这里，不会污染统计。
# ------------------------------------------------------------------
TRAFFIC_BUCKET_SECONDS = 60           # 时间序列粒度：1 分钟
TRAFFIC_CHART_SECONDS = 2 * 86400     # 图表最多显示最近 2 天
TRAFFIC_RECENT_SECONDS = 300          # 节点「近期均速」窗口：5 分钟
TRAFFIC_SAMPLE_SECONDS = 5            # 近期均速采样间隔
TRAFFIC_SAVE_INTERVAL = 30            # 有变化时最多 30 秒落盘一次
TRAFFIC_NODE_KEEP_DAYS = 31           # 已删除节点的累计记录保留天数
TRAFFIC_NODE_DAILY_KEEP_DAYS = 62     # 节点每日用量保留天数，覆盖月周期
TRAFFIC_KINDS = ("proxy", "direct")


def _traffic_new_series():
    """全局 1 分钟时间序列：proxy / direct 各一份。"""
    return {
        "rx": 0, "tx": 0,                 # 生命周期累计，用于页面总流量
        "cur_start": 0, "cur_rx": 0, "cur_tx": 0,
        "buckets": [],                    # [[minute_start, rx, tx], ...]
    }


TRAFFIC = {}                          # node name -> 累计 + 最近采样
TRAFFIC_SERIES = {kind: _traffic_new_series() for kind in TRAFFIC_KINDS}
TRAFFIC_DIRTY = False
TRAFFIC_LAST_SAVE = 0.0
TRAFFIC_SINCE = time.time()           # 本次进程开始采样的时间


def _traffic_new_record(now=None):
    now = time.time() if now is None else now
    return {
        "rx": 0, "tx": 0,                 # 生命周期累计下载 / 上传字节
        "kind": "proxy",                  # proxy / direct，节点被删除后仍可归类
        "first_at": 0.0, "last_at": 0.0,  # 第一次 / 最近一次有流量的时间
        "daily": {},                      # "YYYY-MM-DD" -> [rx, tx]，用于周期限额
        "sample_at": now, "sample_rx": 0, "sample_tx": 0,  # 近期均速采样基线
        "samples": deque(),               # [(sample_at, dt, rx, tx), ...]
    }


@lru_cache(maxsize=1)
def _traffic_day(ts):
    """本地时区的 YYYY-MM-DD，用于每日用量和周期限额。"""
    return datetime.date.fromtimestamp(ts).isoformat()


def _traffic_kind_for(name):
    """按当前配置判断节点类型；找不到的节点按代理处理。"""
    try:
        ob = find_outbound(name)
    except Exception:
        ob = None
    return "direct" if ob and (ob.get("type") or "direct") == "direct" else "proxy"


def _traffic_trim_series(rec, now):
    """只保留最近 2 天的分钟桶。"""
    cutoff = int(now - TRAFFIC_CHART_SECONDS)
    if rec["buckets"]:
        rec["buckets"] = [b for b in rec["buckets"] if b[0] >= cutoff]


def load_traffic_stats():
    """读取 data/traffic_stats.json；兼容只有节点累计的旧版文件。"""
    global TRAFFIC, TRAFFIC_SERIES, TRAFFIC_DIRTY, TRAFFIC_SINCE
    now = time.time()
    TRAFFIC_SINCE = now
    try:
        with open(TRAFFIC_STATS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = {}
    except Exception as e:
        print(f"[traffic] 读取流量统计失败: {e}", flush=True)
        raw = {}

    TRAFFIC, TRAFFIC_SERIES = _parse_traffic(raw, now)
    TRAFFIC_DIRTY = False
    return TRAFFIC


def _parse_traffic(raw, now):
    stats = {}
    series = {kind: _traffic_new_series() for kind in TRAFFIC_KINDS}
    raw_series = raw.get("global") if isinstance(raw, dict) else None
    if isinstance(raw_series, dict):
        for kind in TRAFFIC_KINDS:
            item = raw_series.get(kind)
            if not isinstance(item, dict):
                continue
            rec = series[kind]
            rec["rx"] = max(0, int(item.get("rx") or 0))
            rec["tx"] = max(0, int(item.get("tx") or 0))
            buckets = item.get("buckets")
            if isinstance(buckets, list):
                for pair in buckets:
                    if isinstance(pair, (list, tuple)) and len(pair) >= 3:
                        rec["buckets"].append([
                            int(pair[0]),
                            max(0, int(pair[1] or 0)),
                            max(0, int(pair[2] or 0)),
                        ])
                rec["buckets"].sort(key=lambda b: b[0])
            _traffic_trim_series(rec, now)

    nodes = raw.get("nodes") if isinstance(raw, dict) else None
    if isinstance(nodes, dict):
        for name, item in nodes.items():
            if not isinstance(name, str) or not name or not isinstance(item, dict):
                continue
            try:
                rec = _traffic_new_record(now)
                rec["rx"] = max(0, int(item.get("rx") or 0))
                rec["tx"] = max(0, int(item.get("tx") or 0))
                kind = item.get("kind")
                if kind not in TRAFFIC_KINDS:
                    kind = _traffic_kind_for(name)
                rec["kind"] = kind
                rec["first_at"] = max(0.0, float(item.get("first_at") or 0))
                rec["last_at"] = max(0.0, float(item.get("last_at") or 0))
                daily = item.get("daily")
                if isinstance(daily, dict):
                    for day, pair in daily.items():
                        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                            rec["daily"][str(day)] = [
                                max(0, int(pair[0] or 0)),
                                max(0, int(pair[1] or 0)),
                            ]
                # 采样基线从加载时的累计值开始，重启前的瞬时速度不参与近期均速。
                rec["sample_rx"] = rec["rx"]
                rec["sample_tx"] = rec["tx"]
                stats[name] = rec
            except (TypeError, ValueError):
                continue

    # 旧版文件没有 global 段：用节点累计补出代理 / 直连总流量，图表从本次启动重新积累。
    if not isinstance(raw_series, dict):
        for name, rec in stats.items():
            kind = rec["kind"] if rec.get("kind") in TRAFFIC_KINDS else _traffic_kind_for(name)
            series[kind]["rx"] += rec["rx"]
            series[kind]["tx"] += rec["tx"]

    return stats, series


def _traffic_payload():
    payload = {"version": 2, "updated_at": time.time(), "global": {}, "nodes": {}}
    for kind in TRAFFIC_KINDS:
        rec = TRAFFIC_SERIES[kind]
        buckets = [list(b) for b in rec["buckets"]]
        if rec["cur_start"] and (rec["cur_rx"] or rec["cur_tx"]):
            if buckets and buckets[-1][0] == rec["cur_start"]:
                buckets[-1][1] += rec["cur_rx"]
                buckets[-1][2] += rec["cur_tx"]
            else:
                buckets.append([rec["cur_start"], rec["cur_rx"], rec["cur_tx"]])
        payload["global"][kind] = {
            "rx": rec["rx"],
            "tx": rec["tx"],
            "buckets": buckets,
        }
    for name, rec in TRAFFIC.items():
        payload["nodes"][name] = {
            "rx": rec["rx"],
            "tx": rec["tx"],
            "kind": rec.get("kind") or "proxy",
            "first_at": rec["first_at"],
            "last_at": rec["last_at"],
            "daily": rec.get("daily") or {},
        }
    return payload


def save_traffic_stats():
    """原子写入流量统计；当前未完成的分钟桶也一起保存，重启后继续累计。"""
    global TRAFFIC_DIRTY, TRAFFIC_LAST_SAVE
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        payload = _traffic_payload()
        tmp = TRAFFIC_STATS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, TRAFFIC_STATS_PATH)
        TRAFFIC_DIRTY = False
        TRAFFIC_LAST_SAVE = time.time()
    except Exception as e:
        print(f"[traffic] 写入流量统计失败: {e}", flush=True)


def _traffic_finalize_series(rec, now=None):
    """把当前分钟桶并入已完成列表。"""
    if not rec.get("cur_start"):
        return
    if not rec["cur_rx"] and not rec["cur_tx"]:
        rec["cur_start"] = rec["cur_rx"] = rec["cur_tx"] = 0
        return
    if rec["buckets"] and rec["buckets"][-1][0] == rec["cur_start"]:
        rec["buckets"][-1][1] += rec["cur_rx"]
        rec["buckets"][-1][2] += rec["cur_tx"]
    else:
        rec["buckets"].append([rec["cur_start"], rec["cur_rx"], rec["cur_tx"]])
    rec["cur_start"] = rec["cur_rx"] = rec["cur_tx"] = 0
    _traffic_trim_series(rec, time.time() if now is None else now)


def add_traffic(name, direction, count, kind=None, at=None, *, rule_bytes=None):
    """管道每转发一块数据调用一次；direction 为 rx（下载）或 tx（上传）。

    kind 由调用方按当前出站类型传入（proxy / direct），避免每次数据块都查配置。
    """
    global TRAFFIC_DIRTY
    try:
        count = int(count)
    except (TypeError, ValueError):
        return
    name = str(name or "").strip()
    if not name or count <= 0:
        return
    if kind not in TRAFFIC_KINDS:
        kind = _traffic_kind_for(name)
    now = time.time() if at is None else at
    if rule_bytes is not None and kind == "proxy":
        try:
            rule_bytes.add(now, direction, count)
        except Exception:
            # 任何统计异常都不得中断转发。
            pass

    rec = TRAFFIC.get(name)
    if rec is None:
        rec = _traffic_new_record(now)
        TRAFFIC[name] = rec
    rec["kind"] = kind
    if not rec["first_at"]:
        rec["first_at"] = now
    rec["last_at"] = now
    if direction == "tx":
        rec["tx"] += count
    else:
        rec["rx"] += count
    # 按整秒复用本地日期，跨午夜或时钟回拨时重新换算。
    day = _traffic_day(int(now // 1))
    pair = rec["daily"].get(day)
    if pair is None:
        pair = [0, 0]
        rec["daily"][day] = pair
    if direction == "tx":
        pair[1] += count
    else:
        pair[0] += count

    series = TRAFFIC_SERIES.get(kind)
    if series is None:
        series = TRAFFIC_SERIES[kind] = _traffic_new_series()
    if direction == "tx":
        series["tx"] += count
    else:
        series["rx"] += count
    bucket = int(now // TRAFFIC_BUCKET_SECONDS) * TRAFFIC_BUCKET_SECONDS
    if series["cur_start"] != bucket:
        _traffic_finalize_series(series, now)
        series["cur_start"] = bucket
        series["cur_rx"] = series["cur_tx"] = 0
        # 进程重启后文件里可能已经有同一个桶，接上它继续累计，避免重复或丢量。
        if series["buckets"] and series["buckets"][-1][0] == bucket:
            _, series["cur_rx"], series["cur_tx"] = series["buckets"].pop()
    if direction == "tx":
        series["cur_tx"] += count
    else:
        series["cur_rx"] += count
    TRAFFIC_DIRTY = True


def _traffic_recent_bytes(rec, now):
    """最近窗口内的字节数和实际覆盖时长；用于算近期平均速度。"""
    cutoff = now - TRAFFIC_RECENT_SECONDS
    rx = tx = cover = 0.0
    for sample_at, dt, drx, dtx in rec.get("samples") or ():
        if sample_at >= cutoff:
            cover += dt
            rx += drx
            tx += dtx
    live = now - float(rec.get("sample_at") or now)
    if live > 0.2:
        cover += live
        rx += max(0, rec["rx"] - int(rec.get("sample_rx") or 0))
        tx += max(0, rec["tx"] - int(rec.get("sample_tx") or 0))
    return rx, tx, cover


def _traffic_prune_nodes(now):
    """清理已从配置里删除、且超过保留期的节点，避免统计文件无限增长。"""
    if not isinstance(C.get("outbounds"), list):
        return
    known = {ob.get("name") for ob in C.get("outbounds", [])
             if isinstance(ob, dict) and ob.get("name")}
    cutoff = now - TRAFFIC_NODE_KEEP_DAYS * 86400
    for name, rec in list(TRAFFIC.items()):
        if name in known:
            continue
        last_at = float(rec.get("last_at") or 0)
        if not last_at or last_at < cutoff:
            del TRAFFIC[name]


def traffic_tick(now=None):
    """周期采样：完成分钟桶、记录节点近期速度、定期落盘。"""
    global TRAFFIC_DIRTY
    now = time.time() if now is None else now
    bucket = int(now // TRAFFIC_BUCKET_SECONDS) * TRAFFIC_BUCKET_SECONDS
    for rec in TRAFFIC_SERIES.values():
        if rec.get("cur_start") and rec["cur_start"] != bucket:
            _traffic_finalize_series(rec, now)
        else:
            _traffic_trim_series(rec, now)
    cutoff = now - TRAFFIC_RECENT_SECONDS
    day_cutoff = _traffic_day(now - TRAFFIC_NODE_DAILY_KEEP_DAYS * 86400)
    for rec in TRAFFIC.values():
        sample_at = float(rec.get("sample_at") or 0)
        if sample_at > 0:
            dt = now - sample_at
            if dt > 0:
                drx = max(0, rec["rx"] - int(rec.get("sample_rx") or 0))
                dtx = max(0, rec["tx"] - int(rec.get("sample_tx") or 0))
                rec["samples"].append((now, dt, drx, dtx))
        rec["sample_at"] = now
        rec["sample_rx"] = rec["rx"]
        rec["sample_tx"] = rec["tx"]
        while rec["samples"] and rec["samples"][0][0] < cutoff:
            rec["samples"].popleft()
        if rec.get("daily") and min(rec["daily"]) < day_cutoff:
            rec["daily"] = {day: v for day, v in rec["daily"].items()
                            if day >= day_cutoff}
    _traffic_prune_nodes(now)
    if TRAFFIC_DIRTY and now - TRAFFIC_LAST_SAVE >= TRAFFIC_SAVE_INTERVAL:
        save_traffic_stats()


async def traffic_watchdog():
    """每 5 秒采样一次；异常只打印，不影响代理主流程。"""
    while True:
        await asyncio.sleep(TRAFFIC_SAMPLE_SECONDS)
        try:
            traffic_tick()
        except Exception as e:
            print(f"[traffic] 采样失败: {type(e).__name__}: {e}", flush=True)


def traffic_snapshot(now=None):
    """页面 / API 使用的完整快照：代理、直连的总流量、均速和 1 分钟序列。"""
    now = time.time() if now is None else now
    outbounds = {ob.get("name"): ob for ob in C.get("outbounds", [])
                 if isinstance(ob, dict) and ob.get("name")}
    global_cover = min(float(TRAFFIC_RECENT_SECONDS),
                       max(0.0, now - TRAFFIC_SINCE))
    nodes = {}
    recent = {"proxy": [0.0, 0.0], "direct": [0.0, 0.0]}
    for name, rec in TRAFFIC.items():
        rrx, rtx, rcover = _traffic_recent_bytes(rec, now)
        ob = outbounds.get(name)
        if ob is not None:
            kind = "direct" if (ob.get("type") or "direct") == "direct" else "proxy"
        else:
            kind = "direct" if rec.get("kind") == "direct" else "proxy"
        nodes[name] = {
            "type": (ob.get("type") if ob else "") or kind,
            "direct": kind == "direct",
            "total_rx": rec["rx"],
            "total_tx": rec["tx"],
            "recent_rx_bytes": rrx,
            "recent_tx_bytes": rtx,
            "recent_rx_bps": (rrx / rcover) if rcover > 0 else 0.0,
            "recent_tx_bps": (rtx / rcover) if rcover > 0 else 0.0,
            "quota": node_quota_status(ob, now, rec) if ob is not None else None,
            "first_at": rec["first_at"],
            "last_at": rec["last_at"],
            "has_data": bool(rec["rx"] or rec["tx"]),
        }
        # 近期均速只统计当前配置里仍然存在的节点，避免已删除节点影响页面汇总。
        if ob is not None:
            recent[kind][0] += rrx
            recent[kind][1] += rtx

    # 没有任何流量记录的节点也要出现在 API 里，卡片才能显示 0 B 和配额。
    for name, ob in outbounds.items():
        if name in nodes:
            continue
        empty = _traffic_new_record(now)
        direct = is_direct_node(ob)
        nodes[name] = {
            "type": ob.get("type") or "direct",
            "direct": direct,
            "total_rx": 0,
            "total_tx": 0,
            "recent_rx_bytes": 0.0,
            "recent_tx_bytes": 0.0,
            "recent_rx_bps": 0.0,
            "recent_tx_bps": 0.0,
            "quota": node_quota_status(ob, now, empty),
            "first_at": 0.0,
            "last_at": 0.0,
            "has_data": False,
        }

    charts = {}
    cutoff = now - TRAFFIC_CHART_SECONDS
    for kind in TRAFFIC_KINDS:
        rec = TRAFFIC_SERIES.get(kind) or _traffic_new_series()
        points = {}
        for start, brx, btx in rec["buckets"]:
            # 只返回已经走完的分钟；当前这一分钟还在累计，留给卡片「近期均速」。
            if start < cutoff or start + TRAFFIC_BUCKET_SECONDS > now:
                continue
            points[start] = [brx, btx]
        charts[kind] = points
    times = sorted(set(charts["proxy"]) | set(charts["direct"]))
    series = []
    for start in times:
        p = charts["proxy"].get(start, [0, 0])
        d = charts["direct"].get(start, [0, 0])
        series.append([
            start,
            p[0] / float(TRAFFIC_BUCKET_SECONDS),
            p[1] / float(TRAFFIC_BUCKET_SECONDS),
            d[0] / float(TRAFFIC_BUCKET_SECONDS),
            d[1] / float(TRAFFIC_BUCKET_SECONDS),
        ])

    proxy = TRAFFIC_SERIES.get("proxy") or _traffic_new_series()
    direct = TRAFFIC_SERIES.get("direct") or _traffic_new_series()
    return {
        "ok": True,
        "now": now,
        "chart_seconds": TRAFFIC_CHART_SECONDS,
        "bucket_seconds": TRAFFIC_BUCKET_SECONDS,
        "recent_seconds": TRAFFIC_RECENT_SECONDS,
        "proxy": {
            "total_rx": proxy["rx"],
            "total_tx": proxy["tx"],
            "total": proxy["rx"] + proxy["tx"],
            "recent_rx_bps": (recent["proxy"][0] / global_cover) if global_cover > 0 else 0.0,
            "recent_tx_bps": (recent["proxy"][1] / global_cover) if global_cover > 0 else 0.0,
        },
        "direct": {
            "total_rx": direct["rx"],
            "total_tx": direct["tx"],
            "total": direct["rx"] + direct["tx"],
            "recent_rx_bps": (recent["direct"][0] / global_cover) if global_cover > 0 else 0.0,
            "recent_tx_bps": (recent["direct"][1] / global_cover) if global_cover > 0 else 0.0,
        },
        "series": series,
        "nodes": nodes,
    }


# ------------------------------------------------------------------
# 节点周期流量上限
# ------------------------------------------------------------------
def _quota_period_start(period, now):
    today = datetime.date.fromtimestamp(now)
    if period == "day":
        return today
    if period == "week":
        return today - datetime.timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    return None


def node_quota_status(ob, now=None, rec=None):
    """返回节点的周期用量 / 上限；直连节点或未设置上限时返回 None。"""
    if not isinstance(ob, dict) or is_direct_node(ob):
        return None
    now = time.time() if now is None else now
    try:
        limit = float(ob.get("quota_mb", -1))
    except (TypeError, ValueError):
        limit = -1.0
    if limit < 0:
        return None
    period = ob.get("quota_period")
    if period not in QUOTA_PERIODS:
        period = DEFAULT_QUOTA_PERIOD
    up = bool(ob.get("quota_up", True))
    down = bool(ob.get("quota_down", True))
    if rec is None:
        rec = TRAFFIC.get(ob.get("name")) or _traffic_new_record(now)
    if period == "forever":
        raw_rx, raw_tx = rec["rx"], rec["tx"]
        period_start = 0.0
    else:
        start_date = _quota_period_start(period, now)
        start_key = start_date.isoformat()
        raw_rx = sum((pair[0] for day, pair in (rec.get("daily") or {}).items()
                      if day >= start_key), 0)
        raw_tx = sum((pair[1] for day, pair in (rec.get("daily") or {}).items()
                      if day >= start_key), 0)
        period_start = datetime.datetime.combine(start_date, datetime.time.min).timestamp()
    used_rx = raw_rx if down else 0
    used_tx = raw_tx if up else 0
    used = used_rx + used_tx
    limit_bytes = limit * 1024.0 * 1024.0
    exceeded = used >= limit_bytes
    percent = (used / limit_bytes * 100.0) if limit_bytes > 0 else (100.0 if exceeded else 0.0)
    return {
        "limit_mb": limit,
        "period": period,
        "quota_up": up,
        "quota_down": down,
        "used_rx": used_rx,
        "used_tx": used_tx,
        "used": used,
        "limit_bytes": limit_bytes,
        "percent": min(100.0, max(0.0, percent)),
        "exceeded": exceeded,
        "period_start": period_start,
    }


def quota_exceeded_for(ob, now=None):
    status = node_quota_status(ob, now)
    return bool(status and status.get("exceeded")), status


# ------------------------------------------------------------------
# 页面通知 / 可选邮件告警
# ------------------------------------------------------------------
MAX_NOTIFICATIONS = 300
NOTIFICATIONS = []
NOTIFY_DEDUPE = {}
NOTIFICATIONS_LOADED = False


def _normalize_notification_undo(raw):
    """校验并裁剪通知里携带的撤回信息。"""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "")
    if kind == "auto_detect":
        changes = []
        for item in raw.get("changes") or []:
            if not isinstance(item, dict):
                continue
            before = item.get("before")
            after = item.get("after")
            if not isinstance(before, dict) or not isinstance(after, dict):
                continue
            changes.append({
                "id": str(item.get("id") or "")[:80],
                "value": str(item.get("value") or "")[:253],
                "before": {k: before[k] for k in AUTO_RULE_UNDO_FIELDS
                           if k in before},
                "after": {k: after[k] for k in AUTO_RULE_UNDO_FIELDS
                          if k in after},
            })
        if not changes:
            return None
        return {"type": "auto_detect", "changes": changes[:MAX_AUTO_RULES]}
    if kind == "default_switch":
        before = str(raw.get("before") or "")[:120]
        after = str(raw.get("after") or "")[:120]
        if not before or not after:
            return None
        return {"type": "default_switch", "before": before, "after": after}
    return None


def load_notifications():
    global NOTIFICATIONS, NOTIFICATIONS_LOADED
    items = []
    try:
        with open(NOTIFICATIONS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        items = _parse_notifications(raw)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[notify] 读取通知失败: {e}", flush=True)
    NOTIFICATIONS = items
    NOTIFICATIONS_LOADED = True
    return NOTIFICATIONS


def _parse_notifications(raw):
    items = []
    if isinstance(raw, list):
        for item in raw[-MAX_NOTIFICATIONS:]:
            if not isinstance(item, dict):
                continue
            items.append({
                "id": str(item.get("id") or ""),
                "at": float(item.get("at") or 0),
                "level": item["level"] if item.get("level") in ("error", "info") else "warning",
                "category": str(item.get("category") or ""),
                "title": str(item.get("title") or "")[:200],
                "message": str(item.get("message") or "")[:2000],
                "node": str(item.get("node") or "")[:120],
                "rule": str(item.get("rule") or "")[:160],
                "read": bool(item.get("read")),
                "email_sent": bool(item.get("email_sent")),
                "email_error": str(item.get("email_error") or "")[:300],
                "undo": _normalize_notification_undo(item.get("undo")),
                "undone": bool(item.get("undone")),
                "undone_at": float(item.get("undone_at") or 0),
                "undo_result": str(item.get("undo_result") or "")[:500],
            })
    return items


def save_notifications():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = NOTIFICATIONS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(NOTIFICATIONS[-MAX_NOTIFICATIONS:], f,
                      ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, NOTIFICATIONS_PATH)
    except Exception as e:
        print(f"[notify] 写入通知失败: {e}", flush=True)


def unread_notification_count():
    return sum(1 for item in NOTIFICATIONS if not item.get("read"))


def _notification_email_settings():
    if not C.get("notify_email_enabled", False):
        return None
    host = str(C.get("smtp_host") or "").strip()
    to = str(C.get("notify_email_to") or "").strip()
    if not host or not to:
        return None
    try:
        port = int(C.get("smtp_port") or 587)
    except (TypeError, ValueError):
        port = 587
    return {
        "host": host,
        "port": port,
        "tls": bool(C.get("smtp_tls", True)),
        "user": str(C.get("smtp_user") or "").strip(),
        "password": str(C.get("smtp_password") or ""),
        "from": str(C.get("notify_email_from") or C.get("smtp_user") or "").strip(),
        "to": [x.strip() for x in re.split(r"[,;]", to) if x.strip()],
    }


def _smtp_send_sync(subject, body):
    cfg = _notification_email_settings()
    if not cfg:
        raise RuntimeError("邮件通知未启用或缺少 SMTP 配置")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from"] or "proxy-console@localhost"
    msg["To"] = ", ".join(cfg["to"])
    msg.set_content(body)
    if cfg["port"] == 465:
        smtp = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15)
    else:
        smtp = smtplib.SMTP(cfg["host"], cfg["port"], timeout=15)
    try:
        smtp.ehlo()
        if cfg["tls"] and cfg["port"] != 465:
            smtp.starttls()
            smtp.ehlo()
        if cfg["user"]:
            smtp.login(cfg["user"], cfg["password"])
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


async def _send_notification_email(record):
    try:
        subject = f"[Proxy Console] {record.get('level') in ('warning', 'error') and '警告' or '通知'}：{record.get('title')}"
        body = "\n".join([
            f"时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(record.get('at') or time.time()))}",
            f"级别：{record.get('level')}",
            f"类别：{record.get('category')}",
            f"节点：{record.get('node') or '—'}",
            f"规则：{record.get('rule') or '—'}",
            "",
            record.get("message") or "",
        ])
        await asyncio.to_thread(_smtp_send_sync, subject, body)
        record["email_sent"] = True
        record["email_error"] = ""
    except Exception as e:
        record["email_error"] = f"{type(e).__name__}: {e}"[:300]
        print(f"[notify] 邮件发送失败: {e}", flush=True)
    save_notifications()


def add_notification(level, category, title, message, node="", rule="",
                     dedupe_key=None, cooldown=300, undo=None):
    """写入页面通知，并在配置了 SMTP 时异步发邮件。"""
    global NOTIFICATIONS
    now = time.time()
    if dedupe_key:
        last = NOTIFY_DEDUPE.get(dedupe_key)
        if last is not None and now - last < cooldown:
            return None
        NOTIFY_DEDUPE[dedupe_key] = now
    record = {
        "id": f"{int(now * 1000)}-{secrets.token_hex(3)}",
        "at": now,
        "level": level if level in ("error", "info") else "warning",
        "category": str(category or "")[:80],
        "title": str(title or "")[:200],
        "message": str(message or "")[:2000],
        "node": str(node or "")[:120],
        "rule": str(rule or "")[:160],
        "read": False,
        "email_sent": False,
        "email_error": "",
        "undo": _normalize_notification_undo(undo),
        "undone": False,
        "undone_at": 0.0,
        "undo_result": "",
    }
    NOTIFICATIONS.append(record)
    if len(NOTIFICATIONS) > MAX_NOTIFICATIONS:
        NOTIFICATIONS = NOTIFICATIONS[-MAX_NOTIFICATIONS:]
    save_notifications()
    if _notification_email_settings():
        try:
            asyncio.create_task(_send_notification_email(record))
        except RuntimeError:
            pass
    print(f"[notify] {title}：{message}", flush=True)
    return record


async def _undo_auto_detect_changes(undo):
    """撤回一次自动检测对自动规则出口的切换。"""
    changes = undo.get("changes") or []
    restored, skipped = [], []
    already = 0
    async with LEARN_LOCK:
        for change in changes:
            if not isinstance(change, dict):
                continue
            rid = str(change.get("id") or "").strip()
            current = next(
                (r for r in C.get("rules", [])
                 if isinstance(r, dict) and rid and r.get("id") == rid),
                None)
            if current is None:
                skipped.append(str(change.get("value") or rid or "未知规则"))
                continue
            before = change.get("before")
            after = change.get("after")
            if not isinstance(before, dict) or not isinstance(after, dict):
                continue
            if _auto_rule_undo_matches(current, before):
                already += 1
                continue
            if not _auto_rule_undo_matches(current, after):
                skipped.append(str(current.get("value") or rid or "未知规则"))
                continue
            for key in AUTO_RULE_UNDO_FIELDS:
                if key in before:
                    current[key] = before[key]
                else:
                    current.pop(key, None)
            if (current.get("kind") or "proxy") == "direct":
                mark_auto_direct_verified(current)
            else:
                forget_auto_direct_verified(current)
            restored.append(str(current.get("value") or rid or "未知规则"))
        if restored:
            bump_config_rev()
            try:
                save_config(C)
            except Exception as e:
                print(f"[notify] 撤回自动检测结果写入配置失败: {e}", flush=True)
    return {"changed": len(restored), "skipped": skipped, "already": already}


async def _undo_default_switch_change(undo):
    """撤回一次默认代理自动切换。"""
    before = str(undo.get("before") or "")
    after = str(undo.get("after") or "")
    if not before or not after:
        return {"changed": 0, "skipped": ["缺少原默认出口信息"], "already": 0}
    async with LEARN_LOCK:
        current = str(C.get("final_outbound") or "")
        if current == before:
            return {"changed": 0, "skipped": [], "already": 1}
        if current != after:
            return {"changed": 0,
                    "skipped": [f"默认出口已变为 {current or '空'}"],
                    "already": 0}
        if find_outbound(before) is None:
            return {"changed": 0,
                    "skipped": [f"原默认出口 {before} 已不存在"],
                    "already": 0}
        if node_invalid(find_outbound(before)):
            return {"changed": 0, "skipped": [f"原默认出口 {before} 已失效，请先恢复节点"], "already": 0}
        C["final_outbound"] = before
        _prune_failover_observations()
        bump_config_rev()
        try:
            save_config(C)
        except Exception as e:
            print(f"[notify] 撤回默认代理切换写入配置失败: {e}", flush=True)
    return {"changed": 1, "skipped": [], "already": 0}


async def undo_notification(notification_id):
    """撤回某条通知对应的变更操作。"""
    nid = str(notification_id or "").strip()
    if not nid:
        return {"ok": False, "error": "缺少通知 id"}
    notice = next((n for n in NOTIFICATIONS
                   if str(n.get("id") or "") == nid), None)
    if notice is None:
        return {"ok": False, "error": "通知不存在"}
    if notice.get("undone"):
        return {"ok": False, "error": "该变更已经撤回"}
    undo = notice.get("undo")
    if not isinstance(undo, dict):
        return {"ok": False, "error": "该通知没有可撤回的变更"}
    kind = str(undo.get("type") or "")
    if kind == "auto_detect":
        result = await _undo_auto_detect_changes(undo)
    elif kind == "default_switch":
        result = await _undo_default_switch_change(undo)
    else:
        return {"ok": False, "error": "不支持的撤回类型"}
    changed = int(result.get("changed") or 0)
    skipped = [str(x) for x in (result.get("skipped") or [])]
    if changed == 0 and skipped:
        msg = "无法撤回：" + "、".join(skipped[:3])
        if len(skipped) > 3:
            msg += f" 等 {len(skipped)} 条"
        notice["undo_result"] = msg[:500]
        save_notifications()
        return {"ok": False, "error": msg, "message": msg}
    if changed:
        msg = f"已撤回 {changed} 条变更"
        if skipped:
            msg += f"，跳过 {len(skipped)} 条（" + "、".join(skipped[:3])
            if len(skipped) > 3:
                msg += f" 等 {len(skipped)} 条"
            msg += "）"
    elif result.get("already"):
        msg = "无需撤回：当前已是原状态"
    else:
        msg = "已撤回变更"
    notice["undone"] = True
    notice["undone_at"] = time.time()
    notice["undo_result"] = msg[:500]
    save_notifications()
    print(f"[notify] 已撤回通知「{notice.get('title') or nid}」：{msg}",
          flush=True)
    return {"ok": True, "message": msg, "changed": changed,
            "skipped": skipped[:20], "config_rev": CONFIG_REV}


def _public_notification(item):
    rec = dict(item)
    rec.pop("undo", None)
    rec["can_undo"] = bool(item.get("undo")) and not item.get("undone")
    return rec


def notification_payload(limit=100):
    items = sorted(NOTIFICATIONS, key=lambda x: x.get("at") or 0, reverse=True)
    return {
        "notifications": [_public_notification(x)
                          for x in items[:max(1, min(int(limit),
                                                     MAX_NOTIFICATIONS))]],
        "unread": unread_notification_count(),
    }


def mark_notifications_read(ids=None):
    wanted = {str(x) for x in ids} if isinstance(ids, list) and ids else None
    changed = False
    for item in NOTIFICATIONS:
        if item.get("read"):
            continue
        if wanted is None or item.get("id") in wanted:
            item["read"] = True
            changed = True
    if changed:
        save_notifications()
    return changed


def clear_notifications():
    global NOTIFICATIONS
    if NOTIFICATIONS:
        NOTIFICATIONS = []
        save_notifications()
    return True


async def send_test_email():
    if not C.get("notify_email_enabled", False):
        return False, "请先开启邮件通知"
    if not _notification_email_settings():
        return False, "请填写 SMTP 服务器和收件邮箱"
    try:
        await asyncio.to_thread(
            _smtp_send_sync,
            "[Proxy Console] 测试邮件",
            "这是一封来自 Proxy Console 的测试邮件。收到它说明 SMTP 配置可用。")
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _unique_import_name(base, used):
    name = re.sub(r"\s+", " ", str(base or "")).strip() or "节点"
    if len(name) > 72:
        name = name[:72]
    if name.upper() in (PROXY_ALIAS, DIRECT_ALIAS):
        name += "-1"
    candidate = name
    i = 2
    while candidate.casefold() in used:
        suffix = f" ({i})"
        candidate = name[:max(1, 72 - len(suffix))] + suffix
        i += 1
    return candidate


def _finalize_import_nodes(items, errors):
    current = {}
    used = set()
    for ob in C.get("outbounds", []) or []:
        if not isinstance(ob, dict):
            continue
        name = str(ob.get("name") or "").strip()
        if name:
            used.add(name.casefold())
        current[node_content_fingerprint(ob)] = name
    out = []
    seen = set()
    skipped = 0
    for node, source in items:
        group = node.pop("_import_group", None)
        node.pop("_import_bundle", None)
        content = node_content_fingerprint(node)
        if content in seen:
            skipped += 1
            continue
        seen.add(content)
        duplicate = content in current
        if duplicate:
            # 保留链接里的名字，让用户能看出这次导入的是哪个节点；
            # 真正勾选导入时前端会再做一次同名去重，不会覆盖现有节点。
            parsed_name = str(node.get("name") or "").strip()
            node["name"] = parsed_name or current[content]
        else:
            node["name"] = _unique_import_name(node.get("name"), used)
        used.add(node["name"].casefold())
        row = {"node": node, "duplicate": duplicate, "source": source}
        if group is not None:
            row["source_group"] = group
        out.append(row)
    if skipped:
        errors.append({"line": 0, "source": "",
                       "message": f"已自动跳过 {skipped} 个批次内重复的节点"})
    return out


async def parse_node_import(raw_text, force_subscription=False):
    text = _normalize_import_text(raw_text)
    if not text:
        raise ValueError("请先粘贴分享链接、sing-box JSON 或订阅地址")
    if len(text.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
        raise ValueError("导入内容超过 2MB，请分成多次导入")
    if force_subscription and not re.match(r"(?i)^https?://", text):
        raise ValueError("订阅地址必须以 http:// 或 https:// 开头")

    errors = []
    sources = []
    if force_subscription:
        body = await asyncio.to_thread(_fetch_subscription_text, text)
        sources.append((_subscription_label(text), body))
    elif text.lstrip().startswith(("{", "[")):
        # JSON strings (including group labels) are data, not subscription URLs.
        sources.append(("粘贴内容", text))
    else:
        subs = []
        for m in IMPORT_LINK_RE.finditer(text):
            link = _clean_import_link(m.group(0))
            if _import_source_is_subscription(link):
                subs.append((link, m.start(), m.end()))
        if subs:
            pieces, last = [], 0
            for link, start, end in subs:
                pieces.append(text[last:start])
                last = end
            pieces.append(text[last:])
            remaining = "\n".join(pieces).strip()
            if remaining:
                sources.append(("粘贴内容", remaining))
            for link, _start, _end in subs:
                try:
                    body = await asyncio.to_thread(_fetch_subscription_text, link)
                except Exception as e:
                    errors.append({"line": 1, "source": _subscription_label(link),
                                   "message": str(e)})
                else:
                    sources.append((_subscription_label(link), body))
        else:
            sources.append(("粘贴内容", text))

    items = []
    for source, raw in sources:
        items.extend(_parse_import_source(source, raw, errors))
    if not items and not errors:
        errors.append({"line": 0, "source": "", "message": "没有识别到可导入的节点"})
    limit = MAX_BUNDLE_NODES if items and all(n.get("_import_bundle") for n, _ in items) else MAX_IMPORT_NODES
    if len(items) > limit:
        errors.append({"line": 0, "source": "",
                       "message": f"一次最多导入 {limit} 个节点，多出的部分已忽略"})
        items = items[:limit]
    nodes = _finalize_import_nodes(items, errors)
    return {
        "nodes": nodes,
        "errors": errors,
        "count": len(nodes),
        "duplicates": sum(1 for x in nodes if x.get("duplicate")),
    }


# ------------------------------------------------------------------
# 视频测速：取 YouTube 视频直链，真实下载一段视频流
# ------------------------------------------------------------------
VIDEO_TEST_ID = "aqz-KE-bpKQ"          # Big Buck Bunny，公开可播放
VIDEO_TEST_API_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
VIDEO_TEST_MAX_BYTES = 4 * 1024 * 1024  # 每个节点最多拉 4MB 视频流
VIDEO_TEST_TIMEOUT = 15.0
VIDEO_TEST_CONCURRENCY = 1              # 串行，避免同时抢带宽
VIDEO_TEST_CLIENT = {
    "clientName": "IOS",
    "clientVersion": "20.10.4",
    "deviceMake": "Apple",
    "deviceModel": "iPhone16,2",
    "osName": "iPhone",
    "osVersion": "18.3.2.22D82",
    "hl": "en",
    "gl": "US",
}


class _TunnelConn:
    """在已建立的代理隧道上做 HTTP(S) 请求的轻量封装（手动 TLS）。"""

    def __init__(self, reader, writer, sslobj=None, incoming=None, outgoing=None):
        self.reader = reader
        self.writer = writer
        self.sslobj = sslobj
        self.incoming = incoming
        self.outgoing = outgoing
        self.deadline = None

    def set_deadline(self, seconds):
        self.deadline = asyncio.get_running_loop().time() + seconds

    def _left(self):
        if self.deadline is None:
            return 30.0
        return max(0.1, self.deadline - asyncio.get_running_loop().time())

    async def _flush(self):
        data = self.outgoing.read()
        if data:
            self.writer.write(data)
            await self.writer.drain()

    async def _feed(self):
        """从隧道读一段喂给 TLS；返回 False 表示上游正常关闭（EOF）。"""
        data = await asyncio.wait_for(self.reader.read(65536), self._left())
        if not data:
            return False
        self.incoming.write(data)
        return True

    async def handshake(self):
        while True:
            try:
                self.sslobj.do_handshake()
                break
            except ssl.SSLWantReadError:
                await self._flush()
                if not await self._feed():
                    raise ConnectionError("TLS 握手时上游关闭了连接")
            except ssl.SSLWantWriteError:
                await self._flush()
        await self._flush()

    async def write(self, data):
        if self.sslobj is None:
            self.writer.write(data)
            await self.writer.drain()
            return
        try:
            self.sslobj.write(data)
        except ssl.SSLWantWriteError:
            await self._flush()
            self.sslobj.write(data)
        await self._flush()

    async def read(self, n=65536):
        if self.sslobj is None:
            return await asyncio.wait_for(self.reader.read(n), self._left())
        while True:
            try:
                return self.sslobj.read(n)
            except ssl.SSLWantReadError:
                if not await self._feed():
                    # 上游正常关闭：把 TLS 里剩余的数据读完，之后返回空表示结束
                    try:
                        return self.sslobj.read(n)
                    except ssl.SSLWantReadError:
                        return b""
            except ssl.SSLWantWriteError:
                await self._flush()

    async def read_headers(self, limit=65536):
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < limit:
            chunk = await self.read(4096)
            if not chunk:
                break
            buf += chunk
        if b"\r\n\r\n" not in buf:
            raise ConnectionError("未收到完整的 HTTP 响应头")
        head, _, body = buf.partition(b"\r\n\r\n")
        return head, body

    async def close(self):
        try:
            self.writer.close()
        except Exception:
            pass


async def _open_https_tunnel(ob, host, port, timeout, verify=False):
    reader, writer = await _establish_with_timeout(ob,host,port,timeout)
    try:
        ctx = ssl.create_default_context()
        if verify:
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
        else:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        sslobj = ctx.wrap_bio(
            incoming, outgoing, server_side=False,
            server_hostname=host if verify else (None if _is_ip(host) else host),
        )
        conn = _TunnelConn(reader, writer, sslobj, incoming, outgoing)
        conn.set_deadline(timeout)
        await conn.handshake()
    except BaseException:
        # 握手被重置/超时时把底层连接关掉，避免探测失败后泄漏 socket
        writer.close()
        raise
    return conn


def player_api_request(host):
    body = json.dumps({
        "context": {"client": dict(VIDEO_TEST_CLIENT)},
        "videoId": VIDEO_TEST_ID,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }).encode()
    return (
        ("POST", f"/youtubei/v1/player?key={VIDEO_TEST_API_KEY}&prettyPrint=false"),
        body,
    )


def video_stream_formats(player):
    sd = (player or {}).get("streamingData") or {}
    out = []
    for f in (sd.get("adaptiveFormats") or []) + (sd.get("formats") or []):
        if not f.get("url") or "video" not in (f.get("mimeType") or ""):
            continue
        try:
            f["_height"] = int(f.get("height") or 0)
        except (TypeError, ValueError):
            f["_height"] = 0
        out.append(f)
    return out


def pick_video_format(formats):
    """优先选 720p，其次 480p / 360p，都没有就选码率最低的。"""
    if not formats:
        return None
    for target in (720, 480, 360, 240):
        same = [f for f in formats if f["_height"] == target]
        if same:
            return min(same, key=lambda f: int(f.get("bitrate") or 0))
    return min(formats, key=lambda f: f["_height"] or 9999)


def video_capability(formats, kbps):
    """按实测速度能稳定带动的最高分辨率（留 20% 余量）。"""
    best = 0
    speed_bps = float(kbps) * 1024 * 8 * 0.8
    for f in formats:
        h = f["_height"]
        br = int(f.get("bitrate") or f.get("averageBitrate") or 0)
        if h and br and br <= speed_bps and h > best:
            best = h
    return best


async def _video_probe(ob, timeout=VIDEO_TEST_TIMEOUT):
    """取一个真实视频流并下载 4MB，测首字节和下载速度。"""
    t0 = time.time()
    conn = None
    try:
        conn = await _open_https_tunnel(ob, "www.youtube.com", 443, timeout)
        (method, path), body = player_api_request("www.youtube.com")
        req = (
            f"{method} {path} HTTP/1.1\r\n"
            "Host: www.youtube.com\r\n"
            "User-Agent: com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X)\r\n"
            "Content-Type: application/json\r\n"
            "X-YouTube-Client-Name: 5\r\n"
            f"X-YouTube-Client-Version: {VIDEO_TEST_CLIENT['clientVersion']}\r\n"
            "Accept-Encoding: identity\r\n"
            "Connection: close\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        conn.set_deadline(timeout)
        await conn.write(req)
        head, rest = await conn.read_headers()
        status = _parse_http_status(head)
        if status != 200:
            raise ConnectionError(f"播放器接口返回 HTTP {status}")
        raw = rest
        while True:
            try:
                chunk = await conn.read(65536)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            raw += chunk
            if len(raw) > 4 * 1024 * 1024:
                break
        if b"transfer-encoding: chunked" in head.lower():
            raw = _dechunk(raw)
        player = json.loads(raw.decode("utf-8", "ignore"))
        ps = (player.get("playabilityStatus") or {}).get("status")
        if ps not in (None, "OK"):
            reason = (player.get("playabilityStatus") or {}).get("reason") or ps
            raise ConnectionError(f"YouTube 拒绝播放：{reason[:80]}")
        formats = video_stream_formats(player)
        picked = pick_video_format(formats)
        if not picked:
            raise ConnectionError("没有拿到视频流地址")
        url = picked["url"]
        rest_url = url.split("://", 1)[1]
        host, _, qs = rest_url.partition("/")
        path = "/" + qs

        await conn.close()
        conn = await _open_https_tunnel(ob, host, 443, timeout)
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "User-Agent: Mozilla/5.0\r\n"
            "Accept: */*\r\n"
            "Accept-Encoding: identity\r\n"
            f"Range: bytes=0-{VIDEO_TEST_MAX_BYTES - 1}\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
        conn.set_deadline(timeout)
        t_req = time.time()
        await conn.write(req)
        head, body = await conn.read_headers()
        ttfb = time.time() - t_req
        status = _parse_http_status(head)
        if status not in (200, 206):
            raise ConnectionError(f"视频流返回 HTTP {status}")

        received = len(body)
        t_body = time.time()
        while received < VIDEO_TEST_MAX_BYTES:
            try:
                chunk = await conn.read(65536)
            except (asyncio.TimeoutError, ConnectionError):
                break
            if not chunk:
                break
            received += len(chunk)
        seconds = max(0.001, time.time() - t_body)
        kbps = round(received / 1024.0 / seconds, 1)
        height = picked["_height"]
        bitrate = int(picked.get("bitrate") or picked.get("averageBitrate") or 0)
        cap = video_capability(formats, kbps)
        return {
            "ok": True,
            "status": status,
            "height": height,
            "bitrate_kbps": round(bitrate / 1024, 0) if bitrate else 0,
            "speed_kbps": kbps,
            "bytes": received,
            "seconds": round(seconds, 2),
            "latency_ms": int(ttfb * 1000),
            "capable": cap or 0,
            "error": "",
        }
    except asyncio.TimeoutError:
        return {"ok": False, "error": "超时：取流或下载视频数据超时"}
    except Exception as e:
        return {"ok": False, "error": describe_test_error(ob, e)}
    finally:
        if conn is not None:
            await conn.close()


def _dechunk(data):
    out = b""
    i = 0
    while i < len(data):
        j = data.find(b"\r\n", i)
        if j < 0:
            break
        try:
            n = int(data[i:j].split(b";")[0], 16)
        except ValueError:
            break
        i = j + 2
        if n == 0:
            break
        out += data[i:i + n]
        i += n + 2
    return out


async def run_video_test(names):
    sem = asyncio.Semaphore(VIDEO_TEST_CONCURRENCY)

    async def one(name):
        ob = find_outbound(name)
        if not ob:
            return {"name": name, "ok": False, "error": "节点不存在"}
        kind = ob.get("type", "direct")
        try:
            async with sem:
                async with _managed_test_scope(ob):
                    res = await _video_probe(ob)
        except Exception as e:
            res = {"ok": False, "error": describe_test_error(ob, e)}
        return {"name": name, **res}

    results = await asyncio.gather(*[one(n) for n in names])
    return {"ok": True, "target": f"https://www.youtube.com/watch?v={VIDEO_TEST_ID}", "results": results}


# ------------------------------------------------------------------
# 启动
# ------------------------------------------------------------------
def _bind_addr(host):
    """空主机名在 Windows 上会让 getaddrinfo 失败；Windows 用 None 表示通配地址。"""
    if host:
        return host
    return None if IS_WINDOWS else host


def _setup_stdio():
    """Windows 重定向输出时默认用 GBK，日志里的特殊字符会直接抛异常，这里统一为 UTF-8。"""
    if not IS_WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _install_stop_handler(loop, stop):
    """注册退出信号。

    Windows 的 Proactor 事件循环不支持 loop.add_signal_handler，退回 signal.signal；
    这样 Ctrl+C / 关闭控制台窗口时会先回收 hysteria、sing-box 子进程。
    """
    def set_stop():
        if not stop.done():
            stop.set_result(None)

    def on_signal(signum, frame):
        try:
            loop.call_soon_threadsafe(set_stop)
        except RuntimeError:
            pass

    add_ok = False
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, set_stop)
            add_ok = True
        except (NotImplementedError, AttributeError, RuntimeError):
            pass

    if not add_ok:
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, on_signal)
            except (ValueError, OSError):
                pass


def _install_windows_console_cleanup():
    """Windows 关闭控制台窗口 / 注销时不会发 SIGTERM，这里尽力先回收客户端子进程。

    只接管 CLOSE / LOGOFF / SHUTDOWN；Ctrl+C 仍然交给 Python 的 SIGINT 处理。
    """
    global WIN_CTRL_HANDLER
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        from ctypes import wintypes
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    except Exception:
        return

    def on_ctrl(event):
        if event in (2, 5, 6):
            try:
                stop_hysteria()
                stop_singbox()
                save_traffic_stats()
            except Exception:
                pass
            os._exit(0)
        return False

    try:
        handler = handler_type(on_ctrl)
        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True):
            return
        # 必须持有引用，否则回调对象被回收后窗口关闭时会崩
        WIN_CTRL_HANDLER = handler
    except Exception:
        WIN_CTRL_HANDLER = None


def periodic_status():
    summary = AUTO_RULE_PERIODIC_SUMMARY
    if not summary:
        return None
    return {key: summary.get(key) for key in
            ("at", "checked", "switched", "offline", "next_in", "skipped_reasons")}


async def auto_rule_self_check_task():
    """启动和日常共用一次筛选。快速故障恢复仍由 review_worker 负责。"""
    await asyncio.sleep(3)
    while True:
        delay = AUTO_RULE_PERIODIC_INTERVAL
        try:
            summary = await auto_rule_periodic_self_check(probe=True, notify=True)
            delay = summary["next_in"]
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[selfcheck] 24小时自动规则巡检失败: "
                  f"{type(e).__name__}: {e}", flush=True)
            add_notification(
                "warning", "auto_self_check", "自动规则巡检失败",
                f"每 24 小时自动规则巡检出现错误：{type(e).__name__}: {e}；"
                "本轮未完成，将在下个周期重试。",
            )
        await asyncio.sleep(delay)


async def rule_traffic_writer(stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), RULE_BYTES_FLUSH_SECONDS)
        except asyncio.TimeoutError:
            await RULE_BYTES.flush()


async def main(prebound_sockets=None):
    """Start the service; native macOS may hand in pre-reserved loopback sockets.

    Reserving all three listeners before load_config on macOS prevents a
    competing Docker instance from binding the same host ports during startup.
    The Docker/Windows/default path below retains original bind semantics.
    """
    global C, _MANAGED_TEST_ENDING
    _MANAGED_TEST_ENDING=False
    C = load_config()
    RULE_BYTES.load()
    RULE_BYTES.sync_rules(C.get("rules", []))
    load_node_stats()
    load_traffic_stats()
    load_notifications()
    _migrate_legacy_health()
    _prune_failover_observations()
    wh, wp = parse_listen(C["web_listen"])
    ph, pp = parse_listen(C["proxy_listen"])

    web_srv = proxy_srv = forced_srv = None
    try:
        if prebound_sockets is not None:
            expected = {"web": wp, "proxy": pp, "forced": parse_listen(FORCE_LISTEN)[1]}
            if (set(prebound_sockets) != set(expected)
                    or any(sock.getsockname() != ("127.0.0.1", expected[k])
                           for k, sock in prebound_sockets.items())):
                raise OSError("原生回环监听与当前配置端口不一致")
            web_srv = await asyncio.start_server(handle_web, sock=prebound_sockets["web"])
            proxy_srv = await asyncio.start_server(handle_proxy, sock=prebound_sockets["proxy"])
            forced_srv = await asyncio.start_server(handle_forced_proxy, sock=prebound_sockets["forced"])
            print(f"[main] 强制代理 {FORCE_LISTEN}（原生回环）", flush=True)
        else:
            web_srv   = await asyncio.start_server(handle_web,   _bind_addr(wh), wp)
            proxy_srv = await asyncio.start_server(handle_proxy, _bind_addr(ph), pp)
            if FORCE_LISTEN:
                try:
                    fh, fp = parse_listen(FORCE_LISTEN)
                    forced_srv = await asyncio.start_server(handle_forced_proxy, _bind_addr(fh), fp)
                    print(f"[main] 强制代理 {FORCE_LISTEN}", flush=True)
                except (ValueError, OSError) as exc:
                    print(f"[main] 强制代理未启动: {exc}", flush=True)
    except OSError as e:
        print(f"[main] 监听失败：{e}", flush=True)
        print(f"[main] 控制台 {C['web_listen']} / 代理 {C['proxy_listen']}，"
              f"端口可能已被占用或被安全软件拦截。", flush=True)
        for srv in (web_srv, proxy_srv):
            if srv is not None:
                srv.close()
                try:
                    await srv.wait_closed()
                except Exception:
                    pass
        stop_hysteria()
        stop_singbox()
        return

    reconcile_hysteria()
    reconcile_singbox()
    watchdog = asyncio.create_task(hysteria_watchdog())
    sb_watchdog = asyncio.create_task(singbox_watchdog())
    traffic_task = asyncio.create_task(traffic_watchdog())
    rule_bytes_stop = asyncio.Event()
    rule_bytes_task = asyncio.create_task(rule_traffic_writer(rule_bytes_stop))
    review_task = asyncio.create_task(review_worker())
    success_flusher = asyncio.create_task(success_counter_flusher())
    selfcheck_task = asyncio.create_task(auto_rule_self_check_task())
    action_task = asyncio.create_task(idle_action_task())
    geo_task = asyncio.create_task(_refresh_node_locations())

    print("=" * 52, flush=True)
    print("  Proxy Console", flush=True)
    print(f"  控制台   http://127.0.0.1:{wp}", flush=True)
    print(f"  代理端口 {C['proxy_listen']}  (HTTP + SOCKS5 混合)", flush=True)
    print("  兜底出口 DIRECT（未命中规则一律直连）", flush=True)
    print(f"  默认代理 {C.get('final_outbound')}"
          f"（自动学习 {'开启' if C.get('auto_learn', True) else '关闭'}："
          f"直连成功记直连规则，失败改走代理）", flush=True)
    print(f"  代理规则跟随默认出口 "
          f"{'开启' if C.get('follow_default_proxy', True) else '关闭'}", flush=True)
    print(f"  默认代理故障自动切换 "
          f"{'开启' if C.get('auto_failover', True) else '关闭'}", flush=True)
    print(f"  自动规则 代理 {auto_rule_count('proxy')} 条 / "
          f"直连 {auto_rule_count('direct')} 条", flush=True)
    print(f"  规则共享 "
          f"{'开启 ' + RULE_SHARE_PATH if C.get('rule_share_enabled') and C.get('rule_share_token') else '关闭'}",
          flush=True)
    print(f"  配置版本 rev={CONFIG_REV}", flush=True)
    print(f"  配置文件 {CONFIG_PATH}", flush=True)
    if IS_WINDOWS:
        print(f"  运行平台 Windows ({os.environ.get('PROCESSOR_ARCHITECTURE', '')})", flush=True)
    if HOST_ALIAS:
        print(f"  回环上游映射 127.0.0.1 -> {HOST_ALIAS}", flush=True)
    hy_count = sum(1 for o in C.get("outbounds", []) if o.get("type") == "hysteria")
    print(f"  hysteria 客户端 {HY_BIN}"
          f"{'' if binary_ready(HY_BIN) else '（未找到，相关节点不可用）'}", flush=True)
    sb_count = sum(1 for o in C.get("outbounds", []) if o.get("type") == "singbox")
    print(f"  sing-box 客户端 {SB_BIN}"
          f"{'' if binary_ready(SB_BIN) else '（未找到，相关节点不可用）'}", flush=True)
    if hy_count:
        print(f"  hysteria 节点 {hy_count} 个（按需启动/空闲回收）", flush=True)
    if sb_count:
        print(f"  sing-box 节点 {sb_count} 个（按需启动/空闲回收）", flush=True)
    if C.get("web_username"):
        print(f"  控制台认证 已启用 ({C['web_username']})", flush=True)
    print("=" * 52, flush=True)

    loop = asyncio.get_running_loop()
    stop = loop.create_future()
    _install_stop_handler(loop, stop)

    try:
        await stop
    finally:
        print("\n[main] 正在关闭…", flush=True)
        _MANAGED_TEST_ENDING=True
        watchdog.cancel()
        sb_watchdog.cancel()
        traffic_task.cancel()
        rule_bytes_stop.set()
        selfcheck_task.cancel()
        action_task.cancel()
        checks = list(_ZERO_RX_TASKS.values())
        for check in checks:
            check.cancel()
        await asyncio.gather(action_task, *checks, return_exceptions=True)
        review_task.cancel()
        success_flusher.cancel()
        for task in list(_probe_tasks.values()) + list(_direct_checks.values()):
            task.cancel()
        geo_task.cancel()
        if AUTO_DETECT_TASK is not None:
            AUTO_DETECT_TASK.cancel()
        # 停止接收新消费者并等待既有连接停止转发，再写入最终规则统计。
        if forced_srv:
            forced_srv.close()
        proxy_srv.close()
        web_srv.close()
        await asyncio.sleep(0)
        consumers = list(PROXY_TASKS)
        for task in consumers:
            task.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        if forced_srv:
            await forced_srv.wait_closed()
        await proxy_srv.wait_closed()
        await rule_bytes_task
        await RULE_BYTES.flush()
        test_tasks=list(_MANAGED_TEST_TASKS)
        for task in test_tasks:
            task.cancel()
        await asyncio.gather(*test_tasks,return_exceptions=True)
        await asyncio.gather(_HY_POOL.close(),_SB_POOL.close())
        save_traffic_stats()
        if SUCCESS_DIRTY or RULE_TRAFFIC_DIRTY:
            save_counters(DATA_DIR, C["rules"])
        await web_srv.wait_closed()


if __name__ == "__main__":
    _setup_stdio()
    _install_windows_console_cleanup()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
