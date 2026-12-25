"""Browser/real HTTP handler contract test, synthetic loopback-only detector transport.

Run with the bundled runtime Python: runtime/python.exe -B tests/test_node_health_backend_browser.py
No production data or services are loaded. The managed process boundary is mocked;
test_health_private_client.py separately exercises the real private-client binaries.
"""
import asyncio
import copy
import os
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

class FailedTester:
    attempt = 2

    def alive(self):
        return True

    async def connect(self, target):
        from health_probe import TargetRefused
        raise TargetRefused("SOCKS5 request failed code=1")

@asynccontextmanager
async def local_tester(kind, config_factory, binary, popen_kwargs):
    from health_probe import ProbeSetupError
    if kind == "hysteria":
        raise ProbeSetupError("port_conflict", "检测器的本机监听端口冲突，未检测目标")
    if kind != "singbox":
        raise AssertionError(kind)
    yield FailedTester()

async def local_connect(reader, writer):
    # A synthetic CONNECT acknowledgement; never forwards the request.
    try:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()

async def browser():
    import main
    with patch.object(main,"private_client",local_tester), patch.object(main,"direct_internet_ok",AsyncMock(return_value=True)):
        async with await asyncio.start_server(local_connect, "127.0.0.1", 0) as proxy:
            local_port = proxy.sockets[0].getsockname()[1]
            cfg = copy.deepcopy(main.DEFAULT_CONFIG)
            nodes = [
                dict(name="fixture-healthy",type="http",server="127.0.0.1",port=local_port,group=1),
                dict(name="fixture-code1",type="singbox",server="127.0.0.1",port=1,group=1),
                dict(name="fixture-port-conflict",type="hysteria",server="127.0.0.1",port=1,group=1),
            ]
            cfg.update(outbounds=[dict(name="DIRECT",type="direct"),*nodes],final_outbound="DIRECT",rules=[],
                test_target="127.0.0.1:12345\n127.0.0.1:12346",web_username="",web_password="")
            main.C = cfg
            main._HEALTH = {}
            for node in nodes:
                main._health_observe(node,False)
            async with await asyncio.start_server(main.handle_web,"127.0.0.1",0) as web:
                url = f"http://127.0.0.1:{web.sockets[0].getsockname()[1]}"
                node = shutil.which("node") or shutil.which("node.exe")
                if not node:
                    raise RuntimeError("Node.js 22+ required on PATH")
                proc = await asyncio.create_subprocess_exec(node,str(ROOT/"tests/test_node_health_browser.js"),"--backend-url",url,cwd=str(ROOT))
                try:
                    rc = await asyncio.wait_for(proc.wait(),90)
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                if rc:
                    raise RuntimeError(f"browser integration test exited {rc}")
                assert not any(main.node_invalid(n) for n in nodes), "invalid marking should be restored by test"

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="health-backend-browser-") as tmp:
        os.environ["DATA_DIR"] = tmp
        asyncio.run(browser())
