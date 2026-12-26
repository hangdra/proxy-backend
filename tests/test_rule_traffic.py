"""Isolated loopback forwarding and rule persistence; never uses configured upstreams."""
import asyncio
import copy
import json
import os
from pathlib import Path
import statistics
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
_TEMP = tempfile.TemporaryDirectory(prefix="proxy-rule-traffic-")
os.environ["DATA_DIR"] = _TEMP.name

import main
from rule_traffic import RuleTraffic, RuleBytes, assign_rule_identities, day_number

def rule(id, host, outbound="PROXY", **extra):
    return {"id":id,"type":"domain","value":host,"enabled":True,"outbound":outbound,**extra}

def config(port):
    cfg=copy.deepcopy(main.DEFAULT_CONFIG)
    cfg.update(proxy_listen="127.0.0.1:19092",web_listen="127.0.0.1:19093",
               web_username="",web_password="",bypass_domains=[],final_outbound="px",
               outbounds=[dict(name="DIRECT",type="direct"),dict(name="px",type="http",server="127.0.0.1",port=port)],
               rules=[rule("manual","manual.fixture"),rule("auto","auto.fixture",auto=True,kind="proxy"),
                      rule("direct","127.0.0.1","DIRECT"),rule("auto-direct","fallback.fixture","DIRECT",auto=True,kind="direct")])
    assign_rule_identities(cfg["rules"])
    return cfg

