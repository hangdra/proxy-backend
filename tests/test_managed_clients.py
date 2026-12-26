"""Actual private child-process lifecycle with a synthetic SOCKS binary.

No production container, files, nodes, credentials, or Internet traffic used.
The POSIX fixture logs the same authenticated readiness markers as the real
clients and echoes local data; all managed pool and backend paths are real.
"""
import asyncio
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
initial_dir=tempfile.TemporaryDirectory(prefix="managed-tests-data-")
os.environ["DATA_DIR"]=initial_dir.name
import main
from managed_clients import ManagedPool
from health_probe import ProbeSetupError,TargetRefused

FAKE=r'''#!/usr/bin/env python3
import asyncio,json,os,sys,time
from pathlib import Path
cfg=json.load(open(sys.argv[sys.argv.index("-c")+1 if "-c" in sys.argv else sys.argv.index("-config")+1]))
if os.environ.get("PROXY_FIXTURE_PIDS"):
 with open(os.environ["PROXY_FIXTURE_PIDS"],"a") as f: f.write(str(os.getpid())+"\n")
sib="inbounds" in cfg
if sib:
 inbound=cfg["inbounds"][0];p=inbound["listen_port"];u=inbound["users"][0]["username"];pw=inbound["users"][0]["password"]
 delay=cfg["outbounds"][0].get("server_port")==19999
else:
 inbound=cfg["socks5"];p=int(inbound["listen"].rsplit(":",1)[1]);u=inbound["user"];pw=inbound["password"];delay=False

async def serve(r,w):
 try:
  ver,n=await r.readexactly(2)
  methods=await r.readexactly(n)
  w.write(b"\x05\x02" if 2 in methods else b"\x05\xff");await w.drain()
  if 2 not in methods:return
  v,n=await r.readexactly(2)
  user=(await r.readexactly(n)).decode();pn=(await r.readexactly(1))[0];passw=(await r.readexactly(pn)).decode()
  ok=(user,passw)==(u,pw)
  w.write(b"\x01"+bytes([0 if ok else 1]));await w.drain()
  if not ok:return
  _,cmd,_,typ=await r.readexactly(4)
  size={1:4,4:16}.get(typ)
  if typ==3:size=(await r.readexactly(1))[0]
  host=await r.readexactly(size);await r.readexactly(2)
  if host==b"hold.fixture":
   await r.read()
   return
  w.write(bytes([5,1 if host==b"fail.fixture" else 0,0,1,127,0,0,1,0,1]));await w.drain()
  if host==b"fail.fixture":return
  if host==b"http.fixture":
   await r.readuntil(b"\r\n\r\n")
   body=b"fixture HTTP body"*100
   w.write(b"HTTP/1.1 200 OK\r\nContent-Length: "+str(len(body)).encode()+b"\r\nConnection: close\r\n\r\n"+body);await w.drain();return
  while True:
   data=await r.read(4096)
   if not data:break
   w.write(data);await w.drain()
 except (ConnectionError,asyncio.IncompleteReadError):pass
 finally:w.close()

async def main():
 if delay:await asyncio.sleep(1)
 server=await asyncio.start_server(serve,"127.0.0.1",p)
 listen=server.sockets[0].getsockname()[1]
 print(f"inbound/socks[health-in]: tcp server started at 127.0.0.1:{listen}" if sib else "SOCKS5 server up and running",flush=True)
 async with server:await server.serve_forever()
asyncio.run(main())
'''

def node(i,kind="singbox"):
    if kind=="hysteria":
        return dict(name=f"hy-{i}",type="hysteria",server="127.0.0.1",port=10000+i,auth="fixture")
    return dict(name=f"sb-{i}",type="singbox",config=json.dumps(dict(type="socks",version="5",server="127.0.0.1",server_port=10000+i)))

async def closed(w):
    w.close()
    await w.wait_closed()
    await asyncio.sleep(.02)

async def echo(r,w):
    w.write(b"hello")
    await w.drain()
    assert await r.readexactly(5)==b"hello"

