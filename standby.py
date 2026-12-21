"""Low-frequency public status checks, separate from the interactive profile."""
import asyncio
import re
import time

from playwright.async_api import async_playwright

import verification


class Standby:
    def __init__(self):
        self.driver = self.browser = self.page = None
        self.pause_until = 0

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self.driver:
            await self.driver.stop()
        self.driver = self.browser = self.page = None

    async def check(self, room):
        if self.pause_until > time.monotonic():
            return "verify"
        if not self.driver:
            self.driver = await async_playwright().start()
        if not self.browser or not self.browser.is_connected():
            self.browser = await self.driver.chromium.launch(channel="chromium",headless=True)
            self.page = None
        if not self.page or self.page.is_closed():
            self.page = await self.browser.new_page(locale="zh-CN")
        page = self.page
        url = "https://live.douyin.com/"+room
        try:
            await page.goto(url,wait_until="domcontentloaded",timeout=20000)
            for delay in (4,5):
                await asyncio.sleep(delay)
                if await verification.required(page):
                    self.pause_until = time.monotonic()+900
                    return "verify"
                if page.url.split("?")[0].rstrip("/")!=url:
                    return "unknown"
                body = await page.locator("body").inner_text(timeout=3500)
                if any(t in body for t in ("直播已结束","暂未开播","已下播","主播未开播")):
                    return "offline"
                html = (await page.content()).replace(chr(92),"")
                status = re.search(r'"roomStore":\{"roomInfo":\{"room":\{[^{}]{0,512}?"status":([24]),',html)
                if status:
                    return "live" if status[1]=="2" else "offline"
                if "直播中" in body and await page.evaluate("Array.from(document.querySelectorAll('video')).some(v=>v.readyState>=2 && !v.paused && v.currentTime>0)"):
                    return "live"
            return "unknown"
        finally:
            # Stop playback and ongoing page requests while waiting for the next cycle.
            if not page.is_closed():
                await page.goto("about:blank",timeout=5000)