async def local_upstream(reader,writer):
    try:
        # Real local HTTP proxy CONNECT protocol. Echo fixed tunneled data or accept an origin HTTP request.
        head=await reader.readuntil(b"\r\n\r\n")
        assert head.startswith(b"CONNECT ")
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        await writer.drain()
        start=await reader.readexactly(1)
        if start==b"P":
            request=start+await reader.readuntil(b"\r\n\r\n")
            body=await reader.readexactly(3)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nyes")
            local_upstream.requests.append(request+body)
        else:
            request=start+await reader.readexactly(4)
            local_upstream.requests.append(request)
            writer.write(b"response")
        await writer.drain()
    except (ConnectionError,asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()
        await writer.wait_closed()
local_upstream.requests=[]

async def direct_echo(reader,writer):
    try:
        await reader.readexactly(5)
        writer.write(b"response")
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()

async def http_connect(port,host,target_port=443):
    reader,writer=await asyncio.open_connection("127.0.0.1",port)
    writer.write(f"CONNECT {host}:{target_port} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    await writer.drain()
    try:
        head=await reader.readuntil(b"\r\n\r\n")
        assert b"200 " in head, head
        writer.write(b"hello")
        await writer.drain()
        answer=await reader.readexactly(8)
        assert answer==b"response", answer
    finally:
        writer.close()
        await writer.wait_closed()
    await asyncio.sleep(.02)

async def socks_connect(port,host):
    reader,writer=await asyncio.open_connection("127.0.0.1",port)
    try:
        writer.write(b"\x05\x01\x00")
        await writer.drain()
        assert await reader.readexactly(2)==b"\x05\x00"
        h=host.encode()
        writer.write(b"\x05\x01\x00\x03"+bytes([len(h)])+h+struct.pack("!H",443))
        await writer.drain()
        assert (await reader.readexactly(10))[:2]==b"\x05\x00"
        writer.write(b"hello")
        await writer.drain()
        assert await reader.readexactly(8)==b"response"
    finally:
        writer.close()
        await writer.wait_closed()
    await asyncio.sleep(.02)

class RuleTrafficTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="rule-traffic-test-")
        self.stats=RuleTraffic(self.tmp.name,0)
        self.rules=[rule("one","one.fixture")]
        assign_rule_identities(self.rules)
        self.stats.sync_rules(self.rules)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_calendar_window_directions_and_restore(self):
        c=self.stats.bind(self.rules[0])
        day0=86400*(day_number(time.time())-9)-28800
        for i in range(10):
            c.add(day0+i*86400,"rx",10)
            c.add(day0+i*86400,"tx",3)
        self.assertEqual(len(c.days),7)
        self.assertEqual(self.stats.snapshot(self.rules,day0+9*86400)["rules"]["one"],dict(rx=100,tx=30,rx7=70,tx7=21))
        self.assertEqual(c.window(day_number(day0+10*86400)),(60,18))
        await self.stats.flush()
        recovered=RuleTraffic(self.tmp.name)
        recovered.load()
        recovered.sync_rules(self.rules)
        self.assertEqual(recovered.bind(self.rules[0]).total,[100,30])
        self.assertEqual(recovered.bind(self.rules[0]).window(day_number(time.time())),(70,21))
        persisted=json.loads(Path(self.stats.path).read_text())
        self.assertNotIn("one.fixture",json.dumps(persisted))
        # A fresh store with real-day data survives the same date bucket correctly.
        now=time.time()
        recovered.bind(self.rules[0]).add(now,"rx",7)
        await recovered.flush()
        again=RuleTraffic(self.tmp.name);again.load();again.sync_rules(self.rules)
        self.assertEqual(again.snapshot(self.rules)["rules"]["one"],dict(rx=107,tx=30,rx7=77,tx7=21))

    async def test_deleted_rule_uid_never_reused_and_edit_preserves(self):
        r=self.rules[0];old=self.stats.bind(r);old.add(time.time(),"rx",20)
        edited=[{**r,"value":"renamed.fixture","outbound":"DIRECT"}]
        self.assertFalse(assign_rule_identities(edited,self.rules))
        self.stats.sync_rules(edited)
        self.assertIs(self.stats.bind(edited[0]),old)
        self.stats.sync_rules([])
        recreated=[dict(r)]
        assign_rule_identities(recreated,[])
        self.stats.sync_rules(recreated)
        old.add(time.time(),"tx",9)
        self.assertEqual(self.stats.bind(recreated[0]).total,[0,0])
        self.assertNotEqual(recreated[0]["traffic_uid"],r["traffic_uid"])

    async def test_write_failure_retry_and_inflight_delta(self):
        c=self.stats.bind(self.rules[0]);c.add(time.time(),"rx",11)
        writer=self.stats.write
        def fail(payload): raise OSError("isolated fixture")
        with patch.object(self.stats,"write",fail):
            await self.stats.flush()
        self.assertFalse(self.stats.persist_ok)
        # Worker snapshot completed after another data chunk; next flush includes it.
        import threading
        began=threading.Event();allow=threading.Event()
        def held(payload):
            began.set(); assert allow.wait(5); writer(payload)
        with patch.object(self.stats,"write",held):
            task=asyncio.create_task(self.stats.flush())
            await asyncio.to_thread(began.wait,5)
            c.add(time.time(),"rx",12);allow.set();await task
        self.assertTrue(self.stats.persist_ok)
        await self.stats.flush()
        reopened=RuleTraffic(self.tmp.name);reopened.load();reopened.sync_rules(self.rules)
        self.assertEqual(reopened.bind(self.rules[0]).total,[23,0])

    async def test_invalid_history_is_not_overwritten(self):
        p=Path(self.stats.path);p.write_text("broken fixture")
        self.stats.load()
        self.stats.bind(self.rules[0]).add(time.time(),"tx",2)
        await self.stats.flush()
        self.assertEqual(p.read_text(),"broken fixture")
        self.assertFalse(self.stats.snapshot(self.rules)["persist_ok"])

    async def test_real_consumer_forwarding_http_connect_socks_http_direct_and_fallback(self):
        async with await asyncio.start_server(local_upstream,"127.0.0.1",0) as upstream, await asyncio.start_server(direct_echo,"127.0.0.1",0) as direct:
            main.C=config(upstream.sockets[0].getsockname()[1]);main.RULE_BYTES=self.stats
            self.stats.sync_rules(main.C["rules"])
            original=main._connect
            async def connection(node,host,port,*args,**kw):
                if main.is_direct_node(node) and host in ("fallback.fixture","learn.fixture"):
                    raise ConnectionError("fixture direct blocked")
                return await original(node,host,port,*args,**kw)
            async def online(*args,**kw): return True
            with patch.object(main,"_connect",connection),patch.object(main,"direct_internet_ok",online):
                async with await asyncio.start_server(main.handle_proxy,"127.0.0.1",0) as proxy:
                    port=proxy.sockets[0].getsockname()[1]
                    await http_connect(port,"manual.fixture")
                    await socks_connect(port,"auto.fixture")
                    await http_connect(port,"127.0.0.1",direct.sockets[0].getsockname()[1])
                    await http_connect(port,"fallback.fixture",80)
                    await http_connect(port,"learn.fixture",80)
                    r,w=await asyncio.open_connection("127.0.0.1",port)
                    w.write(b"POST http://manual.fixture/x HTTP/1.1\r\nHost: manual.fixture\r\nContent-Length: 3\r\nProxy-Authorization: test\r\n\r\nabc")
                    await w.drain();response=await r.read();w.close();await w.wait_closed()
                    await asyncio.sleep(.02)
                    tx=len(local_upstream.requests[-1]);rx=len(response)
                    self.assertNotIn(b"Proxy-Authorization",local_upstream.requests[-1])
                async with await asyncio.start_server(main.handle_forced_proxy,"127.0.0.1",0) as forced:
                    await http_connect(forced.sockets[0].getsockname()[1],"fallback.fixture")
            by_id=self.stats.snapshot(main.C["rules"])["rules"]
            self.assertEqual(by_id["manual"],dict(rx=8+rx,tx=5+tx,rx7=8+rx,tx7=5+tx))
            self.assertEqual(by_id["auto"],dict(rx=8,tx=5,rx7=8,tx7=5))
            self.assertEqual(by_id["direct"],dict(rx=0,tx=0,rx7=0,tx7=0))
            self.assertEqual(by_id["auto-direct"],dict(rx=16,tx=10,rx7=16,tx7=10))
            learned=next(r for r in main.C["rules"] if r["value"]=="learn.fixture")
            self.assertEqual(by_id[learned["id"]]["tx"],5)
            self.assertEqual(by_id[learned["id"]]["rx"],8)
            await self.stats.flush()


    async def test_graceful_service_stop_flushes_active_tunnel(self):
        import socket
        from contextlib import ExitStack
        async def sticky(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
                await writer.drain()
                await reader.readexactly(5)
                writer.write(b"response")
                await writer.drain()
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
        async def idle(*args,**kwargs):
            await asyncio.Event().wait()
        def free_port():
            with socket.socket() as s:
                s.bind(("127.0.0.1",0))
                return s.getsockname()[1]
        async with await asyncio.start_server(sticky,"127.0.0.1",0) as upstream:
            p=free_port(); web=free_port()
            while p==web: web=free_port()
            cfg=config(upstream.sockets[0].getsockname()[1])
            cfg.update(proxy_listen=f"127.0.0.1:{p}",web_listen=f"127.0.0.1:{web}")
            cfg["rules"]=[rule("manual","manual.fixture")] # legacy identity, startup migration
            directory=Path(self.tmp.name)
            (directory/"config.json").write_text(json.dumps(cfg))
            shutdown=[]
            def register(loop,stop): shutdown.append(stop)
            with ExitStack() as stack:
                for field,value in {"DATA_DIR":str(directory),"CONFIG_PATH":str(directory/"config.json"),
                   "NODE_STATS_PATH":str(directory/"node_stats.json"),"TRAFFIC_STATS_PATH":str(directory/"traffic_stats.json"),
                   "NOTIFICATIONS_PATH":str(directory/"notifications.json"),"RULE_BYTES":RuleTraffic(str(directory)),
                   "FORCE_LISTEN":"","_HEALTH":{}, "_install_stop_handler":register}.items():
                    stack.enter_context(patch.object(main,field,value))
                for name in ("auto_rule_self_check_task","_refresh_node_locations","hysteria_watchdog","singbox_watchdog"):
                    stack.enter_context(patch.object(main,name,idle))
                for name in ("reconcile_hysteria","reconcile_singbox","stop_hysteria","stop_singbox","_migrate_legacy_health"):
                    stack.enter_context(patch.object(main,name,lambda *args,**kwargs:None))
                task=asyncio.create_task(main.main())
                for _ in range(100):
                    if shutdown:break
                    await asyncio.sleep(.01)
                self.assertTrue(shutdown,"service startup")
                reader,writer=await asyncio.open_connection("127.0.0.1",p)
                try:
                    writer.write(b"CONNECT manual.fixture:443 HTTP/1.1\r\nHost: manual.fixture\r\n\r\n")
                    await writer.drain()
                    self.assertIn(b"200",await reader.readuntil(b"\r\n\r\n"))
                    writer.write(b"hello");await writer.drain()
                    self.assertEqual(await reader.readexactly(8),b"response")
                    await asyncio.sleep(.02)
                    shutdown[0].set_result(None)
                    await asyncio.wait_for(task,5)
                finally:
                    writer.close()
                    await writer.wait_closed()
                    if not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
                cfg_saved=json.loads((directory/"config.json").read_text())
                restored=RuleTraffic(str(directory));restored.load();restored.sync_rules(cfg_saved["rules"])
                self.assertEqual(restored.snapshot(cfg_saved["rules"])["rules"]["manual"],dict(rx=8,tx=5,rx7=8,tx7=5))


async def serve():
    async with await asyncio.start_server(local_upstream,"127.0.0.1",0) as upstream:
        main.C=config(upstream.sockets[0].getsockname()[1])
        main.RULE_BYTES=RuleTraffic(_TEMP.name)
        main.RULE_BYTES.sync_rules(main.C["rules"])
        for i,r in enumerate(main.C["rules"]):
            if r["id"]=="direct":continue
            c=main.RULE_BYTES.bind(r);c.add(time.time()-8*86400,"rx",100)
            c.add(time.time(),"rx",200+i);c.add(time.time(),"tx",500+i)
        async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as web, await asyncio.start_server(main.handle_proxy,"127.0.0.1",0) as proxy:
            print("fixture-url=http://127.0.0.1:"+str(web.sockets[0].getsockname()[1])+" proxy="+str(proxy.sockets[0].getsockname()[1]),flush=True)
            await asyncio.to_thread(sys.stdin.readline)

def bench():
    n=150000
    counter=RuleBytes()
    now=time.time()
    def run(active):
        begin=time.perf_counter_ns()
        for _ in range(n):
            main.add_traffic("fixture","rx",65536,"proxy",at=now,rule_bytes=counter if active else None)
        return (time.perf_counter_ns()-begin)/n
    samples=[(run(False),run(True)) for _ in range(5)]
    base=statistics.median(x[0] for x in samples);added=statistics.median(x[1] for x in samples)
    print(json.dumps({"baseline_ns_per_chunk":base,"with_rule_ns_per_chunk":added,"increment_ns":added-base,"extra_cpu_ms_per_GiB":(added-base)*16384/1e6}))

if __name__=="__main__":
    if "--serve" in sys.argv: asyncio.run(serve())
    elif "--bench" in sys.argv: bench()
    else: unittest.main()
