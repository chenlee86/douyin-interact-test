"""Offline unit tests for multi-quantity gifting (up to MAX_MULTI_QTY = 10)."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import auto_gifts
import gift_alert
from gift_alert import Gift, HallGift, MAX_MULTI_QTY, SuggestedGift


class _FakeResponse:
    def __init__(self, status=200, status_code=0, url="https://live.douyin.com/webcast/gift/send/"):
        self.status = status
        self._status_code = status_code
        self.url = url

    async def json(self):
        return {"status_code": self._status_code}


class _FakeEvent:
    def __init__(self, resp):
        self._resp = resp

    @property
    def value(self):
        async def _get():
            return self._resp
        return _get()


class _FakeExpectResponse:
    def __init__(self, outcomes):
        self._outcomes = outcomes
        self.event = None

    async def __aenter__(self):
        resp = self._outcomes.pop(0)
        self.event = _FakeEvent(resp)
        return self.event

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeHandle:
    def __init__(self, owner, text):
        self._owner = owner
        self._text = text

    async def click(self, trial=False, timeout=1800):
        if trial:
            return
        self._owner.clicks += 1
        if self._owner.fail_on_click and self._owner.clicks == self._owner.fail_on_click:
            raise RuntimeError("click_failed")

    async def evaluate(self, script, arg=None):
        return self._text


class _FakeLocator:
    def __init__(self, owner, kind="panel", text=""):
        self._owner = owner
        self._kind = kind
        self._text = text

    @property
    def first(self):
        return self

    def filter(self, visible=None, has_text=None):
        return self

    async def count(self):
        return 1 if self._kind != "grid_visible" else 0

    async def wait_for(self, state="attached", timeout=3000):
        return

    async def click(self, timeout=3500):
        return

    async def hover(self, timeout=2500):
        return

    async def inner_text(self, timeout=1800):
        return self._text

    def locator(self, selector):
        return _FakeLocator(self._owner, "button", self._text)

    async def element_handle(self, timeout=1800):
        return _FakeHandle(self._owner, self._text)


class _FakeKeyboard:
    async def press(self, key):
        return


class _FakePage:
    def __init__(self, room, card_text, outcomes):
        self.url = f"https://live.douyin.com/{room}"
        self.clicks = 0
        self.fail_on_click = None
        self._card_text = card_text
        self._outcomes = list(outcomes)
        self.keyboard = _FakeKeyboard()

    def locator(self, selector):
        if selector == ".gift_item_gift_grid:visible":
            return _FakeLocator(self, "grid_visible", "")
        if selector == "body":
            return _FakeLocator(self, "body", "正常直播中")
        return _FakeLocator(self, "card", self._card_text)

    async def title(self):
        return "qiqi的抖音直播间"

    async def evaluate(self, script):
        return True

    def expect_response(self, predicate, timeout=5500):
        return _FakeExpectResponse(self._outcomes)


class _FakeContext:
    async def cookies(self, url):
        return [{"name": "sessionid", "value": "dummy"}]


class _FakeChat:
    def __init__(self, room, catalog, hall, page):
        self.page = page
        self._context = _FakeContext()
        self.send_confirmed = True
        self.room_path = "/" + room
        self.gift_catalog = catalog
        self.gift_exhibition = hall
        self.ui_lock = asyncio.Lock()
        self.inbox = None
        self.sent_messages = []

    async def send_message(self, text):
        self.sent_messages.append(text)
        return True


class _FakeHTTPResp:
    def __init__(self, payload, is_success=True):
        self._payload = payload
        self.is_success = is_success

    def json(self):
        return self._payload


class TestMultiGifts(unittest.TestCase):
    def setUp(self):
        self.room = "41936537131"
        self.fw = Gift("礼花筒", 6001, 199)
        self.big = Gift("豪华火箭", 9001, 1000)
        self.hall_fw = HallGift("礼花筒", 6001, 199)
        self.catalog = {
            "礼花筒": {self.fw},
            "豪华火箭": {self.big},
        }
        self.hall = {self.hall_fw: (False, 0, 5)}

    def test_permitted_count_and_hall_flag(self):
        page = _FakePage(self.room, "礼花筒 199钻 赠送", [])
        chat = _FakeChat(self.room, self.catalog, self.hall, page)
        with patch.dict(os.environ, {"AUTO_VOICE_GIFTS": "true", "DRY_RUN": "false"}):
            self.assertTrue(auto_gifts.permitted(chat, self.room, self.fw.with_count(1)))
            self.assertTrue(auto_gifts.permitted(chat, self.room, self.fw.with_count(MAX_MULTI_QTY)))
            self.assertFalse(auto_gifts.permitted(chat, self.room, self.fw.with_count(MAX_MULTI_QTY + 1)))
            self.assertTrue(auto_gifts.permitted(chat, self.room, self.hall_fw.with_count(5)))
            chat.gift_exhibition[self.hall_fw] = (True, 5, 5)
            self.assertFalse(auto_gifts.permitted(chat, self.room, self.hall_fw.with_count(5), check_hall=True))
            self.assertTrue(auto_gifts.permitted(chat, self.room, self.hall_fw.with_count(5), check_hall=False))

    def test_budget_preflight_per_click_and_daily_cap(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "gift-budget.sqlite3"
            with patch.object(auto_gifts, "DB", db):
                g5 = self.fw.with_count(5)
                self.assertTrue(auto_gifts.budget(self.room, g5))
                # Reserve 1st click, then 2nd with skip_cooldown=True
                self.assertTrue(auto_gifts.budget(self.room, g5, reserve=True, count=1, skip_cooldown=False))
                self.assertFalse(auto_gifts.budget(self.room, self.fw.with_count(1), reserve=False, skip_cooldown=False))
                self.assertTrue(auto_gifts.budget(self.room, g5, reserve=True, count=1, skip_cooldown=True))
                self.assertEqual(auto_gifts.budget(self.room, g5, remaining=True), auto_gifts.DAILY_LIMIT - 398)
                # Daily cap enforced on total_price
                over_cap = Gift("超级大礼", 9002, auto_gifts.DAILY_LIMIT // 2 + 1).with_count(2)
                self.assertFalse(auto_gifts.budget(self.room, over_cap, skip_cooldown=True))
                # 11th unit rejected
                self.assertFalse(auto_gifts.budget(self.room, self.fw.with_count(11), skip_cooldown=True))

    def test_attempt_sequential_success_and_stop_on_failure(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / "gift-budget.sqlite3"
                g3 = self.fw.with_count(3)
                # Case 1: 3 sequential clicks all succeed
                page = _FakePage(self.room, "礼花筒 199钻 赠送", [
                    _FakeResponse(200, 0), _FakeResponse(200, 0), _FakeResponse(200, 0),
                ])
                chat = _FakeChat(self.room, self.catalog, self.hall, page)
                with patch.object(auto_gifts, "DB", db), \
                     patch.dict(os.environ, {"AUTO_VOICE_GIFTS": "true", "DRY_RUN": "false"}), \
                     patch.object(auto_gifts, "balance", new_callable=AsyncMock, return_value=5000), \
                     patch.object(auto_gifts.verification, "required", new_callable=AsyncMock, return_value=False), \
                     patch.object(auto_gifts.asyncio, "sleep", new_callable=AsyncMock):
                    res = await auto_gifts.attempt(chat, self.room, g3)
                    self.assertEqual(res, "平台返回成功")
                    self.assertEqual(page.clicks, 3)
                    with closing(sqlite3.connect(db)) as con:
                        rows = con.execute("SELECT COUNT(*), SUM(amount) FROM attempts").fetchone()
                    self.assertEqual(rows, (3, 597))

                # Case 2: 2nd click fails -> stops immediately, no 3rd click, no retry
                db2 = Path(td) / "gift-budget-2.sqlite3"
                page2 = _FakePage(self.room, "礼花筒 199钻 赠送", [
                    _FakeResponse(200, 0), _FakeResponse(500, 1), _FakeResponse(200, 0),
                ])
                chat2 = _FakeChat(self.room, self.catalog, self.hall, page2)
                with patch.object(auto_gifts, "DB", db2), \
                     patch.dict(os.environ, {"AUTO_VOICE_GIFTS": "true", "DRY_RUN": "false"}), \
                     patch.object(auto_gifts, "balance", new_callable=AsyncMock, return_value=5000), \
                     patch.object(auto_gifts.verification, "required", new_callable=AsyncMock, return_value=False), \
                     patch.object(auto_gifts.asyncio, "sleep", new_callable=AsyncMock):
                    res2 = await auto_gifts.attempt(chat2, self.room, g3)
                    self.assertIn("部分送出：已确认 1/3 件", res2)
                    self.assertEqual(page2.clicks, 2)
                    with closing(sqlite3.connect(db2)) as con:
                        rows2 = con.execute("SELECT COUNT(*), SUM(amount) FROM attempts").fetchone()
                    self.assertEqual(rows2, (2, 398))

        asyncio.run(run())

    def test_notify_total_price_approval_and_multi_alert_only(self):
        async def run():
            sent_api = []

            class _FakeClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

                async def post(self, url, json=None):
                    sent_api.append((url.rsplit("/", 1)[-1], json))
                    return _FakeHTTPResp({"ok": True, "result": {"message_id": 100 + len(sent_api)}})

            page = _FakePage(self.room, "礼花筒 199钻 赠送", [])
            chat = _FakeChat(self.room, self.catalog, self.hall, page)
            env = {
                "AUTO_VOICE_GIFTS": "true",
                "DRY_RUN": "false",
                "TG_BOT_TOKEN": "12345:TEST_TOKEN_FAKE",
                "TG_CHAT_ID": "-10012345",
            }
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / "gift-budget.sqlite3"
                with patch.object(auto_gifts, "DB", db), \
                     patch.dict(os.environ, env), \
                     patch.object(gift_alert, "_next_alert", {}), \
                     patch.object(gift_alert, "balance", new_callable=AsyncMock, return_value=10000), \
                     patch.object(gift_alert, "owner_approval", new_callable=AsyncMock, return_value="Telegram") as mock_approve, \
                     patch.object(gift_alert.httpx, "AsyncClient", _FakeClient), \
                     patch.object(auto_gifts, "attempt", new_callable=AsyncMock, return_value="平台返回成功") as mock_attempt:

                    # 1. 5 x 199 = 995 <= 3000 -> auto-send without owner_approval
                    await gift_alert.notify(self.room, self.fw.with_count(5), "gemini", live=True, chat=chat, catalog=self.catalog)
                    self.assertEqual(mock_approve.call_count, 0)
                    self.assertEqual(mock_attempt.call_count, 1)
                    self.assertIn("礼花筒×5送到啦～", chat.sent_messages)

                    # 2. 5 x 1000 = 5000 > 3000 -> requires owner_approval
                    await gift_alert.notify(self.room, self.big.with_count(5), "gemini", live=True, chat=chat, catalog=self.catalog)
                    self.assertEqual(mock_approve.call_count, 1)
                    self.assertEqual(mock_attempt.call_count, 2)

                    # 3. SuggestedGift count=5 -> asks QIQI confirmation with ×5 and total
                    async def _yes():
                        return True
                    sug = SuggestedGift("礼花筒", 6001, 199, 5)
                    gift_alert._next_alert.clear()
                    await gift_alert.notify(self.room, sug, "gemini", live=True, chat=chat, catalog=self.catalog, wait_voice=_yes)
                    self.assertTrue(any("×5（共995钻）" in m for m in chat.sent_messages))

                    # 4. multi:... -> alert only, never calls attempt
                    await gift_alert.notify(self.room, "multi:小心心×15", "gemini", live=True, chat=chat, catalog=self.catalog)
                    self.assertEqual(mock_attempt.call_count, 3)
                    self.assertTrue(any("超过单次上限 10 件" in p.get("text", "") for m, p in sent_api if m == "sendMessage"))

                    # 5. Locked gifting (AUTO_VOICE_GIFTS=false) -> alert mentions polite decline, never calls attempt
                    with patch.dict(os.environ, {"AUTO_VOICE_GIFTS": "false"}):
                        gift_alert._next_alert.clear()
                        await gift_alert.notify(self.room, self.fw.with_count(5), "gemini", live=True, chat=chat, catalog=self.catalog)
                    self.assertEqual(mock_attempt.call_count, 3)
                    self.assertTrue(any("当前送礼已锁定，已转普通回复委婉拒绝" in p.get("text", "") for m, p in sent_api if m == "sendMessage"))

        asyncio.run(run())

    def test_locked_gifting_polite_decline_chat_and_prompt(self):
        import chat_gifts
        import llm_engine

        async def run():
            # 1. ChatGiftBridge dispatches alert-only AND triggers polite reply when locked
            page = _FakePage(self.room, "礼花筒 199钻 赠送", [])
            chat = _FakeChat(self.room, self.catalog, self.hall, page)
            fake_llm = type("L", (), {"ask_chat": AsyncMock(return_value="s 今天先陪你聊会儿天啦")})()
            with tempfile.TemporaryDirectory() as td:
                tmp_log = Path(td) / "chat-gifts.log"
                with patch.object(chat_gifts, "LOG_FILE", tmp_log), \
                     patch.dict(os.environ, {
                         "GIFT_CHAT_ALLOW_DISPLAY_IDS": "chenli3002",
                         "AUTO_VOICE_GIFTS": "false",
                         "DRY_RUN": "false",
                     }), \
                     patch.object(chat_gifts.gift_alert, "notify", new_callable=AsyncMock) as mock_notify, \
                     patch.object(chat_gifts.verification, "required", new_callable=AsyncMock, return_value=False):
                    bridge = chat_gifts.ChatGiftBridge(self.room, chat, llm_engine=fake_llm)
                    bridge.ready_at = 0
                    ev = chat_gifts.ChatEvent("m9", "1", "2", "chenli3002", "", "小号", "@spica 送五个礼花筒")
                    bridge.on_event(ev, source="ws")
                    await asyncio.sleep(0.05)
                    self.assertEqual(mock_notify.call_count, 1)
                    self.assertEqual(fake_llm.ask_chat.call_count, 1)
                    self.assertIn("s 今天先陪你聊会儿天啦", chat.sent_messages)
                    await bridge.close()

            # 2. _spica_reply injects polite-decline guidance only when AUTO_VOICE_GIFTS != true
            seen_systems = []

            class _FakeProv:
                async def generate(self, prompt, system_prompt=None, accept=None):
                    seen_systems.append(system_prompt or "")
                    return "先精神支持一下"

            eng = llm_engine.LLMReplyGenerator(provider="openai", model="dummy")
            eng._available = True
            eng._provider = _FakeProv()
            with patch.dict(os.environ, {"AUTO_VOICE_GIFTS": "false"}):
                await eng._spica_reply("Hi SPICA 送我五个礼花筒", [])
            with patch.dict(os.environ, {"AUTO_VOICE_GIFTS": "true"}):
                await eng._spica_reply("Hi SPICA 送我五个礼花筒", [])
            self.assertIn("当前已暂停送礼", seen_systems[0])
            self.assertNotIn("当前已暂停送礼", seen_systems[1])

        asyncio.run(run())

    def test_gift_allow_only_date_scoped_decline(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import auto_gifts
        import chat_gifts
        import llm_engine

        ts_today = datetime(2026, 12, 30, 18, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        ts_next = datetime(2026, 12, 31, 0, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        heart = gift_alert.PINNED_HEART
        fw = self.fw
        hall_fw = HallGift("礼花筒", 6001, 199)
        catalog = {**self.catalog, "小心心": {heart}}
        hall = {**self.hall}

        with patch.dict(os.environ, {
            "GIFT_ALLOW_ONLY": "小心心",
            "GIFT_ALLOW_ONLY_DATE": "2026-12-30",
            "AUTO_VOICE_GIFTS": "true",
            "DRY_RUN": "false",
        }):
            self.assertEqual(gift_alert.active_gift_allowlist(now=ts_today), ("小心心",))
            self.assertFalse(gift_alert.is_gift_restricted(heart, now=ts_today))
            self.assertTrue(gift_alert.is_gift_restricted(fw, now=ts_today))
            self.assertTrue(gift_alert.is_gift_restricted(hall_fw, now=ts_today))
            self.assertTrue(gift_alert.is_gift_restricted("gift:大啤酒", now=ts_today))
            self.assertFalse(gift_alert.is_gift_restricted("gift:小心心", now=ts_today))
            self.assertTrue(gift_alert.is_gift_restricted("multi:小心心×15", now=ts_today))

            # Auto-expires the next day (Asia/Shanghai)
            self.assertEqual(gift_alert.active_gift_allowlist(now=ts_next), ())
            self.assertFalse(gift_alert.is_gift_restricted(fw, now=ts_next))

            async def run():
                page = _FakePage(self.room, "礼花筒 199钻 赠送", [])
                chat = _FakeChat(self.room, catalog, hall, page)
                with patch("gift_alert.time.time", return_value=ts_today):
                    self.assertTrue(auto_gifts.permitted(chat, self.room, heart))
                    self.assertFalse(auto_gifts.permitted(chat, self.room, fw))
                    self.assertFalse(auto_gifts.permitted(chat, self.room, hall_fw))

                    # 1. gift_alert.notify declines non-heart gift without attempting send
                    sent_api = []

                    class _FakeResp:
                        is_success = True
                        def json(self):
                            return {"ok": True, "result": {"message_id": 123}}

                    class _FakeClient:
                        def __init__(self, *a, **kw):
                            pass
                        async def __aenter__(self):
                            return self
                        async def __aexit__(self, *a):
                            pass
                        async def post(self, url, json=None):
                            method = url.rsplit("/", 1)[-1]
                            sent_api.append((method, json or {}))
                            return _FakeResp()

                    gift_alert._next_alert.clear()
                    with patch.object(gift_alert.httpx, "AsyncClient", _FakeClient), \
                         patch.object(gift_alert, "balance", new_callable=AsyncMock, return_value=10000), \
                         patch.object(auto_gifts, "attempt", new_callable=AsyncMock) as mock_attempt, \
                         patch.dict(os.environ, {"TG_BOT_TOKEN": "tok", "TG_CHAT_ID": "1"}):
                        await gift_alert.notify(self.room, fw.with_count(5), "gemini", live=True, chat=chat, catalog=catalog)
                    self.assertEqual(mock_attempt.call_count, 0)
                    self.assertTrue(any("今日仅允许赠送小心心，已转普通回复委婉拒绝" in p.get("text", "") for m, p in sent_api if m == "sendMessage"))

                    # 2. ChatGiftBridge triggers polite decline ONLY for restricted gift
                    fake_llm = type("L", (), {"ask_chat": AsyncMock(return_value="s 今天只带了小心心")})()
                    with tempfile.TemporaryDirectory() as td:
                        tmp_log = Path(td) / "chat-gifts.log"
                        with patch.object(chat_gifts, "LOG_FILE", tmp_log), \
                             patch.dict(os.environ, {"GIFT_CHAT_ALLOW_DISPLAY_IDS": "chenli3002"}), \
                             patch.object(chat_gifts.gift_alert, "notify", new_callable=AsyncMock) as mock_notify, \
                             patch.object(chat_gifts.verification, "required", new_callable=AsyncMock, return_value=False):
                            bridge = chat_gifts.ChatGiftBridge(self.room, chat, llm_engine=fake_llm)
                            bridge.ready_at = 0
                            bridge.on_event(chat_gifts.ChatEvent("r1", "1", "2", "chenli3002", "", "小号", "@spica 送五个礼花筒"))
                            await asyncio.sleep(0.05)
                            self.assertEqual(mock_notify.call_count, 1)
                            self.assertEqual(fake_llm.ask_chat.call_count, 1)
                            bridge.on_event(chat_gifts.ChatEvent("r2", "1", "2", "chenli3002", "", "小号", "@spica 送小心心"))
                            await asyncio.sleep(0.05)
                            self.assertEqual(mock_notify.call_count, 2)
                            self.assertEqual(fake_llm.ask_chat.call_count, 1)
                            await bridge.close()

                    # 3. Prompts inject allowlist guidance in normal, ask_chat normal, and ask_chat super modes
                    seen_systems = []

                    class _FakeProv:
                        async def generate(self, prompt, system_prompt=None, accept=None):
                            seen_systems.append(system_prompt or "")
                            return "今天只带了小心心"

                    eng = llm_engine.LLMReplyGenerator(provider="openai", model="dummy")
                    eng._available = True
                    eng._provider = _FakeProv()
                    await eng._spica_reply("Hi SPICA 送我五个礼花筒", [])
                    await eng.ask_chat("送我礼花筒")
                    eng.super_mode = True
                    await eng.ask_chat("send me a rocket")
                    self.assertIn("今天只送小心心", seen_systems[0])
                    self.assertIn("今天只送小心心", seen_systems[1])
                    self.assertIn("Today only these gifts are allowed: 小心心", seen_systems[2])

            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
