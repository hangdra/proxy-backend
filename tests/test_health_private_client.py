"""Offline HTTP entry-point tests. Only ephemeral loopback sockets and temporary state."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="health-api-tests-"))
import health_probe
import main


async def http_health(server, data=None):
    r,w = await asyncio.open_connection("127.0.0.1",server.sockets[0].getsockname()[1])
    b = json.dumps(data).encode() if data else b""
    method = "POST" if data else "GET"
    w.write(f"{method} /api/node-health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: {len(b)}\r\n\r\n".encode()+b)
    await w.drain()
    head,body = (await asyncio.wait_for(r.read(),5)).split(b"\r\n\r\n",1)
    w.close()
    await w.wait_closed()
    assert b"200 OK" in head,head
    return json.loads(body)


class LoopbackHealthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        d=stack.enter_context(tempfile.TemporaryDirectory())
        for key,val in {"DATA_DIR":d,"_HEALTH":{},"_HEALTH_PROGRESS":dict(running=False,total=0,done=0,results=[],cancelled=False),
                        "_HEALTH_TASK":None,"_FAILED_OUTBOUNDS":{},"_HEALTH_ID_CACHE":{},"HOST_ALIAS":""}.items():
            stack.enter_context(patch.object(main,key,val))
        self.seen,self.direct,self.methods,self.mode=[],[],[],"deny"
        self.entered=asyncio.Event()
        self.release=asyncio.Event()
        async def trap(r,w):
            self.direct.append(True)
            w.close()
        self.upstream=await asyncio.start_server(self.socks,"127.0.0.1",0)
        self.trap=await asyncio.start_server(trap,"127.0.0.1",0)
        self.web=await asyncio.start_server(main.handle_web,"127.0.0.1",0)
        for server in (self.web,self.trap,self.upstream):
            self.addAsyncCleanup(self.close_server,server)
        a=self.upstream.sockets[0].getsockname()[1]
        b=self.trap.sockets[0].getsockname()[1]
        self.node=dict(name="fixture",type="singbox",config=json.dumps(dict(type="socks",version="5",server="127.0.0.1",server_port=a)))
        self.lines=[f"http://127.0.0.1:{b}/{i}" for i in range(5)]
        stack.enter_context(patch.object(main,"C",dict(outbounds=[self.node],final_outbound="",rules=[],test_target=self.lines)))
        # Approximate the reported situation: production pool points at a port already occupied
        # by an unrelated local process. The health check must never touch this listener.
        stack.enter_context(patch.object(main,"SB_LOCAL",{"fixture":b}))
        stack.enter_context(patch.object(main,"SB_BASE_PORT",b))
        stack.enter_context(patch.object(main,"reconcile_singbox",side_effect=AssertionError("production pool used")))
        self.net=stack.enter_context(patch.object(main,"direct_internet_ok",new=AsyncMock(return_value=True)))
        self.id=main._health_id(self.node)
        main._health_observe(self.node,False)

    async def asyncTearDown(self):
        self.release.set()
        if main._HEALTH_TASK and not main._HEALTH_TASK.done():
            main._HEALTH_TASK.cancel()
            await asyncio.gather(main._HEALTH_TASK,return_exceptions=True)

    async def close_server(self,sv):
        sv.close()
        await sv.wait_closed()

    async def socks(self,r,w):
        try:
            version,methods=await r.readexactly(2)
            await r.readexactly(methods)
            w.write(b"\x05\x00"); await w.drain()
            header=await r.readexactly(4)
            size={1:4,4:16}.get(header[3])
            if header[3]==3:
                size=(await r.readexactly(1))[0]
            addr,port=await r.readexactly(size),int.from_bytes(await r.readexactly(2),"big")
            self.seen.append((addr,port))
            self.entered.set()
            if self.mode=="hold":
                await self.release.wait()
                return
            w.write(bytes((5,1 if self.mode=="deny" else 0,0,1,127,0,0,1,0,1)))
            await w.drain()
            if self.mode!="deny":
                req=await r.readuntil(b"\r\n\r\n")
                self.methods.append(req.split(b"\r\n")[0])
                code=200 if self.mode=="mixed" and b" /4 " in req.split(b"\r\n")[0] else 401
                w.write(f"HTTP/1.1 {code} Test\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()

    async def job(self):
        await http_health(self.web,dict(action="test",ids=[self.id]))
        await asyncio.wait_for(main._HEALTH_TASK,20)
        return (await http_health(self.web))["task"]["results"][0]

    @unittest.skipUnless(main.binary_ready(main.SB_BIN),"sing-box not installed")
    async def test_busy_port_actual_binary_retries_then_true_all_fail(self):
        original=main._private_health_config
        ports=[]
        def force_one_collision(ob,port,user,pw):
            cfg=original(ob,port,user,pw)
            ports.append(port)
            if len(ports)==1:
                cfg["inbounds"][0]["listen_port"]=self.trap.sockets[0].getsockname()[1]
            return cfg
        with patch.object(main,"_private_health_config",side_effect=force_one_collision):
            row=await self.job()
        self.assertEqual(ports,[0,0])
        self.assertEqual(row["tester"]["start_attempts"],2)
        self.assertEqual((row["status"],row["attempted_count"]),("invalid",5),row)
        self.assertTrue(all(r["confirmed_failure"] and "code=1" in r["error"] and
                            r.get("http_status") is None for r in row["results"]))
        self.assertEqual(len(self.seen),5)
        self.assertFalse(self.direct)
        self.assertTrue(main.node_invalid(self.node))
        self.net.assert_awaited_once()

    @unittest.skipUnless(main.binary_ready(main.SB_BIN),"sing-box not installed")
    async def test_three_collisions_skip_all_and_keep_unrelated_listener(self):
        p=self.trap.sockets[0].getsockname()[1]
        original=main._private_health_config
        def occupy(ob,port,user,pw):
            cfg=original(ob,port,user,pw)
            cfg["inbounds"][0]["listen_port"]=p
            return cfg
        with patch.object(main,"_private_health_config",side_effect=occupy) as make:
            row=await self.job()
        self.assertEqual(make.call_count,3)
        self.assertEqual((row["status"],row["attempted_count"],row["error_kind"]),("unknown",0,"port_conflict"),row)
        self.assertEqual(len(row["results"]),5)
        self.assertFalse(any(r["attempted"] for r in row["results"]))
        self.assertFalse(self.seen or self.direct or main.node_invalid(self.node))
        r,w=await asyncio.open_connection("127.0.0.1",p)
        w.close(); await w.wait_closed()
        self.net.assert_not_awaited()

    @unittest.skipUnless(main.binary_ready(main.SB_BIN),"sing-box not installed")
    async def test_mixed_real_http_result_keeps_node(self):
        self.mode="mixed"
        row=await self.job()
        self.assertEqual((row["status"],row["attempted_count"]),("healthy",5),row)
        self.assertEqual([r["http_status"] for r in row["results"]],[401,401,401,401,200])
        self.assertTrue(all(m.startswith(b"GET ") for m in self.methods))
        self.assertFalse(self.direct or main.node_invalid(self.node))
        self.net.assert_not_awaited()

    @unittest.skipUnless(main.binary_ready(main.SB_BIN),"sing-box not installed")
    async def test_cancel_terminates_our_client_only(self):
        self.mode="hold"; procs=[]
        fn=health_probe._wait_ready
        async def hook(proc,*args):
            procs.append(proc)
            return await fn(proc,*args)
        with patch.object(health_probe,"_wait_ready",side_effect=hook):
            await http_health(self.web,dict(action="test",ids=[self.id]))
            await asyncio.wait_for(self.entered.wait(),10)
            data=await http_health(self.web,dict(action="cancel"))
            self.assertTrue(data["task"]["cancelled"])
        self.assertEqual(len(procs),1)
        self.assertIsNotNone(procs[0].poll())
        self.assertFalse(main.node_invalid(self.node))
        self.assertFalse(self.direct)

    async def test_explicit_direct_and_bad_config_never_tried(self):
        self.node["config"]='{"type":"direct"}'
        row=await main._health_probe(self.node,self.lines)
        self.assertEqual(row["error_kind"],"config_error")
        self.assertFalse(any(r["attempted"] for r in row["results"]))
        self.assertFalse(self.seen or self.direct)

    async def test_native_socks_and_network_down_not_invalid(self):
        self.net.return_value=False
        self.node.update(type="socks5", server="127.0.0.1", port=self.upstream.sockets[0].getsockname()[1])
        main._HEALTH_ID_CACHE.clear()
        self.id=main._health_id(self.node); main._health_observe(self.node,False)
        row=await self.job()
        self.assertEqual((row["status"],row["error_kind"],row["attempted_count"]),("unknown","local_network",5),row)
        self.assertFalse(self.direct or main.node_invalid(self.node))

    @unittest.skipUnless(main.binary_ready(main.HY_BIN),"hysteria not installed")
    async def test_legacy_hysteria_auth_ready_without_upstream(self):
        ob=dict(name="hy",type="hysteria",server="127.0.0.1",port=1,auth="test",up_mbps=10,down_mbps=10)
        def config(p,u,pw):
            return main._private_health_config(ob,p,u,pw)
        async with health_probe.private_client("hysteria",config,main.HY_BIN,main.popen_kwargs) as session:
            self.assertTrue(session.alive())
            self.assertNotEqual(session.port,self.trap.sockets[0].getsockname()[1])
        self.assertFalse(session.alive())

    @unittest.skipUnless(main.binary_ready(main.SB_BIN),"sing-box not installed")
    async def test_all_http_401_requires_live_node_path(self):
        self.mode="all401"
        row=await self.job()
        self.assertEqual((row["status"],row["attempted_count"]),("invalid",5),row)
        self.assertEqual([r["http_status"] for r in row["results"]],[401]*5)
        self.assertFalse(self.direct)
        self.net.assert_awaited_once()

    async def test_unowned_permissive_proxy_never_receives_target(self):
        # This listener is not the child. It accepts only no-auth, as the old
        # production listener did. None of the target addresses may be sent to it.
        from types import SimpleNamespace
        proc=SimpleNamespace(poll=lambda:None)
        port=self.upstream.sockets[0].getsockname()[1]
        s=health_probe.PrivateSocks(proc,port,"test","unused",1)
        row=await main._health_target(self.node,self.lines[0],main.parse_target(self.lines[0]),s)
        self.assertFalse(row["attempted"] or row["confirmed_failure"] or row["ok"])
        self.assertEqual(row["error_kind"],"identity_error")
        self.assertFalse(self.seen or self.direct)
