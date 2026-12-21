import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import douyin_interact as app
import local_asr
import gemini_live
import voice_notify as vn


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(vn,"DB",Path(folder)/"test.db"))
        self.enterContext(patch.dict(os.environ,DRY_RUN="false",ZHIBO_ASR="gemini"))
        self.room=app.ROOMS[1]
        self.enterContext(patch.object(app,"AUTO_REPLY_ROOMS",frozenset([self.room])))
        self.send = self.enterContext(patch.object(vn.watch,"notify",return_value=True))

    def test_parse(self):
        for phrase, expected in [
            ("HI SPICA帮我发送信息+今晚见","今晚见"),
            ("嗨，斯派克，帮我发送信息，晚上 8 点见。","晚上 8 点见。"),
            ("Hi Spica，帮我发送消息：你会 C++ 吗？","你会 C++ 吗？"),
            ("嗨斯皮卡帮我发送信息。",""),("SPICA帮我发送信息测试",""),
            ("他说HI SPICA帮我发送信息晚上见",""),("HI SPICA今天好","")]:
            self.assertEqual(vn.extract(phrase),expected)

    async def test_guard(self):
        text="HI SPICA帮我发送信息+晚上见"
        with patch.dict(os.environ,DRY_RUN="true"):
            await vn.forward(self.room,text,live=True)
        await vn.forward(self.room,text,live=False)
        await vn.forward(self.room,"HI SPICA帮我发送信息",live=True)
        self.send.assert_not_called()
        await vn.forward(self.room,text,live=True)
        await vn.forward(self.room,text,live=True)
        await vn.forward(self.room,text+"另一条",live=True)
        self.assertEqual(self.send.call_count,2)
        self.assertEqual({c.args[0] for c in self.send.call_args_list},{"Bark","Telegram"})
        for c in self.send.call_args_list:
            self.assertEqual(c.args[2],"晚上见")
            self.assertEqual(c.args[3],"https://live.douyin.com/"+self.room)

    async def test_full_route(self):
        import auto_gifts
        engine=Mock(is_available=True,generate=AsyncMock())
        chat=Mock(send_confirmed=True,audio_url="test",send_message=AsyncMock())
        chat.page.url="https://live.douyin.com/"+self.room
        chat.page.title=AsyncMock(return_value="test")
        text="HI SPICA帮我发送信息：送我个礼物小心心"
        async def emit_message(pipe,emit):
            emit(text)
            for _ in range(40):
                if self.send.call_count>=2:break
                await asyncio.sleep(.02)
            return True
        with patch.object(app,"ffmpeg_audio",return_value=Mock()),patch.object(app.verification,"required",return_value=False),patch.object(gemini_live,"transcribe",emit_message),patch.object(auto_gifts,"attempt") as gift:
            with self.assertRaises(ConnectionError):
                await app._run_once(self.room,chat,engine)
            engine.generate.assert_not_awaited()
            chat.send_message.assert_not_awaited()
            gift.assert_not_called()
            self.assertEqual(self.send.call_count,2)
            self.assertEqual(self.send.call_args.args[2],"送我个礼物小心心")
