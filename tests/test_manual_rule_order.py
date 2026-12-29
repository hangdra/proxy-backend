"""Atomic, stale-safe manual rule order over actual isolated HTTP."""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def fixture(main):
    cfg=copy.deepcopy(main.DEFAULT_CONFIG)
    def rule(value,*,auto=False,id=None):
        r={"type":"domain","value":value,"outbound":"DIRECT","enabled":True,
           "remark":"fixture", "auto":auto}
        if id:r["id"]=id
        if auto:r.update(kind="direct",success_count=17,fail_count=2)
        return r
    cfg.update(proxy_listen="127.0.0.1:19092",web_listen="127.0.0.1:19093",web_username="",web_password="",
               final_outbound="DIRECT",outbounds=[{"type":"direct","name":"DIRECT","group":1}],
               rules=[rule("a.example"),rule("auto-one.example",auto=True,id="auto1"),
                      rule("b.example",id="b"),rule("c.example"),
                      rule("auto-two.example",auto=True,id="auto2"),rule("d.example"),rule("e.example")])
    return cfg


async def request(port,path,method="GET",body=None):
    raw=json.dumps(body).encode() if body is not None else b""
    reader,writer=await asyncio.open_connection("127.0.0.1",port)
    try:
        writer.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {len(raw)}\r\n\r\n".encode()+raw)
        await writer.drain()
        res=await reader.read()
        head,payload=res.split(b"\r\n\r\n",1)
        return int(head.split(b" ")[1]),json.loads(payload)
    finally:
        writer.close();await writer.wait_closed()


class ManualOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_api_atomic_reorder_stale_and_failure(self):
        import main
        with tempfile.TemporaryDirectory(prefix="proxy-manual-order-") as tmp:
            path=Path(tmp)/"config.json";cfg=fixture(main)
            with (patch.object(main,"DATA_DIR",tmp),patch.object(main,"CONFIG_PATH",str(path)),
                  patch.object(main,"C",cfg),patch.object(main,"CONFIG_REV",0)):
                main.save_config(cfg)
                async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as server:
                    port=server.sockets[0].getsockname()[1]
                    _,before=await request(port,"/api/config")
                    order=[0,3,6,2,5]
                    before_bytes=path.read_bytes()
                    for invalid in ([0,1,3,5,6],[0,2,2,5,6],[0,2,3,5],[False,2,3,5,6],["0",2,3,5,6]):
                        status,_=await request(port,"/api/rules/manual-order","POST",dict(_version=before["_version"],order=invalid))
                        self.assertEqual(status,400);self.assertEqual(path.read_bytes(),before_bytes)
                    status,_=await request(port,"/api/rules/manual-order","POST",dict(_version="old",order=order));self.assertEqual(status,409)
                    self.assertEqual(path.read_bytes(),before_bytes)
                    # Failed persistence cannot change effective route decision or version.
                    with patch.object(main,"save_config",side_effect=OSError("fixture write failure")):
                        status,_=await request(port,"/api/rules/manual-order","POST",dict(_version=before["_version"],order=order))
                    self.assertEqual(status,500);self.assertEqual(main.C,cfg);self.assertEqual(path.read_bytes(),before_bytes)
                    status,reply=await request(port,"/api/rules/manual-order","POST",dict(_version=before["_version"],order=order))
                    self.assertEqual(status,200);self.assertEqual(reply["config_rev"],1)
                    _,after=await request(port,"/api/config")
                    expect=[cfg["rules"][i] for i in [0,1,3,6,4,2,5]]
                    self.assertEqual(after["rules"],expect)
                    self.assertEqual(after["outbounds"],before["outbounds"])
                    disk=json.loads(path.read_text())
                    self.assertEqual([r["value"] for r in disk["rules"]],[r["value"] for r in expect])
                    self.assertEqual(main.C["rules"][1],cfg["rules"][1]);self.assertEqual(main.C["rules"][4],cfg["rules"][4])
                    # No-op not a second save. Stale second browser cannot overwrite.
                    with patch.object(main,"save_config",side_effect=AssertionError("no-op must not save")):
                        status,reply=await request(port,"/api/rules/manual-order","POST",dict(_version=reply["_version"],order=[0,2,3,5,6]))
                    self.assertEqual(status,200);self.assertEqual(reply["config_rev"],1)
                    status,_=await request(port,"/api/rules/manual-order","POST",dict(_version=before["_version"],order=[0,2,3,5,6]))
                    self.assertEqual(status,409)


    async def test_migration_preserves_source_history_and_rolls_back(self):
        import main
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = fixture(main)
            cfg["outbounds"].append(dict(name="fixture-proxy", type="http", server="127.0.0.1", port=1))
            for i in (0, 2):
                cfg["rules"][i].update(outbound="fixture-proxy", action_group="office",
                                       action_name="办公", action_mode="idle", last_traffic_at=123)
            main.assign_rule_identities(cfg["rules"])
            counters = main.RuleTraffic(tmp)
            counters.sync_rules(cfg["rules"])
            with (patch.multiple(main, DATA_DIR=tmp, CONFIG_PATH=str(directory/"config.json"), BACKUP_DIR=str(directory/"backups"),
                                 C=cfg, RULE_BYTES=counters, _HEALTH={}, NODE_STATS={}, NOTIFICATIONS=[],
                                 TRAFFIC={}, TRAFFIC_SERIES={k:main._traffic_new_series() for k in main.TRAFFIC_KINDS}),
                  patch.object(main, "_schedule_node_locations"), patch.object(main, "reconcile_hysteria"),
                  patch.object(main, "reconcile_singbox")):
                main.add_traffic("fixture-proxy", "rx", 654, "proxy", rule_bytes=counters.bind(cfg["rules"][0]))
                main.NODE_STATS["fixture-proxy"] = {"best_kbps": 91}
                main.NOTIFICATIONS.append({"title": "迁移测试"})
                main._HEALTH[main._health_id(cfg["outbounds"][1])] = {"failed_at": 123}
                async with await asyncio.start_server(main.handle_web, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]
                    _, backup = await request(port, "/api/migration")
                    cfg["rules"][0].update(last_traffic_at=999, traffic_uid="f"*32)
                    main.NODE_STATS.clear()
                    main.NOTIFICATIONS.clear()
                    main._HEALTH.clear()
                    main.save_config(cfg)
                    (directory/"node_stats.json").write_text("{}")
                    before = {p.name:p.read_bytes() for p in directory.iterdir() if p.is_file()}
                    backup["config"]["_version"] = main.config_version()
                    invalid = copy.deepcopy(backup)
                    invalid["history"]["rule_traffic"]["version"] = 99
                    self.assertEqual((await request(port, "/api/migration", "PUT", invalid))[0], 400)
                    self.assertFalse((directory/"backups").exists())
                    replace = os.replace
                    def fail_last(src, dst):
                        if Path(src).name == "config.json":
                            raise OSError("fixture failure")
                        replace(src, dst)
                    with patch.object(os, "replace", fail_last):
                        self.assertEqual((await request(port, "/api/migration", "PUT", backup))[0], 500)
                    self.assertEqual(before, {p.name:p.read_bytes() for p in directory.iterdir() if p.is_file()})
                    self.assertFalse(main.NODE_STATS)
                    status, reply = await request(port, "/api/migration", "PUT", backup)
                    self.assertEqual(status, 200, reply)
                    restored = main.load_config()["rules"]
                    self.assertEqual(restored[0]["last_traffic_at"], 123)
                    self.assertEqual(restored[0]["action_name"], "办公")
                    disk = main.RuleTraffic(tmp)
                    disk.load()
                    self.assertEqual(disk.snapshot(restored)["rules"][restored[0]["id"]]["rx"], 654)
                    self.assertEqual(main.TRAFFIC["fixture-proxy"]["rx"], 654)
                    self.assertEqual(main.NODE_STATS["fixture-proxy"]["best_kbps"], 91)
                    self.assertEqual(main.NOTIFICATIONS[0]["title"], "迁移测试")
                    self.assertEqual(main._HEALTH, backup["history"]["node_health"])

    async def test_matching_first_rule_priority_updates_cached_routing(self):
        import main
        with tempfile.TemporaryDirectory(prefix="proxy-manual-priority-") as tmp:
            cfg=fixture(main)
            cfg["rules"][0].update(type="domain-suffix",value="example")
            cfg["rules"][2]["outbound"]="fixture-proxy"
            cfg["outbounds"].append(dict(name="fixture-proxy",type="http",server="127.0.0.1",port=1))
            # Exercise the real indexed routing path, not just a short linear list.
            cfg["rules"].extend(dict(type="domain",value=f"other-{i}.invalid",outbound="DIRECT",enabled=True)
                                for i in range(70))
            with (patch.object(main,"DATA_DIR",tmp),patch.object(main,"CONFIG_PATH",str(Path(tmp)/"config.json")),
                  patch.object(main,"C",cfg),patch.object(main,"CONFIG_REV",0),patch.object(main,"_route_index",None)):
                main.save_config(cfg)
                self.assertEqual(main.select_outbound("b.example")[0]["name"],"DIRECT")
                async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as server:
                    port=server.sockets[0].getsockname()[1]
                    _,before=await request(port,"/api/config")
                    slots=[i for i,r in enumerate(cfg["rules"]) if not r.get("auto")]
                    order=[2,0,*slots[2:]]
                    status,_=await request(port,"/api/rules/manual-order","POST",dict(_version=before["_version"],order=order))
                    self.assertEqual(status,200)
                    self.assertEqual(main.select_outbound("b.example")[0]["name"],"fixture-proxy")


async def serve():
    import main
    main.C=fixture(main)
    main.C["outbounds"].append(dict(name="fixture-proxy",type="http",server="127.0.0.1",port=1))
    if "--long" in sys.argv:
        main.C["rules"].extend(dict(type="domain", value=f"long-{i:02d}.example", outbound="DIRECT", enabled=True, id=f"long-{i:02d}") for i in range(40))
    main.save_config(main.C)
    with (patch.object(main,"_schedule_node_locations"),patch.object(main,"reconcile_hysteria"),patch.object(main,"reconcile_singbox")):
        async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as server:
            print("fixture-url=http://127.0.0.1:"+str(server.sockets[0].getsockname()[1]),flush=True)
            await asyncio.to_thread(sys.stdin.readline)


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="proxy-manual-order-fixture-") as tmp:
        os.environ["DATA_DIR"]=tmp
        if "--serve" in sys.argv:asyncio.run(serve())
        else:unittest.main()
