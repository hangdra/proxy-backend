"""Application-level forwarded proxy bytes per rule lifetime, never payload or host data.

Owned by the asyncio event loop. The packet path only mutates two integers and
a bounded date bucket. Disk serialization uses immutable snapshots off-loop.
"""
import json
import math
import os
import re
import time
from secrets import token_hex

SCHEMA = 1
DAY_SECONDS = 86400
DAY_OFFSET = 8 * 3600  # Asia/Shanghai UTC+08:00, independent of host TZ
DAYS = 7
FLUSH_SECONDS = 20
_UID = re.compile(r"[0-9a-f]{32}")


def day_number(at):
    return int((at + DAY_OFFSET) // DAY_SECONDS)


def valid_uid(value):
    return isinstance(value, str) and bool(_UID.fullmatch(value))


def assign_rule_identities(rules, previous=None):
    """Unique durable rule IDs; server owns the separate traffic-lifetime UID.

    Startup keeps existing UIDs. Versioned config PUT keeps a UID only for a
    currently existing ID; a deleted/reimported ID gets a fresh UID. Old
    clients that omit the UID still preserve extant identities.
    """
    by_id = None if previous is None else {
        r.get("id"): r.get("traffic_uid") for r in previous
        if isinstance(r, dict) and isinstance(r.get("id"), str)
    }
    seen_ids, seen_uids = set(), set()
    changed = False
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rid = rule.get("id")
        if not isinstance(rid, str) or not rid.strip() or rid in seen_ids:
            rid = "rule-" + token_hex(16)
        seen_ids.add(rid)
        uid = rule.get("traffic_uid") if by_id is None else by_id.get(rid)
        if not valid_uid(uid) or uid in seen_uids:
            uid = token_hex(16)
        seen_uids.add(uid)
        if rule.get("id") != rid or rule.get("traffic_uid") != uid:
            rule["id"], rule["traffic_uid"] = rid, uid
            changed = True
    return changed


class RuleBytes:
    __slots__ = ("total", "days", "latest_day", "revision")

    def __init__(self, total=None, days=None):
        self.total = total or [0, 0]
        self.days = days or {}
        self.latest_day = max(self.days, default=-1)
        self.revision = 0

    def add(self, at, direction, count):
        idx = 1 if direction == "tx" else 0
        day = day_number(at)
        self.total[idx] += count
        # Clock rollback/advance: keep only the latest seven observed dates.
        if day > self.latest_day:
            self.latest_day = day
            self.days = {k:v for k,v in self.days.items() if k >= day-DAYS+1}
        if day >= self.latest_day-DAYS+1:
            pair = self.days.get(day)
            if pair is None:
                pair = self.days[day] = [0, 0]
            pair[idx] += count
        self.revision += 1

    def window(self, day):
        rx = tx = 0
        for d, p in self.days.items():
            if day-DAYS+1 <= d <= day:
                rx += p[0]
                tx += p[1]
        return rx, tx


class RuleTraffic:
    def __init__(self, directory, now=None):
        self.path = os.path.join(directory, "rule_traffic.json")
        self.started_at = time.time() if now is None else now
        self.counters = {}
        self.active = set()
        self.saved_revisions = {}
        self.writing = False
        self.persist_ok = True
        self.read_ok = True
        self.saved_at = None
        self.error = ""

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("version") != SCHEMA:
                raise ValueError("不支持的流量统计版本")
            started = float(data["started_at"])
            if not math.isfinite(started) or started < 0:
                raise ValueError("统计起始时间无效")
            def pair(v):
                if not isinstance(v, list) or len(v)!=2 or any(type(n) is not int or n < 0 for n in v):
                    raise ValueError("流量计数无效")
                return v
            counters = {}
            for uid, row in data["rules"].items():
                if not valid_uid(uid):
                    raise ValueError("规则统计标识无效")
                days = {int(k):pair(v) for k,v in row["days"].items()}
                if len(days)>DAYS:
                    raise ValueError("日期桶超限")
                totals = pair(row["total"])
                if any(sum(v[i] for v in days.values()) > totals[i] for i in (0,1)):
                    raise ValueError("日期桶超过累计")
                counters[uid] = RuleBytes(totals, days)
            self.counters = counters
            self.saved_revisions = {uid:0 for uid in counters}
            self.started_at = started
            self.saved_at = float(data.get("saved_at", started))
            if not math.isfinite(self.saved_at) or self.saved_at < 0:
                raise ValueError("统计保存时间无效")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            # Do not overwrite a history file whose contents could not be read.
            self.read_ok = self.persist_ok = False
            self.error = "历史统计读取失败，原文件保留"
            print(f"[rule-traffic] 读取失败: {type(exc).__name__}: {exc}", flush=True)

    def sync_rules(self, rules):
        self.active = {r["traffic_uid"] for r in rules
                       if isinstance(r, dict) and valid_uid(r.get("traffic_uid"))}
        # Unlink deleted rule records. Old in-flight pipes keep detached counters.
        for uid in tuple(self.counters):
            if uid not in self.active:
                del self.counters[uid]

    def bind(self, rule):
        uid = (rule or {}).get("traffic_uid")
        if uid not in self.active:
            return None
        counter = self.counters.get(uid)
        if counter is None:
            counter = self.counters[uid] = RuleBytes()
        return counter

    def snapshot(self, rules, at=None):
        now = time.time() if at is None else at
        day = day_number(now)
        rows = {}
        for rule in rules:
            if not isinstance(rule, dict) or not isinstance(rule.get("id"), str):
                continue
            counter = self.counters.get(rule.get("traffic_uid"))
            rx, tx = counter.total if counter else (0, 0)
            rx7, tx7 = counter.window(day) if counter else (0, 0)
            rows[rule["id"]] = dict(rx=rx, tx=tx, rx7=rx7, tx7=tx7)
        return dict(started_at=self.started_at, at=now, saved_at=self.saved_at,
                    window="calendar-7days", utc_offset=DAY_OFFSET, persist_ok=self.persist_ok,
                    read_ok=self.read_ok, error=self.error, rules=rows)

    def prepare(self, at=None):
        if not self.read_ok:
            return None
        revisions = {uid:c.revision for uid,c in self.counters.items()}
        if revisions == self.saved_revisions and self.saved_at is not None:
            return None
        return self.export_data(at), revisions

    def export_data(self, at=None):
        now = time.time() if at is None else at
        day = day_number(now)
        payload = {"version":SCHEMA,"started_at":self.started_at,"saved_at":now,
                   "rules":{uid:{"total":list(c.total),"days":{str(k):list(v) for k,v in c.days.items()
                      if day-DAYS+1 <= k <= day}} for uid,c in self.counters.items()}}
        return payload

    def write(self, payload):
        # Worker thread: only access the detached payload, never live counters.
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",",":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.path + ".tmp", self.path)
        if os.name != "nt":
            fd = os.open(os.path.dirname(self.path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    async def flush(self):
        import asyncio
        pending = self.prepare()
        if pending is None:
            return
        payload, revisions = pending
        self.writing = True
        try:
            await asyncio.to_thread(self.write, payload)
        except Exception as exc:
            self.persist_ok = False
            self.error = "流量统计写盘失败，将自动重试"
            print(f"[rule-traffic] 写入失败: {type(exc).__name__}: {exc}", flush=True)
        else:
            self.saved_revisions = revisions
            self.saved_at = payload["saved_at"]
            self.persist_ok = True
            self.error = ""
        finally:
            self.writing = False
