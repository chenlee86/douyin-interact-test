import os
import unittest
from unittest.mock import patch
from playwright.async_api import async_playwright
from douyin_chat import DouyinChat, editor_value


class ChatTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat(self):
        async with async_playwright() as pw:
            b = await pw.chromium.launch(channel='chromium',headless=True)
            page = await b.new_page()
            await page.route('**/*', lambda route:route.fulfill(status=200,content_type="text/html; charset=utf-8",body="""
            <input id="search"><div id="chatroom">
            <div class="webcast-chatroom___list"></div>
            <input role="switch" type="checkbox">
            <div id="chat" contenteditable="true" data-slate-editor="true">&#8203;</div></div>
            <script>
            window.presses = 0;
            const e=document.querySelector('#chat');
            e.onkeydown = ev=>{
                if(ev.key==='Enter'){
                    ev.preventDefault();window.presses++;
                    document.querySelector('.webcast-chatroom___list').innerText=e.innerText;
                    e.innerText='';
                }
            }
            </script>"""))
            await page.goto("https://live.douyin.com/111")
            await page.context.set_offline(True)
            c=DouyinChat()
            c._page=page
            c.send_confirmed=True
            c.room_path='/111'
            with patch.dict(os.environ,DRY_RUN='true'):
                self.assertFalse(await c.send_message('测试预览'))
            with patch.dict(os.environ,DRY_RUN='false'),patch.object(c,'chat_status') as status:
                self.assertTrue(await c.send_message("你好，中文！"))
                self.assertIn("相同消息",status.call_args.args[0])
                await page.locator('#chat').fill("草稿")
                self.assertFalse(await c.send_message("不要覆盖"))
                self.assertEqual(await editor_value(await c.chat_editor()),"草稿")
                self.assertEqual(await page.locator("#search").input_value(),"")
                self.assertEqual(await page.evaluate("presses"),1)
            await b.close()
