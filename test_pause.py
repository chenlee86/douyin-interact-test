import asyncio
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import async_playwright
import verification
from standby import Standby


class PauseTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_until_cleared(self):
        with patch.dict(os.environ,DRY_RUN="true"):
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chromium", headless=True)
                p = await browser.new_page(no_viewport=True)
                await p.set_content("<title>验证码中间页</title><div>请完成下列验证后继续</div>")
                self.assertTrue(await verification.required(p))
                wait = asyncio.create_task(verification.wait_for_user(p))
                await asyncio.sleep(1.2)
                self.assertFalse(wait.done())
                self.assertEqual(await p.title(),"验证码中间页")
                await p.set_content('<div>正常房间</div><iframe title="安全验证"></iframe>')
                self.assertTrue(await verification.required(p))
                await p.set_content("<title>正常页面</title><div>未开播</div>")
                self.assertFalse(await verification.required(p))
                self.assertTrue(await asyncio.wait_for(wait,6))
                await browser.close()

    async def test_public_page_backs_off(self):
        s = Standby()
        s.driver = Mock()
        s.browser = Mock()
        s.page = Mock(is_closed=Mock(return_value=False),goto=AsyncMock())
        with patch("standby.verification.required",AsyncMock(return_value=True)),patch("standby.asyncio.sleep",AsyncMock()):
            self.assertEqual(await s.check("68518845364"),"verify")
            self.assertEqual(await s.check("41936537131"),"verify")
            self.assertEqual(s.page.goto.await_count,2)
            s.page.goto.assert_awaited_with("about:blank",timeout=5000)
