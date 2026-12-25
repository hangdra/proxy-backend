"""Node-only transfer contract, with an optional disposable loopback browser backend."""
import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from node_formats import grouped_node_export, _parse_import_source


def out(name, port):
    return {"tag": name, "type": "http", "server": "127.0.0.1", "server_port": port}


class GroupedTransferTests(unittest.TestCase):
    def parse(self, doc):
        errors = []
        return _parse_import_source("fixture", json.dumps(doc), errors), errors

    def test_bundle_contains_only_selected_groups(self):
        doc = grouped_node_export([(out("A", 12), 4), (out("B", 13), 5)], {"4":"旅行", "99":"不导出"})
        self.assertEqual(doc["group_names"], {"4":"旅行"})
        rows, errors = self.parse(doc)
        self.assertFalse(errors)
        self.assertEqual([r[0]["_import_group"] for r in rows], [{"id":4,"name":"旅行"},{"id":5,"name":""}])

    def test_legacy_and_partial_have_no_invented_source(self):
        rows, errors = self.parse([out("A",12)])
        self.assertFalse(errors)
        self.assertNotIn("_import_group",rows[0][0])
        doc = grouped_node_export([(out("A",12),4),(out("B",13),5)], {})
        del doc["nodes"][0]["group"]
        rows, errors = self.parse(doc)
        self.assertFalse(errors)
        self.assertNotIn("_import_group", rows[0][0])
        self.assertEqual(rows[1][0]["_import_group"]["id"],5)

    def test_invalid_bundle_never_silently_becomes_standard(self):
        base = grouped_node_export([(out("A",12),2)], {})
        for key,value in [("version",2),("version",True),("group_names",{"2":[]}),("group_names",{"0":"bad"}),("nodes",[])]:
            with self.subTest(key=key,value=value):
                rows, errors = self.parse({**base,key:value})
                self.assertFalse(rows)
                self.assertTrue(errors)
        for invalid in (0,-1,True,"1",2**53):
            doc=copy.deepcopy(base); doc["nodes"].append({"outbound":out("B",13),"group":invalid})
            self.assertEqual(self.parse(doc)[0],[])

    def test_finalize_keeps_groups_out_of_config_and_content_fingerprint(self):
        import main
        from unittest.mock import patch
        doc=grouped_node_export([(out("A",12),3),(out("B",12),4)], {"3":"分组"})
        with patch.object(main,"C",{"outbounds":[{"name":"exists","type":"http","server":"127.0.0.1","port":12}]}):
            result=asyncio.run(main.parse_node_import(json.dumps(doc)))
        self.assertEqual((result["count"],result["duplicates"]), (1,1))
        self.assertEqual(result["nodes"][0]["source_group"], {"id":3,"name":"分组"})
        self.assertNotIn("_import_group", result["nodes"][0]["node"])


async def serve():
    import main
    cfg = copy.deepcopy(main.DEFAULT_CONFIG)
    cfg.update(proxy_listen="127.0.0.1:19092",web_listen="127.0.0.1:19093",web_username="",web_password="",final_outbound="DIRECT",rules=[],
               group_names={"4":"媒体","7":"工作","9":"不导出"},outbounds=[{"type":"direct","name":"DIRECT","group":1}] +
               [{"type":"http","server":"127.0.0.1","port":10000+i,"name":n,"group":g} for i,(n,g) in enumerate([("outside-no",9),("outside-a",4),("outside-b",7)])])
    main.C = cfg
    with patch.object(main,"_schedule_node_locations"), patch.object(main,"reconcile_hysteria"), patch.object(main,"reconcile_singbox"):
        async with await asyncio.start_server(main.handle_web, "127.0.0.1",0) as server:
            print("fixture-url=http://127.0.0.1:"+str(server.sockets[0].getsockname()[1]),flush=True)
            await asyncio.to_thread(sys.stdin.readline)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="proxy-transfer-fixture-") as tmp:
        os.environ["DATA_DIR"]=tmp
        if "--serve" in sys.argv:
            asyncio.run(serve())
        else:
            unittest.main()
