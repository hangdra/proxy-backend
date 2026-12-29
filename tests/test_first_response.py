"""Offline tunnel tests. Both ends are in-memory streams."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="first-response-"))
import main


REAL_TARGET_TEST = main._test_one_target


class FirstResponse(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a, self.b, self.c = [
            dict(name=n, type="http", server="localhost", port=i, group=1)
            for i, n in enumerate("abc", 1)]
        self.rule = dict(id="manual", type="domain-suffix", value="unit.test",
                         outbound="a", enabled=True, auto=False)
        cfg = dict(outbounds=[self.a, self.b, self.c], rules=[self.rule], bypass_domains=[],
                   failover_failure_limit=3, failover_cooldown_minutes=1440)
        self.probe = AsyncMock(side_effect=self.check)
        self.live = AsyncMock(return_value={"ok": False, "confirmed_failure": True})
        self.notify = Mock()
        state = patch.multiple(
            main, C=cfg, _HEALTH={}, _HEALTH_ID_CACHE={}, _FAILED_OUTBOUNDS={},
            _ZERO_RX={}, _ZERO_RX_TASKS={}, _route_index=None,
            _test_one_target=self.live, _quick_probe_outbound=self.probe, _health_save=Mock(), save_config=Mock(),
            add_notification=self.notify, add_traffic=Mock(), FIRST_RESPONSE_TIMEOUT=0.01,
            direct_internet_ok=AsyncMock(return_value=True))
        state.start()
        self.addCleanup(state.stop)

    async def check(self, node, target):
        self.assertEqual(target["host"], "unit.test")
        self.assertEqual(target["scheme"], "https")
        return node is self.c, {"confirmed_failure": True}

    def trigger(self):
        for _ in range(3):
            main._record_zero_rx(self.a, self.rule, "unit.test")
        return main._ZERO_RX_TASKS[("manual", "a")]

    async def tunnel(self, mode, socks=False):
        client, upstream = asyncio.StreamReader(), asyncio.StreamReader()
        out, remote = Mock(drain=AsyncMock()), Mock(drain=AsyncMock())
        if socks:
            client.feed_data(b"\x01\x00\x05\x01\x00\x03\x09unit.test\x01\xbb")
            handler = main.handle_socks5(client, out, b"\x05")
        else:
            client.feed_data(b"ONNECT unit.test:443 HTTP/1.1\r\n\r\n")
            handler = main.handle_http(client, out, b"C")
        with patch.object(main, "establish", AsyncMock(return_value=(upstream, remote))):
            task = asyncio.create_task(handler)
            async def wait_for_write(writer):
                while not writer.write.called:
                    await asyncio.sleep(0)
            await asyncio.wait_for(wait_for_write(out), 1)
            if mode != "idle":
                client.feed_data(b"hello")
                await asyncio.wait_for(wait_for_write(remote), 1)
            if mode == "ok":
                upstream.feed_data(b"reply")
            if mode == "timeout":
                await asyncio.sleep(.03)
            if mode == "cancel":
                client.feed_eof()
                await asyncio.sleep(0)
            upstream.feed_eof()
            await asyncio.sleep(0)
            client.feed_eof()
            await asyncio.wait_for(task, 1)
            self.assertTrue(remote.close.called)
            self.assertTrue(out.close.called)

    async def test_real_handlers_timeout_and_eof_count_once(self):
        await self.tunnel("timeout")
        await self.tunnel("eof", socks=True)
        self.assertEqual(len(main._ZERO_RX[("manual", "a")]), 2)
        self.probe.assert_not_called()
        await self.tunnel("eof")
        await asyncio.gather(*main._ZERO_RX_TASKS.values())
        self.assertEqual(self.rule["outbound"], "c")
        self.assertEqual(len(main._failover_record(self.a)["failover_times"]), 1)
        self.assertTrue(main._failover_blocked(self.a))
        self.assertEqual(self.probe.await_count, 2)
        self.live.assert_awaited_once_with(self.a, self.probe.await_args.args[1], managed=False)
        main.save_config.assert_called_once()

    async def test_live_tls_eof_uses_real_probe(self):
        reader = asyncio.StreamReader()
        reader.feed_eof()
        writer = Mock(drain=AsyncMock())
        with patch.object(main, "_test_one_target", REAL_TARGET_TEST), patch.object(
                main, "establish", AsyncMock(return_value=(reader, writer))):
            await self.trigger()
        writer.write.assert_called()
        writer.close.assert_called()
        self.assertEqual(self.rule["outbound"], "c")

    async def test_success_only_after_data(self):
        main._observe_failover(self.a, False)
        await self.tunnel("idle")
        await self.tunnel("cancel")
        self.assertFalse(main._ZERO_RX)
        await self.tunnel("eof")
        self.assertIn("a", main._FAILED_OUTBOUNDS)
        await self.tunnel("ok", socks=True)
        self.assertFalse(main._ZERO_RX)
        self.assertNotIn("a", main._FAILED_OUTBOUNDS)
        self.assertTrue(main._failover_blocked(self.a))

    async def test_no_working_control(self):
        self.c["group"] = 2
        await self.trigger()
        self.assertEqual(self.probe.await_count, 1)
        self.assertFalse(main._FAILED_OUTBOUNDS)
        main.save_config.assert_not_called()

    async def test_coalesce_and_recover(self):
        task = self.trigger()
        self.assertIs(task, self.trigger())
        self.live.return_value = {"ok": True}
        await task
        self.live.assert_awaited_once()
        self.probe.assert_not_called()
        main.save_config.assert_not_called()

    async def test_offline(self):
        main.direct_internet_ok.return_value = False
        await self.trigger()
        self.probe.assert_not_called()
        self.assertFalse(main._FAILED_OUTBOUNDS)

    async def test_edit_during_probe(self):
        async def edit(node, target):
            self.rule["outbound"] = "b"
            return False, {"confirmed_failure": True}
        self.probe.side_effect = edit
        await self.trigger()
        self.assertEqual(self.rule["outbound"], "b")
        main.save_config.assert_not_called()

    async def test_real_reply_during_probe_cancels_switch(self):
        async def late_reply(node, target):
            await self.tunnel("ok")
            return True, {}
        self.probe.side_effect = late_reply
        await self.trigger()
        self.assertFalse(main._FAILED_OUTBOUNDS)
        main.save_config.assert_not_called()

    async def test_cooling_candidate_is_skipped(self):
        main._observe_failover(self.b, False)
        await self.trigger()
        self.assertEqual(self.rule["outbound"], "c")
        self.probe.assert_awaited_once()
        self.assertIs(self.probe.await_args.args[0], self.c)

    async def test_disabled(self):
        self.a["auto_switch"] = False
        await self.tunnel("eof")
        self.assertFalse(main._ZERO_RX)

    async def test_initial_connect_error_verifies_replacement(self):
        writer = Mock()
        with patch.object(main, "establish", AsyncMock(side_effect=[
                ConnectionError(), (None, writer)])):
            _, _, ob, err = await main.open_tunnel("unit.test", 443, response_watch=[])
        self.assertIsNone(err)
        self.assertIs(ob, self.c)
        self.assertEqual(self.rule["outbound"], "c")
        self.assertEqual(self.probe.await_count, 2)