@unittest.skipIf(os.name=="nt","POSIX shebang process fixture; production uses native exe paths")
class ManagedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack=self.stack=ExitStack()
        self.addCleanup(stack.close)
        self.directory=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="proxy-managed-fixture-")))
        binary=self.directory/"fake-proxy";binary.write_text(FAKE);binary.chmod(0o700)
        self.pidlog=self.directory/"pids"
        stack.enter_context(patch.dict(os.environ,{"PROXY_FIXTURE_PIDS":str(self.pidlog)}))
        self.clock=0
        self.sb=ManagedPool("singbox",main._managed_context,main._managed_key,idle_seconds=180,restart_interval=10,clock=lambda:self.clock)
        self.hy=ManagedPool("hysteria",main._managed_context,main._managed_key,idle_seconds=180,restart_interval=10,clock=lambda:self.clock)
        self.nodes=[node(i) for i in range(72)]+[node(0,"hysteria")]
        cfg=copy.deepcopy(main.DEFAULT_CONFIG)
        cfg.update(outbounds=[dict(name="DIRECT",type="direct")]+self.nodes,final_outbound="sb-0",rules=[],bypass_domains=[],
                   test_target="manual.fixture:443",web_username="",web_password="")
        for field,val in {"C":cfg,"SB_BIN":str(binary),"HY_BIN":str(binary),"_SB_POOL":self.sb,"_HY_POOL":self.hy,
             "_MANAGED_TEST_ENDING":False,"_MANAGED_TEST_TASKS":set(),"_HEALTH":{},"_HEALTH_ID_CACHE":{}}.items():
            stack.enter_context(patch.object(main,field,val,create=True))
        stack.enter_context(patch.object(main,"save_config",lambda *args:None))
        main.reconcile_singbox();main.reconcile_hysteria()

    async def asyncTearDown(self):
        await asyncio.gather(self.sb.close(),self.hy.close())
        self.assert_no_processes()

    def pids(self):
        return [int(s) for s in self.pidlog.read_text().splitlines()] if self.pidlog.exists() else []

    def assert_no_processes(self,except_pids=()):
        for pid in set(self.pids())-set(except_pids):
            try:os.kill(pid,0)
            except ProcessLookupError:continue
            self.fail(f"fixture process remained: {pid}")

    async def settle(self,pool):
        await asyncio.sleep(.03)
        if pool.close_tasks:await asyncio.gather(*list(pool.close_tasks))

    async def test_72_configured_zero_started_and_concurrent_reuse_idle_ttl(self):
        self.assertEqual(self.sb.snapshot()["configured"],72)
        self.assertEqual(self.sb.snapshot()["running"],0)
        self.assertEqual(self.pids(),[])
        first=time.perf_counter()
        (a,b),(c,d)=await asyncio.gather(main.establish(self.nodes[0],"echo.fixture",443), main.establish(self.nodes[0],"echo.fixture",443))
        cold=(time.perf_counter()-first)*1000
        self.assertEqual(self.sb.snapshot()["running"],1)
        self.assertEqual(self.sb.snapshot()["leases"],2)
        self.assertEqual(len(self.pids()),1)
        await echo(a,b);await echo(c,d)
        t=time.perf_counter();r,w=await main.establish(self.nodes[0],"echo.fixture",443);warm=(time.perf_counter()-t)*1000
        await closed(w)
        self.clock=1000;await self.sb.maintain()
        self.assertEqual(self.sb.snapshot()["running"],1)
        await echo(a,b);await closed(b);await closed(d)
        self.clock+=179;await self.sb.maintain();self.assertEqual(self.sb.snapshot()["running"],1)
        self.clock+=1;await self.sb.maintain();await self.settle(self.sb)
        self.assertEqual(self.sb.snapshot()["running"],0);self.assert_no_processes()
        print(f"controlled subprocess: cold concurrent two CONNECT {cold:.1f} ms; warm authenticated CONNECT {warm:.1f} ms")

    async def test_generation_edit_keeps_old_active_and_distinct_new_listener(self):
        old=self.nodes[0]
        r,w=await main.establish(old,"echo.fixture",443)
        entry=self.sb.current[old["name"]];old_port=entry.session.port;old_pid=entry.session.proc.pid
        new={**old,"config":node(99)["config"]};main.C["outbounds"][1]=new;main.reconcile_singbox()
        rr,ww=await main.establish(new,"echo.fixture",443)
        ne=self.sb.current[new["name"]]
        self.assertNotEqual(ne.session.port,old_port)
        self.assertEqual(self.sb.snapshot()["running"],2)
        self.assertEqual(self.sb.snapshot()["retired"],1)
        await echo(r,w);await echo(rr,ww)
        await closed(w);await self.settle(self.sb)
        self.assertEqual(self.sb.snapshot()["running"],1)
        self.assert_no_processes([ne.session.proc.pid])
        await echo(rr,ww);await closed(ww)

    async def test_failed_and_cancelled_first_use_cleanup_and_backoff(self):
        with self.assertRaises(TargetRefused):
            await main.establish(self.nodes[0],"fail.fixture",443)
        await self.settle(self.sb)
        self.assertEqual(self.sb.snapshot()["running"],0);self.assert_no_processes()
        with self.assertRaises(ProbeSetupError):
            await main.establish(self.nodes[0],"echo.fixture",443)
        self.clock+=10
        r,w=await main.establish(self.nodes[0],"echo.fixture",443)
        # Another held connection is cancelled: the unrelated live tunnel stays.
        with self.assertRaises(asyncio.TimeoutError):
            await main._establish_with_timeout(self.nodes[0],"hold.fixture",443,.12)
        await echo(r,w);self.assertEqual(self.sb.snapshot()["running"],1)
        await closed(w);await self.settle(self.sb);self.assert_no_processes()
        slow=node(9999);main.C["outbounds"].append(slow);main.reconcile_singbox()
        task=asyncio.create_task(main.establish(slow,"echo.fixture",443))
        await asyncio.sleep(.15);task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        await self.settle(self.sb);self.assert_no_processes()
        self.assertEqual(self.sb.snapshot()["leases"],0)

    async def test_dynamic_rule_derived_warm_hosts_and_hysteria_listener(self):
        def rule(name,n,**kw):
            return dict(id=f"rule-{n}",type="domain-suffix",value=f"site-{n}.fixture",outbound=name,enabled=True,**kw)
        # All nodes share the default group; only actual selected names count.
        main.C["rules"]=[
            rule("PROXY",0,auto=True,kind="proxy"),
            rule("sb-0",1), rule("sb-1",2), rule("sb-2",3,auto=True,kind="proxy"),
            rule("sb-3",4), rule("sb-4",5,auto=True,kind="proxy"),
            rule("sb-5",6), rule("DIRECT",7,auto=True,kind="direct"),
            dict(rule("sb-6",8),enabled=False), rule("sb-7",9), rule("missing",10),
            rule("hy-0",11),rule("native",12),rule("sb-2",13),
        ]
        native=dict(name="native",type="http",server="fixture",port=9999)
        main.C["outbounds"].append(native)
        main._HEALTH[main._health_id(self.nodes[7])]={"disabled_at":1}
        main.bump_config_rev()
        expected={f"sb-{i}" for i in range(6)}|{"hy-0","native"}
        self.assertEqual(main._effective_proxy_names(),expected)
        self.assertEqual(self.sb.snapshot()["warm_eligible"],6)
        self.assertEqual(self.hy.snapshot()["warm_eligible"],1)
        self.assertEqual(self.pids(),[])
        for ob in self.nodes[:6]:
            r,w=await main.establish(ob,"echo.fixture",443);await echo(r,w);await closed(w);await self.settle(self.sb)
        self.assertEqual(self.sb.snapshot()["idle"],6)
        r,w=await main.establish(self.nodes[-1],"echo.fixture",443)
        self.assertEqual(self.hy.snapshot()["running"],1);await echo(r,w);await closed(w)
        self.assertEqual(self.hy.snapshot()["idle"],1)
        async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as web:
            sr,sw=await asyncio.open_connection("127.0.0.1",web.sockets[0].getsockname()[1])
            sw.write(b"GET /api/status HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n");await sw.drain()
            head,body=(await asyncio.wait_for(sr.read(),5)).split(b"\r\n\r\n",1)
            await closed(sw)
            self.assertIn(b"200 OK",head)
            stats=json.loads(body)["managed_clients"]
            self.assertEqual(stats["rule_proxy_nodes"],8)
            self.assertEqual(stats["singbox"]["warm_eligible"],6)
            self.assertEqual(stats["singbox"]["idle"],6)
            self.assertEqual(stats["hysteria"]["warm_eligible"],1)
        # A transient fallback/explicit use does not add a warm-resident slot.
        r,w=await main.establish(self.nodes[8],"echo.fixture",443)
        self.assertEqual(self.sb.snapshot()["running"],7)
        await echo(r,w);await closed(w);await self.settle(self.sb)
        self.assertEqual(self.sb.snapshot()["running"],6)
        self.assertFalse(self.sb.alive("sb-8"))
        # Enable an invalid selected node's health record only after restoration;
        # it becomes eligible, but not started until an actual request.
        del main._HEALTH[main._health_id(self.nodes[7])]["disabled_at"]
        main.C["rules"][4]["enabled"]=False  # sb-3
        main.C["rules"]=[x for x in main.C["rules"] if x.get("outbound")!="sb-4"]
        main.bump_config_rev();await self.settle(self.sb)
        self.assertEqual(self.sb.snapshot()["running"],4)
        self.assertEqual(self.sb.snapshot()["warm_eligible"],5) # new sb-7 eligible but cold
        self.assertFalse(self.sb.alive("sb-7"))
        self.clock+=181
        await self.hy.maintain();await self.sb.maintain();await self.settle(self.hy);await self.settle(self.sb)
        self.assert_no_processes()

    async def test_active_same_node_and_unreferenced_node_probes_never_kill_real_client(self):
        active=self.nodes[0];cold=self.nodes[9]
        main.C["rules"]=[dict(id="manual",type="domain-suffix",value="echo.fixture",outbound=active["name"],enabled=True)]
        main.bump_config_rev()
        r,w=await main.establish(active,"echo.fixture",443)
        self.addAsyncCleanup(closed,w)
        resident=self.sb.current[active["name"]].session
        pid,port=resident.proc.pid,resident.port
        await echo(r,w)
        def protected():
            self.assertTrue(resident.alive())
            self.assertIs(self.sb.current[active["name"]].session,resident)
            self.assertEqual(resident.proc.pid,pid)
            self.assertEqual(resident.port,port)
            self.assert_no_processes([pid])
        # Real manual TCP target and independent strict health test on SAME
        # live node, including genuinely refused target and an unreferenced node.
        main.C["test_target"]="echo.fixture:9443"
        self.assertTrue((await main.test_outbound(active["name"]))["ok"])
        self.assertGreater(len(self.pids()),1);protected();await echo(r,w)
        health=await main._health_probe(active,["echo.fixture:9443","fail.fixture:9443"])
        self.assertEqual([x["ok"] for x in health["results"]],[True,False])
        protected();await echo(r,w)
        # The cold node is even manually disabled; explicit tests must still
        # be allowed and must not create a production warm instance.
        main._HEALTH[main._health_id(cold)]={"disabled_at":1}
        main.bump_config_rev()
        self.assertTrue((await main.test_outbound(cold["name"]))["ok"])
        self.assertFalse(self.sb.alive(cold["name"]));protected()
        main.C["test_target"]="http://http.fixture/"
        speeds=await main.run_speed_test([active["name"],cold["name"]])
        self.assertEqual([x["ok"] for x in speeds["results"]],[True,True])
        self.assertTrue(all(x["bytes"]>0 for x in speeds["results"]))
        protected();await echo(r,w)
        seen=[]
        async def probe(ob,*args,**kw):
            temp=main._test_session(ob)
            self.assertIsNotNone(temp)
            self.assertNotEqual(temp.proc.pid,pid)
            self.assertNotEqual(temp.port,port)
            seen.append(temp.proc.pid)
            rr,ww=await main.establish(ob,"echo.fixture",443);await echo(rr,ww);await closed(ww)
            if ob["name"]==active["name"]:
                return dict(ok=False,error="controlled failed test",latency_ms=1,bytes=0,seconds=.1,kbps=0)
            return dict(ok=True,status=200,latency_ms=1,bytes=5,seconds=.1,kbps=1)
        # Video provider is intentionally replaced with a local controlled
        # probe; real lifecycle, separate process, sockets and exit are tested.
        with patch.object(main,"_video_probe",probe):
            videos=await main.run_video_test([active["name"],cold["name"]])
        self.assertEqual([x["ok"] for x in videos["results"]],[False,True])
        self.assertEqual(len(set(seen)),2)
        protected();await echo(r,w)
        # While a temporary probe hangs on the active node, prove existing
        # forwarding and a concurrent new production connection still work.
        started=len(self.pids());main.C["test_target"]="hold.fixture:9443"
        test=asyncio.create_task(main.test_outbound(active["name"]))
        for _ in range(150):
            if len(self.pids())>started:break
            await asyncio.sleep(.02)
        self.assertGreater(len(self.pids()),started)
        same_pid=self.sb.current[active["name"]].session.proc.pid
        self.assertEqual(same_pid,pid)
        rr,ww=await asyncio.wait_for(main.establish(active,"echo.fixture",443),1)
        await echo(rr,ww);await closed(ww)
        # Change default and remove the rule while test and live socket exist:
        # only the live last lease keeps old process alive; no pre-start new one.
        main.C["final_outbound"]="sb-1";main.C["rules"]=[]
        main.bump_config_rev()
        self.assertEqual(main._effective_proxy_names(),{"sb-1"})
        self.assertEqual(self.sb.snapshot()["warm_eligible"],1)
        self.assertFalse(self.sb.alive("sb-1"))
        self.clock+=500;await self.sb.maintain();await echo(r,w)
        test.cancel();await asyncio.gather(test,return_exceptions=True)
        protected();await echo(r,w)
        await closed(w);await self.settle(self.sb)
        self.assert_no_processes()
        self.assertEqual(self.sb.snapshot()["running"],0)

    async def test_failover_retire_preserves_old_live_until_last_close(self):
        rule=dict(id="fixed",type="domain-suffix",value="manual.fixture",outbound="sb-2",enabled=True)
        main.C["rules"]=[dict(id="default",type="domain-suffix",value="default.fixture",outbound="PROXY",enabled=True),rule]
        main.bump_config_rev()
        self.assertEqual(main._effective_proxy_names(),{"sb-0","sb-2"})
        r,w=await main.establish(self.nodes[0],"echo.fixture",443)
        r2,w2=await main.establish(self.nodes[2],"echo.fixture",443)
        self.assertTrue(main._switch_default_proxy("sb-0","sb-1",{"host":"fixture","port":443}))
        self.assertTrue(main._save_manual_failover(rule,self.nodes[2],self.nodes[1]))
        self.assertEqual(main._effective_proxy_names(),{"sb-1"})
        self.assertEqual(self.sb.snapshot()["warm_eligible"],1)
        self.assertEqual(self.sb.snapshot()["running"],2)
        self.assertFalse(self.sb.alive("sb-1"))
        await echo(r,w);await echo(r2,w2)
        await closed(w);await closed(w2);await self.settle(self.sb)
        self.assert_no_processes();self.assertEqual(self.sb.snapshot()["running"],0)

    async def test_manual_speed_video_ephemeral_and_browser_disconnect(self):
        seen=[]
        async def probe(ob,*args,**kw):
            # Actual connection through authenticated private fixture, not production pool.
            r,w=await main.establish(ob,"echo.fixture",443)
            seen.append(main._test_session(ob).proc.pid)
            await echo(r,w);await closed(w)
            return dict(ok=True,status=200,latency_ms=1,bytes=5,seconds=.1,kbps=1)
        users=[ob["name"] for ob in self.nodes[:3]]
        with patch.object(main,"_speed_probe",probe),patch.object(main,"_video_probe",probe):
            await asyncio.gather(main.run_speed_test(users),main.run_video_test(users),main.test_outbound(users[0]))
        self.assertTrue(seen)
        self.assertEqual(self.sb.snapshot()["running"],0)
        self.assert_no_processes()
        main.C["test_target"]="hold.fixture:443"
        async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as web:
            port=web.sockets[0].getsockname()[1]
            reader,writer=await asyncio.open_connection("127.0.0.1",port)
            b=json.dumps({"outbound":"sb-0"}).encode()
            prev=len(self.pids())
            writer.write(b"POST /api/test HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: "+str(len(b)).encode()+b"\r\n\r\n"+b)
            await writer.drain()
            for _ in range(100):
                if len(self.pids())>prev:break
                await asyncio.sleep(.02)
            self.assertGreater(len(self.pids()),prev)
            await closed(writer)
            for _ in range(100):
                if not main._MANAGED_TEST_TASKS:break
                await asyncio.sleep(.02)
            self.assertFalse(main._MANAGED_TEST_TASKS)
        self.assertEqual(self.sb.snapshot()["running"],0);self.assert_no_processes()


if __name__=="__main__":
    unittest.main()
