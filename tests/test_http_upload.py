"""Offline HTTP upload tests with a slow upstream."""
import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = asyncio.StreamReader()
        self.client = Mock(drain=AsyncMock())
        self.response = Mock(read=AsyncMock(return_value=b""))
        self.upstream = Mock(drain=AsyncMock())
        self.tx = Mock()
        result = (self.response, self.upstream, {"name": "direct"}, None)
        for target, replacement in (("open_tunnel", AsyncMock(return_value=result)),
                                    ("add_traffic", self.tx),
                                    ("STATS", {"active": 0, "total": 0})):
            patcher = patch.object(main, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def upload(self, length, initial):
        header = f"POST / HTTP/1.1\r\nHost: example.org\r\nContent-Length: {length}\r\n\r\n"
        await main.handle_http(self.reader, self.client, header.encode() + initial)

    async def test_streams_with_backpressure_and_counts_bytes(self):
        self.reader.feed_data(b"x" * 65540 + b"next")
        self.reader.feed_eof()
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def drain():
            if self.upstream.drain.await_count == 2:
                blocked.set()
                await release.wait()

        self.upstream.drain.side_effect = drain
        task = asyncio.create_task(self.upload(65543, b"abc"))
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            self.assertEqual(self.upstream.write.call_count, 3)
            self.response.read.assert_not_called()
        finally:
            release.set()
            await task
        header, *body = [c.args[0] for c in self.upstream.write.call_args_list]
        self.assertEqual(body, [b"abc", b"x" * 65536, b"xxxx"])
        self.assertEqual(await self.reader.read(), b"next")
        self.assertEqual(sum(c.args[2] for c in self.tx.call_args_list), len(header) + 65543)

    async def test_only_declared_body_is_forwarded(self):
        await self.upload(3, b"abcnext")
        self.upstream.write.assert_called_with(b"abc")

    async def test_premature_eof_closes_tunnel_without_waiting_for_response(self):
        self.reader.feed_eof()
        await self.upload(10, b"abc")
        self.response.read.assert_not_called()
        self.upstream.close.assert_called_once()
        self.client.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
