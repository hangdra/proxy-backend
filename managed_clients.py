"""On-demand managed proxy processes, leased until their consumer socket closes.

The pool is owned by one asyncio event loop. It holds no per-packet accounting
or network locks outside a single node's short startup lock. Every process
belongs to an authenticated private client context, never a guessed PID/port.
"""
import asyncio
from dataclasses import dataclass, field
import time
from health_probe import ProbeSetupError, _stop_owned


@dataclass(eq=False)
class Entry:
    name: str
    key: str
    ob: dict
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    leases: int = 0
    last_used: float = 0.0
    retired: bool = False
    session: object = None
    context: object = None
    retry_at: float = 0.0
    retry_kind: str = "tester_error"
    discard_when_idle: bool = False


class ManagedPool:
    def __init__(self, kind, factory, key_for, *, idle_seconds=180,
                 restart_interval=10, clock=time.monotonic):
        self.kind, self.factory, self.key_for = kind, factory, key_for
        self.idle_seconds = idle_seconds
        self.warm_names = frozenset()
        self.restart_interval, self.clock = restart_interval, clock
        self.current = {}
        self.retired = set()
        self.closing = set()
        self.unreaped = set()
        self.close_tasks = set()
        self.watchers = set()
        self.ending = False
        self.cold_starts = self.cache_reaped = 0

    def sync(self, outbounds, *, warm_names):
        """Configuration changes never start processes or kill leased generations."""
        wanted = {}
        for ob in outbounds:
            if ob.get("type") != self.kind:
                continue
            name, key = ob["name"], self.key_for(ob)
            prev = self.current.get(name)
            if prev is not None and prev.key == key:
                wanted[name] = prev
            else:
                wanted[name] = Entry(name, key, dict(ob), last_used=self.clock())
        for name, e in self.current.items():
            if wanted.get(name) is not e:
                e.retired = True
                self.retired.add(e)
        self.current = wanted
        self.set_warm_names(warm_names)

    def set_warm_names(self, names):
        """Only current effective route/default nodes may stay resident idle.

        This is a policy for the last lease, never an admission/active limit.
        """
        self.warm_names = frozenset(names)
        self._trim()

    def alive(self, name):
        e = self.current.get(name)
        return bool(e and e.session and e.session.alive())

    def port(self, name):
        e = self.current.get(name)
        return e.session.port if e and e.session else None

    async def _finish(self, context, session):
        try:
            await context.__aexit__(None, None, None)
        except Exception as exc:
            # The context normally owns termination, wait and cleanup. Retry
            # only against its exact Popen object if OS teardown errored.
            print(f"[{self.kind}] 空闲客户端回收异常: {type(exc).__name__}", flush=True)
            try:
                if session and session.proc:
                    await asyncio.to_thread(_stop_owned, session.proc)
            except Exception:
                pass
        finally:
            self.closing.discard(session)
            if session is not None and session.alive():
                self.unreaped.add(session)

    def _detach(self, e, *, intentional=True):
        if e.context is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # startup/normal maintenance always has a running loop
        cm, sess = e.context, e.session
        e.context = e.session = None
        if intentional:
            e.retry_at = 0
        self.closing.add(sess)
        task = loop.create_task(self._finish(cm, sess))
        self.close_tasks.add(task)
        task.add_done_callback(self.close_tasks.discard)

    def _trim(self):
        now = self.clock()
        for e in list(self.current.values()) + list(self.retired):
            if e.leases or e.lock.locked():
                continue
            if e.context is not None:
                if (e.retired or e.discard_when_idle or e.name not in self.warm_names
                        or not e.session.alive() or now-e.last_used >= self.idle_seconds):
                    if not e.retired and e.session.alive():
                        self.cache_reaped += 1
                    self._detach(e, intentional=e.retired or (e.session.alive() and not e.discard_when_idle))
                    e.discard_when_idle=False
            if e.retired and e.context is None:
                self.retired.discard(e)

    async def _get_session(self, e):
        async with e.lock:
            if self.ending:
                raise ProbeSetupError("tester_error", "代理客户端池正在退出")
            if e.session is not None and e.session.alive():
                return e.session
            if e.context is not None:
                self._detach(e, intentional=False)
            now = self.clock()
            if now < e.retry_at:
                raise ProbeSetupError(e.retry_kind,"本地代理客户端启动失败，短暂等待后重试")
            # One cold start per node generation; siblings wait for readiness.
            # Private client waits for an authenticated listener and owns any
            # partial startup process during cancellation.
            try:
                cm = self.factory(e.ob)
                session = await cm.__aenter__()
            except asyncio.CancelledError:
                raise
            except ProbeSetupError as exc:
                e.retry_at = self.clock() + self.restart_interval
                e.retry_kind = exc.kind
                raise
            except Exception as exc:
                e.retry_at = self.clock() + self.restart_interval
                e.retry_kind = "tester_error"
                raise ProbeSetupError("tester_error","本地代理客户端无法启动") from exc
            e.context, e.session = cm, session
            e.retry_at = self.clock() + self.restart_interval
            e.retry_kind = "tester_error"
            self.cold_starts += 1
            e.discard_when_idle=False
            return session

    def _release(self, e):
        e.leases -= 1
        if not e.leases:
            e.last_used = self.clock()
            self._trim()

    async def _watch_closed(self, writer, e):
        try:
            await writer.wait_closed()
        except asyncio.CancelledError:
            # Normal forwarding never cancels this task. On service shutdown
            # explicit pool.close() owns remaining clients.
            if not writer.is_closing() and not self.ending:
                return
        except Exception:
            pass
        self._release(e)

    async def connect(self, ob, target):
        name, key = ob["name"], self.key_for(ob)
        e = self.current.get(name)
        if self.ending or e is None or e.key != key:
            raise ProbeSetupError("config_error", "节点已删除或连接参数已更新，请重新连接")
        e.leases += 1
        writer = None
        watched = False
        try:
            sess = await self._get_session(e)
            try:
                reader, writer = await sess.connect(target)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not sess.alive():
                    raise ProbeSetupError("tester_error","本地代理客户端提前退出，未证实上游故障") from exc
                raise
            task = asyncio.create_task(self._watch_closed(writer,e))
            self.watchers.add(task)
            task.add_done_callback(self.watchers.discard)
            watched = True
            return reader, writer
        except BaseException as exc:
            # A failed/aborted first use does not leave an idle child resident.
            # Existing successful tunnels retain their leases until they close.
            e.discard_when_idle=True
            if not isinstance(exc,asyncio.CancelledError):
                e.retry_at=self.clock()+self.restart_interval
                e.retry_kind=getattr(exc,"kind","tester_error")
            else:
                e.retry_at=0
            raise
        finally:
            if not watched:
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except BaseException:
                        pass
                self._release(e)

    def retire_failed(self, ob):
        e=self.current.get(ob["name"])
        if e is None or e.key != self.key_for(ob):
            return
        e.discard_when_idle=True
        e.retry_at=self.clock()+self.restart_interval
        self._trim()

    async def maintain(self):
        self._trim()
        for session in list(self.unreaped):
            try:
                await asyncio.to_thread(_stop_owned,session.proc)
            except Exception:
                continue
            if not session.alive():
                self.unreaped.discard(session)
        # These are per-child temporary files, never the user's route/log data.
        for e in list(self.current.values()) + list(self.retired):
            sess = e.session
            log = getattr(sess,"log_path",None)
            if log is not None:
                try:
                    if log.stat().st_size > 1024*1024:
                        with log.open("r+b") as f:
                            f.truncate(0)
                except OSError:
                    pass

    async def close(self):
        """Normal service shutdown; reject new admissions and reap owned children."""
        self.ending = True
        for e in list(self.current.values()) + list(self.retired):
            async with e.lock:
                self._detach(e)
        if self.close_tasks:
            await asyncio.gather(*list(self.close_tasks), return_exceptions=True)
        await self.maintain()
        self.current.clear()
        self.retired.clear()

    def abort(self):
        """Synchronous emergency console-close fallback; only exact owned Popen handles."""
        self.ending = True
        sessions = [e.session for e in list(self.current.values())+list(self.retired) if e.session]
        for session in sessions+list(self.closing)+list(self.unreaped):
            try:
                _stop_owned(session.proc)
            except Exception:
                pass

    def snapshot(self):
        entries=list(self.current.values())+list(self.retired)
        live=[e for e in entries if e.session and e.session.alive()]
        return dict(configured=len(self.current),warm_eligible=len(self.warm_names.intersection(self.current)),
                    running=len(live),active=sum(bool(e.leases) for e in live),
                    idle=sum(not e.leases for e in live),leases=sum(e.leases for e in entries),
                    starting=sum(e.lock.locked() for e in entries),retired=len(self.retired),closing=len(self.closing),
                    cold_starts=self.cold_starts,idle_reaped=self.cache_reaped,
                    idle_ttl_seconds=self.idle_seconds,unreaped=len(self.unreaped))
