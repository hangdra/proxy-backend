"""按配置顺序匹配规则，缓存不包含可变的规则内容。"""
from functools import lru_cache
from ipaddress import ip_network, ip_address
from heapq import merge


@lru_cache(maxsize=4096)
def network(value):
    return ip_network(value, strict=False)


class RouteIndex:
    def __init__(self, rules):
        self.rules = rules
        self.size = len(rules)
        self.by_id = {}
        self.domains = {}
        self.suffixes = {}
        self.other = []
        self.cidrs = []
        for i, rule in enumerate(rules):
            rid = rule.get("id")
            if isinstance(rid, str) and rid:
                self.by_id.setdefault(rid, i)  # 重复 ID 沿用首条匹配
            kind = (rule.get("type") or "").lower()
            value = (rule.get("value") or "").strip().lower().rstrip(".")
            if kind == "domain":
                self.domains.setdefault(value, []).append(i)
            elif kind == "domain-suffix":
                self.suffixes.setdefault(value.lstrip("."), []).append(i)
            elif kind == "ip-cidr":
                self.cidrs.append(i)
            else:
                self.other.append(i)

    def candidates(self, host, include_cidrs=True):
        lists = [self.other, self.domains.get(host, ())]
        if include_cidrs and self.cidrs:
            lists.append(self.cidrs)
        while host:
            if host in self.suffixes:
                lists.append(self.suffixes[host])
            host = host.partition(".")[2]
        for i in merge(*lists):
            yield self.rules[i]


def client_policy(cfg, resolve, is_direct):
    """新版扩展只接受明确的直连指令，按原顺序处理重叠匹配项。"""
    for entry in cfg.get("bypass_domains", []):
        value = entry.strip().lstrip("*.").rstrip(".")
        try:
            ip_address(value)
            value = str(network(value))
        except ValueError:
            pass
        yield {"type": "ip-cidr" if "/" in value else "domain-suffix",
               "value": value, "direct": True}
    for rule in cfg.get("rules", []):
        if not rule.get("enabled", True):
            continue
        ob = resolve(rule.get("outbound"))
        if ob and is_direct(ob) and rule.get("auto") and not rule.get("manual"):
            continue
        yield {"type": rule["type"], "value": rule.get("value", ""),
               "direct": bool(ob and is_direct(ob) and
                              str(rule.get("outbound")).upper() != "PROXY")}
