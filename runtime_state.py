"""规则统计快照及近期成功出站记录。"""
import json
import os
import time
from collections import OrderedDict

RUNTIME_FIELDS = ("last_traffic_at", "last_success_at", "success_count", "fail_count",
                  "recent_results", "consecutive_failures", "fault_level", "client_streak",
                  "tls_streak", "client_fail_count", "last_event_at", "event_kind",
                  "last_fail_kind", "last_fail_at", "burst", "next_probe_at", "probe_state",
                  "confirm_at", "review_retries", "last_periodic_check_at",
                  "last_periodic_check_result")


def _identity(rule):
    return (rule.get("id"), rule.get("type"), rule.get("value"), rule.get("created_at") or 0)


def save_counters(directory, rules):
    path = os.path.join(directory, "rule_stats.json")
    records = []
    for rule in rules:
        if not rule.get("auto") and not rule.get("action_group"):
            continue
        counters = {k: rule[k] for k in RUNTIME_FIELDS if k in rule}
        trial = rule.get("direct_trial") or {}
        progress = {k: trial[k] for k in ("token", "attempts", "successes", "limit") if k in trial}
        if counters or progress:
            records.append(dict(identity=_identity(rule), trial=progress, counters=counters))
    os.makedirs(directory, exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".tmp", path)


def restore_counters(directory, rules):
    path = os.path.join(directory, "rule_stats.json")
    try:
        with open(path, encoding="utf-8") as f:
            records = json.load(f)
        lookup = {tuple(item["identity"]): item for item in records}
        for rule in rules:
            if not rule.get("auto") and not rule.get("action_group"):
                continue
            item = lookup.get(_identity(rule), {})
            counters = item.get("counters", {})
            trial = rule.get("direct_trial")
            saved = item.get("trial", {})
            if trial and saved.get("token") and saved["token"] == trial.get("token"):
                for field in ("attempts", "successes", "limit"):
                    if isinstance(saved.get(field), int):
                        trial[field] = saved[field]
            for key in RUNTIME_FIELDS:
                value = counters.get(key)
                if key in ("recent_results", "event_kind", "last_fail_kind", "probe_state",
                           "last_periodic_check_result"):
                    if isinstance(value, str):
                        rule[key] = value
                elif isinstance(value, (int, float)) and value >= (-1 if key == "fault_level" else 0):
                    rule[key] = value
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"[stats] 规则统计读取失败: {exc}", flush=True)


class RecentRoutes:
    """仅在内存中记录成功的连接，不保存完整 URL。"""
    def __init__(self, capacity=2048, ttl=300):
        self.entries = OrderedDict()
        self.capacity = capacity
        self.ttl = ttl

    def record(self, host, node, rule, forced):
        self.entries[host] = (time.monotonic(), {
            "node": node.get("name"), "type": node.get("type", "direct"),
            "source": ("auto" if rule.get("auto") and not rule.get("manual") else "manual")
                      if rule else ("forced" if forced and node.get("type") != "direct" else "default"),
        })
        self.entries.move_to_end(host)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)

    def lookup(self, host):
        if host not in self.entries:
            return None
        timestamp, record = self.entries[host]
        age = time.monotonic() - timestamp
        return dict(record, age_seconds=int(age)) if age < self.ttl else None
