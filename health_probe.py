"""Private health-check clients. No production port maps, routing rules or proxy fallback."""
import asyncio
import errno
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path


class ProbeSetupError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


class TargetRefused(ConnectionError):
    pass


def _temporary_port():
    # Legacy Hysteria logs its *configured* address, not the kernel-assigned port.
    with socket.socket() as s:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _startup_error(log):
    low = log.lower()
    if any(x in low for x in ("address already in use", "only one usage", "wsaeaddrinuse",
                               "eaddrinuse", "bind: an attempt was made")):
        return ProbeSetupError("port_conflict", "检测器的本机监听端口冲突，未检测目标")
    if any(x in low for x in ("decode config", "invalid config", "parse config", "unknown field",
                               "unknown outbound", "unsupported", "initialize outbound", "invalid argument")):
        return ProbeSetupError("config_error", "检测客户端不接受该节点配置，未检测目标")
    return ProbeSetupError("tester_error", "检测客户端未能启动，未检测目标")


_STAGE_MESSAGES = {
    "tester_error": "本地检测客户端未就绪或已退出",
    "identity_error": "无法确认本地监听属于本次检测客户端",
}


def _setup(kind):
    return ProbeSetupError(kind, _STAGE_MESSAGES[kind])


class PrivateSocks:
    def __init__(self, proc, port, user, password, attempt):
        self.proc, self.port, self.user, self.password = proc, port, user, password
        self.attempt = attempt

    def alive(self):
        return self.proc.poll() is None

    async def _auth(self, negative_check=False):
        if not self.alive():
            raise _setup("tester_error")
        w = None
        try:
            r, w = await asyncio.open_connection("127.0.0.1", self.port)
            # Do not offer unauthenticated SOCKS. A live process alone does not prove
            # listener ownership. Never send CONNECT until session auth succeeds.
            w.write(b"\x05\x01\x02")
            await w.drain()
            if await r.readexactly(2) != b"\x05\x02":
                raise _setup("identity_error")
            u, p = self.user.encode(), (secrets.token_hex(22) if negative_check else self.password).encode()
            w.write(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
            await w.drain()
            reply = await r.readexactly(2)
            if negative_check:
                if reply[0] != 1 or reply[1] == 0:
                    raise _setup("identity_error")
                return
            if reply != b"\x01\x00":
                raise _setup("identity_error")
            if not self.alive():
                raise _setup("tester_error")
            out = r, w
            w = None
            return out
        finally:
            if w is not None:
                w.close()

    async def authenticated(self):
        try:
            return await asyncio.wait_for(self._auth(), 2)
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as e:
            raise _setup("tester_error") from e

    async def connect(self, target):
        r, w = await self.authenticated()
        try:
            h = target["host"].encode("idna")
            if len(h) > 255:
                raise ProbeSetupError("config_error", "检测目标主机名过长")
            try:
                addr = b"\x01" + socket.inet_pton(socket.AF_INET, target["host"])
            except OSError:
                try:
                    addr = b"\x04" + socket.inet_pton(socket.AF_INET6, target["host"])
                except OSError:
                    addr = b"\x03" + bytes([len(h)]) + h
            w.write(b"\x05\x01\x00" + addr + int(target["port"]).to_bytes(2, "big"))
            await w.drain()
            header = await r.readexactly(4)
            if header[0] != 5 or header[2] != 0:
                raise _setup("tester_error")
            if header[1]:
                text = "通用失败，未收到目标网站的 HTTP 响应" if header[1] == 1 else "代理未建立目标连接"
                raise TargetRefused(f"代理端 SOCKS5 CONNECT 失败（code={header[1]}：{text}）")
            size = {1: 4, 4: 16}.get(header[3])
            if header[3] == 3:
                size = (await r.readexactly(1))[0]
            if size is None:
                raise _setup("tester_error")
            await r.readexactly(size + 2)
            out = r, w
            w = None
            return out
        finally:
            if w is not None:
                w.close()


def _tail(path):
    with open(path, "rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - 16384))
        return re.sub(r"\x1b\[[0-9;]*m", "", f.read().decode("utf8", "replace"))


async def _wait_ready(proc, log, kind, requested, user, pw, attempt):
    end = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < end:
        data = _tail(log)
        if proc.poll() is not None:
            raise _startup_error(data)
        if kind == "singbox":
            # Read *this child's* fresh private file (never the long-lived node log).
            match = re.search(r"inbound/socks\[health-in\]: tcp server started at 127\.0\.0\.1:(\d+)\b", data)
            port = int(match.group(1)) if match else None
        else:
            port = requested if "SOCKS5 server up and running" in data else None
        if port:
            session = PrivateSocks(proc, port, user, pw, attempt)
            try:
                if kind == "hysteria":
                    # Legacy binary reports its configured port before bind. A foreign
                    # permissive listener must not pass by accepting arbitrary credentials.
                    await asyncio.wait_for(session._auth(negative_check=True), 1)
                _, w = await session.authenticated()
                w.close()
                return session
            except (OSError, TimeoutError, asyncio.IncompleteReadError):
                if proc.poll() is not None:
                    raise _startup_error(_tail(log))
            except ProbeSetupError as exc:
                if exc.kind == "identity_error":
                    # Legacy Hysteria can print its startup banner just before binding.
                    raise ProbeSetupError("port_conflict", "随机端口监听身份不符，未检测目标") from exc
                if proc.poll() is not None:
                    raise _startup_error(_tail(log)) from exc
        await asyncio.sleep(.05)
    raise ProbeSetupError("tester_error", "等待本机检测客户端就绪超时，未检测目标")


def _stop_owned(proc):
    # Only the direct Popen handle created for this attempt; never stop a PID
    # found by port number or name. No global cleanup / production state changes.
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


@asynccontextmanager
async def private_client(kind, cfg_factory, binary, popen_kwargs, *, prefix="proxy-health-"):
    # A single owned process is shared by every target for this candidate.
    for attempt in range(1, 4):
        with tempfile.TemporaryDirectory(prefix=prefix) as folder:
            cfg, log = Path(folder) / "client.json", Path(folder) / "startup.log"
            proc = None
            try:
                port = 0 if kind == "singbox" else _temporary_port()
                user, pw = secrets.token_hex(12), secrets.token_hex(20)
                config = cfg_factory(port, user, pw)
                cfg.write_text(json.dumps(config, ensure_ascii=False), encoding="utf8")
                args = ([binary, "run", "-c", str(cfg)] if kind == "singbox" else
                        [binary, "-config", str(cfg), "client"])
                with log.open("ab") as stream:
                    proc = subprocess.Popen(args, **popen_kwargs(stream))
                try:
                    session = await _wait_ready(proc, log, kind, port, user, pw, attempt)
                except ProbeSetupError as exc:
                    if exc.kind == "port_conflict" and attempt < 3:
                        continue
                    raise
                session.log_path = log
                yield session
                return
            finally:
                # Cleanup even on cancellation (don't leave an orphan or config).
                await asyncio.to_thread(_stop_owned, proc)


def confirmed_network_error(exc):
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, asyncio.IncompleteReadError, TargetRefused)):
        return True
    if isinstance(exc, OSError):
        # Out of descriptors/buffers, local security policy etc. are not target evidence.
        if exc.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM, errno.EACCES,
                         errno.EADDRINUSE, errno.EADDRNOTAVAIL) or getattr(exc, "winerror", 0) in (10013, 10048, 10049, 10055):
            return False
        return isinstance(exc, (ConnectionError, socket.gaierror)) or exc.errno in (
            errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT)
    return False
