import asyncio
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch
import hashlib

import httpx

import gemini_free as g


class FreeTierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.enterContext(patch.object(g, "DB", root/"test.sqlite3"))
        self.key = root/"test.txt"
        self.key.write_text("dummy")
        self.enterContext(patch.dict(os.environ, {
            "GEMINI_KEY_FILE":str(self.key), "GEMINI_KEY_SHA256":hashlib.sha256(b"dummy").hexdigest(),
            "GEMINI_DAILY_LIMIT":"60",
        }))
        self.post = self.enterContext(patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock))

    def test_competing_rooms(self):
        with ThreadPoolExecutor(8) as pool:
            rows = list(pool.map(lambda _:g.ledger("day", "reserve", 60), range(95)))
        self.assertEqual(sum(r is not None for r in rows), 60)
        self.assertEqual(g.ledger("day","status",60),(60,0))
        self.assertEqual(g.ledger("next","reserve",60),(1,0))

    async def test_limit_before_request(self):
        os.environ["GEMINI_DAILY_LIMIT"]="1"
        self.post.side_effect=httpx.ReadTimeout("test")
        for _ in range(3):
            self.assertEqual(await g.GeminiFreeProvider(g.MODEL).generate("hello"), "")
        self.post.assert_awaited_once()

    async def test_stop_across_restart(self):
        self.post.return_value=httpx.Response(429)
        for _ in range(2):
            await g.GeminiFreeProvider(g.MODEL).generate("hello")
        self.post.assert_awaited_once()
        self.assertEqual(g.ledger(g.today(),"status",60),(1,1))
        with patch.object(g,"today",return_value="tomorrow"):
            await g.GeminiFreeProvider(g.MODEL).generate("hello")
        self.assertEqual(self.post.await_count,2)

    async def test_unknown_key_model_or_missing_ledger(self):
        with self.assertRaises(ValueError):
            g.GeminiFreeProvider("unknown")
        provider = g.GeminiFreeProvider(g.MODEL)
        with patch.object(g,"DB",self.key.parent):
            await provider.generate("hello")
        self.key.write_text("new")
        await provider.generate("hello")
        self.post.assert_not_awaited()
