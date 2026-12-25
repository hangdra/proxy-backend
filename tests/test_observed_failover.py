"""Isolated failover observations and actual dashboard HTTP entry points."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="proxy-failure-test-"))
import main

class Observations(unittest.IsolatedAsyncioTestCase):
    async def test_real_candidate_loop_and_dashboard(self):
        nodes = [dict(name=f"n{i}", type="http", server="localhost", port=i+1,
                      group=1, country="US" if i % 2 else "JP") for i in range(15)]
        other = dict(nodes[0], name="other", group=2)
        config = dict(outbounds=nodes+[other], rules=[])
        target = dict(host="unit.test", port=443)
        async def probe(node, target):
            await asyncio.sleep(0)
            return node is nodes[6], {}
        with patch.object(main, "C", config), patch.object(main, "_FAILED_OUTBOUNDS", {}), \
                patch.object(main, "_quick_probe_outbound", side_effect=probe), \
                patch.object(main, "FAILOVER_MAX_CANDIDATES", 15):
            first, second = await asyncio.gather(main._pick_failover_candidate(nodes, target),
                                                 main._pick_failover_candidate([other], target))
            self.assertIs(first, nodes[6])
            self.assertIsNone(second)
            main._observe_failover(nodes[0], False)
            async def get(path):
                async with await asyncio.start_server(main.handle_web, "127.0.0.1", 0) as sv:
                    r,w = await asyncio.open_connection("127.0.0.1",sv.sockets[0].getsockname()[1])
                    w.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
                    await w.drain()
                    raw = await asyncio.wait_for(r.read(), 5)
                    w.close()
                    await w.wait_closed()
                    head, body = raw.split(b"\r\n\r\n", 1)
                    self.assertIn(b"200 OK", head)
                    return body
            failed = json.loads(await get("/api/status"))["failover_failed_nodes"]
            self.assertEqual(set(failed), {"other", *(f"n{i}" for i in range(6))})
            self.assertIn(b"failoverFailedNames", await get("/"))
            with patch.object(main, "establish", new=AsyncMock(return_value=(None,None))):
                await main._connect(nodes[0],"unit.test",443)
            nodes[1]["port"] += 100
            nodes[2]["group"] = 2
            config["outbounds"].remove(other)
            main._prune_failover_observations()
            self.assertEqual(set(main._FAILED_OUTBOUNDS), {"n3","n4","n5"})
