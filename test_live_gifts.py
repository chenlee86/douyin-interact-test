"""Offline safety tests. No account, outbound gift requests or actual purchases."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock, patch
from concurrent.futures import ThreadPoolExecutor

import auto_gifts as gifts
import gift_alert
import local_asr
import gemini_live
from playwright.async_api import async_playwright


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(gifts,"DB",Path(self.folder)/"ledger.db"))
        self.enterContext(patch.dict(os.environ,DRY_RUN="false",AUTO_BADGE="true",AUTO_HEART="true"))
        self.r1,self.r2 = gifts.ROOMS

    def test_grammar(self):
        for value in ("HI SPICA，送我个礼物小心心","嗨，斯派克送我一个礼物，小心心。"):
            self.assertEqual(gift_alert.match(value),"heart")
        for value in ("小心心","HI SPICA送我个礼物小星星","HI SPICA送我个礼物火箭","SPICA送我个礼物小心心",
                      "别说HI SPICA送我个礼物小心心","HI SPICA送我个礼物小心心吗？","HI SPICA送我10个礼物小心心"):
            self.assertIsNone(gift_alert.match(value))

    def test_budget(self):
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(lambda _: gifts.budget(self.r1,"badge",reserve=True),range(15))),1)
        with patch.object(gifts.time,"time",return_value=1800000000) as clock:
            # Seed the day separately from the concurrency test.
            with patch.object(gifts,"DB",Path(self.folder)/"day.db"):
                self.assertTrue(gifts.budget(self.r1,"badge",reserve=True))
                for i in range(9):
                    self.assertTrue(gifts.budget(self.r1,"heart",reserve=True))
                    self.assertFalse(gifts.budget(self.r1,"heart",reserve=True))
                    clock.return_value+=65
                self.assertFalse(gifts.budget(self.r2,"heart",reserve=True))
                self.assertFalse(gifts.budget(self.r2,"badge",reserve=True))
                clock.return_value+=86400
                self.assertTrue(gifts.budget(self.r2,"heart",reserve=True))

    async def test_cards(self):
        async with async_playwright() as pw:
            b=await pw.chromium.launch(channel="chromium",headless=True)
            page=await b.new_page()
            await page.route("**/*",lambda route:route.fulfill(status=200,content_type="text/html; charset=utf-8",body="<title>qi qi的抖音直播间</title><video></video>"))
            await page.goto("https://live.douyin.com/"+self.r1)
            await page.context.set_offline(True)
            await page.evaluate("""()=>{let v=document.querySelector("video");Object.defineProperties(v,{paused:{value:false},readyState:{value:3}});window.clicks=0}""")
            chat=SimpleNamespace(page=page,room_path="/"+self.r1,send_confirmed=True,
                                 _context=SimpleNamespace(cookies=AsyncMock(return_value=[{"name":"sessionid"}])))
            async def card(label, extra=""):
                await page.evaluate("""([label,extra])=>{
                   document.querySelector('div')?.remove();
                   document.body.insertAdjacentHTML("beforeend",'<div class="gift_item_gift_grid id-685">'+label+extra+'<button data-e2e="gift-btn" onclick="window.clicks++">赠送</button></div>')
                }""",[label,extra])
            await card("1钻小心心")
            with patch.dict(os.environ,DRY_RUN="true"):
                await gifts.submit(chat,self.r1,"heart")
            await gifts.submit(chat,self.r2,"heart")
            await card("10钻小心心")
            await gifts.submit(chat,self.r1,"heart")
            await card("1钻小心心","<input value=10>")
            await gifts.submit(chat,self.r1,"heart")
            await card("1钻粉丝团灯牌","已点亮灯牌")
            await gifts.submit(chat,self.r1,"badge")
            self.assertEqual(await page.evaluate("clicks"),0)
            for kind, name in (("badge","粉丝团灯牌"),("heart","小心心")):
                await card("1钻"+name)
                self.assertIn("不重试",await gifts.submit(chat,self.r1,kind))
                await gifts.submit(chat,self.r1,kind)
            self.assertEqual(await page.evaluate("clicks"),2)
            await b.close()

    async def test_rotation(self):
        with patch.object(gemini_live,"GeminiFreeProvider"),patch.object(gemini_live,"ledger",return_value=(1,0)),patch.object(gemini_live,"session",side_effect=[True,True,False]) as session:
            self.assertTrue(await gemini_live.transcribe(Mock(),Mock()))
            self.assertEqual(session.await_count,3)

    async def test_fallback(self):
        ff=Mock()
        command="HI SPICA送我个礼物小心心"
        gift=AsyncMock()
        handle=AsyncMock()
        async def online(pipe,emit):
            emit(command)
            await asyncio.sleep(.04)
            return False
        def chunks(pipe):
            yield b"local"
            import time
            time.sleep(.1)
        with patch.dict(os.environ,ZHIBO_ASR="gemini"),patch.object(gemini_live,"transcribe",online),patch.object(local_asr,"phrases",chunks),patch.object(local_asr,"serial_recognize",return_value="SPICA你好"):
            with self.assertRaises(ConnectionError):
                await local_asr.stream(ff,handle,lambda t:"exact",on_gift=gift)
        gift.assert_awaited_once_with("heart","gemini")
        handle.assert_awaited_once_with("SPICA你好")
