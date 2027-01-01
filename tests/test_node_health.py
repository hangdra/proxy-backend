import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATA_DIR",tempfile.mkdtemp(prefix="health-test-"))
import main

class TestHealth(unittest.IsolatedAsyncioTestCase):
    async def test_drop_destination(self):
        with patch.object(main, "quota_exceeded_for", return_value=(False, {})), \
             patch.object(main, "_connect", side_effect=TimeoutError("timeout")), \
             patch.object(main, "direct_internet_ok", return_value=True), \
             patch.object(main, "_observe_failover"), \
             patch.object(main, "rank_failover_candidates", return_value=[{"name": "backup"}]), \
             patch.object(main, "_connect_candidate", side_effect=OSError("offline")), \
             patch.object(main, "add_notification") as notify:
            for host, address in [("example.test", "example.test"), ("::1", "[::1]")]:
                await main._connect_custom_rule({"name": "primary"}, {"value": "test"}, host, 443)
                message = notify.call_args.args[3]
                self.assertTrue(message.startswith(f"访问目标：{address}:443\n原因：TimeoutError: timeout\n"))
                self.assertIn("backup（OSError: offline）", message)

    async def test_lifecycle(self):
        nodes=[dict(name=str(i),type="http",server="localhost",port=i+1,group=1) for i in range(5)]
        with tempfile.TemporaryDirectory() as tmp, patch.object(main,"DATA_DIR",tmp), patch.object(main,"C",dict(outbounds=nodes,final_outbound="0",test_target="https://example.com/",rules=[])), patch.object(main,"_HEALTH",{}):
            ids=[main._health_id(n) for n in nodes]
            for n in nodes: main._health_observe(n,False)
            main._HEALTH[ids[4]]["failed_at"]=time.time()-8*86400
            main._health_observe(nodes[3],True)
            self.assertEqual({x["id"] for x in main._health_list()["candidates"]},set(ids[:3]))
            nodes[3]["group"]=2
            ids[3]=main._health_id(nodes[3])
            self.assertIn(ids[3],{x["id"] for x in main._health_list()["available"]})
            async def probe(ob,lines):
                name=ob['name']
                if name=="2": main._health_observe(ob,True)
                return {"results":[{"target":lines[0],"attempted":True,"ok":False,"confirmed_failure":True}]}
            with patch.object(main,"_health_probe",side_effect=probe),patch.object(main,"direct_internet_ok",new=AsyncMock(return_value=True)):
                _,code=await main._health_request({"action":"test","ids":ids[:4]})
                self.assertEqual(code,200)
                await main._HEALTH_TASK
            self.assertEqual([x["status"] for x in main._HEALTH_PROGRESS["results"]],["protected","invalid","unknown","invalid"])
            self.assertTrue(main.node_invalid(nodes[3]))
            self.assertFalse(main.node_invalid(nodes[2]))
            self.assertEqual((await main._health_request({"action":"test","ids":[ids[3]]}))[1],409)
            self.assertTrue(main.node_invalid(nodes[1]))
            self.assertNotIn(nodes[1],main.rank_failover_candidates(exclude="0"))
            main._HEALTH=None
            self.assertTrue(main.node_invalid(nodes[1]))
            await main._health_request({"action":"restore","ids":[ids[1]]})
            self.assertFalse(main.node_invalid(nodes[1]))

    async def test_api_and_cancel(self):
        import json
        ob=dict(name="n",type="http",server="localhost",port=12345)
        with tempfile.TemporaryDirectory() as tmp, patch.object(main,"DATA_DIR",tmp), patch.object(main,"C",dict(outbounds=[ob],final_outbound="",rules=[],test_target="https://example.com")), patch.object(main,"_HEALTH",{}):
            main._health_observe(ob,False)
            ident=main._health_id(ob)
            async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as sv:
                async def request(action=None):
                    r,w=await asyncio.open_connection("127.0.0.1",sv.sockets[0].getsockname()[1])
                    body=json.dumps(action).encode() if action else b""
                    method="POST" if action else "GET"
                    w.write(f"{method} /api/node-health HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()+body)
                    await w.drain()
                    head,body=(await asyncio.wait_for(r.read(),5)).split(b"\r\n\r\n",1)
                    w.close()
                    await w.wait_closed()
                    return head,json.loads(body)
                async def delayed(ob,lines):
                    await asyncio.sleep(60)
                with patch.object(main,"_health_probe",side_effect=delayed):
                    head,data=await request()
                    self.assertIn(b"200 OK",head)
                    self.assertEqual(data["candidates"][0]["id"],ident)
                    await request(dict(action="test",ids=[ident]))
                    head,_=await request(dict(action="test",ids=[ident]))
                    self.assertIn(b"409",head)
                    _,data=await request(dict(action="cancel"))
                    self.assertTrue(data["task"]["cancelled"])
                    self.assertFalse(main.node_invalid(ob))
                    self.assertFalse(data["task"]["running"])

    def test_historical_only_real_events_and_later_success(self):
        now=1000000
        names=("a","b","c","d","e","f","g","h","duplicate","duplicate")
        nodes=[dict(name=n,type="http",server="localhost",port=i+1,group=1,updated_at=now-10)
               for i,n in enumerate(names)]
        def event(cat,node,at,title="",message="",undo=None):
            return dict(category=cat,node=node,at=at,title=title,message=message,undo=undo)
        events=[
            event("default_switch","b",now-30,"默认代理已自动切换：a → b","原因：连接失败",dict(before="a",after="b")),
            event("custom_unavailable","b",now-40),
            event("custom_unavailable","c",now-20),
            event("custom_unavailable","d",now-7*86400-1),
            event("default_unavailable","e",now-20,message="原因：RuntimeError: quota；探测"),
            event("custom_drop","f",now-21,"自定义节点不可用且同分组备用节点均失败：f",
                  "原因：连接失败；同分组备用节点尝试失败：g（TimeoutError: x）、h（OSError: x）；规则 x"),
            event("custom_unavailable","duplicate",now-12),
            event("custom_unavailable","not-current",now-12),
        ]
        stats={"c":{"last_ok_at":now-19},"d":{"last_fail_at":now-1}}
        conflict={"g":"another-connection-id"}
        got=main._legacy_health_candidates(events,stats,nodes,now,[(now-22,conflict)])
        actual={n["name"] for n in nodes if main._health_id(n) in got}
        self.assertEqual(actual,{"a","f","h"})
        self.assertTrue(all(rec["source"]=="history" for rec in got.values()))

    def test_restore_legacy_once_does_not_overwrite_live_record(self):
        nodes=[dict(name=n,type="http",server="localhost",port=i+1) for i,n in enumerate(("live","old","cleared"))]
        ids=[main._health_id(n) for n in nodes]
        now=time.time()
        events=[dict(category="custom_unavailable",node=n["name"],at=now-30) for n in nodes]
        existing={ids[0]:{"failed_at":now-5,"source":"live"},ids[2]:{}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(main,"DATA_DIR",tmp), patch.object(main,"C",dict(outbounds=nodes)), patch.object(main,"NOTIFICATIONS",events), patch.object(main,"NODE_STATS",{}),patch.object(main,"_backup_candidates",return_value=[]),patch.object(main,"_HEALTH",existing):
            main._migrate_legacy_health()
            self.assertEqual(existing[ids[0]]["source"],"live")
            self.assertEqual(existing[ids[1]]["source"],"history")
            self.assertEqual(existing[ids[2]],{})
            self.assertEqual(existing["_legacy_v1"]["imported"],1)
            main._health_observe(nodes[1],True)
            main._HEALTH=None
            main._migrate_legacy_health()
            self.assertNotIn(ids[1],{x["id"] for x in main._health_list()["candidates"]})
