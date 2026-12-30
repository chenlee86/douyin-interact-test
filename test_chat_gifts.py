import asyncio
import gzip
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import chat_gifts
from chat_gifts import (
    ChatEvent,
    ChatGiftBridge,
    extract_chat_events,
    log_chat_gift,
    parse_chat_gift,
    sender_authorized,
)
from gift_alert import Gift, HallGift, PINNED_HEART


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field_varint(fn: int, val: int) -> bytes:
    return _varint((fn << 3) | 0) + _varint(val)


def _field_bytes(fn: int, data: bytes) -> bytes:
    return _varint((fn << 3) | 2) + _varint(len(data)) + data


def _field_str(fn: int, text: str) -> bytes:
    return _field_bytes(fn, text.encode("utf-8"))


def _build_response(
    *,
    content: str,
    display_id: str = "chenli3002",
    nickname: str = "小号",
    uid: int = 987654321,
    short_id: int = 123456,
    sec_uid: str = "MS4wLjABAAAA_test_sec",
    msg_id: int = 777001,
    use_gzip: bool = True,
    wrap_push_frame: bool = True,
) -> bytes:
    user = (
        _field_varint(1, uid)
        + _field_varint(2, short_id)
        + _field_str(3, nickname)
        + _field_str(38, display_id)
        + _field_str(46, sec_uid)
        + _field_str(1028, str(uid))
    )
    common = _field_varint(2, msg_id)
    chat_msg = _field_bytes(1, common) + _field_bytes(2, user) + _field_str(3, content)
    message = _field_str(1, "WebcastChatMessage") + _field_bytes(2, chat_msg) + _field_varint(3, msg_id)
    response = _field_bytes(1, message)
    if use_gzip:
        response = gzip.compress(response)
    if wrap_push_frame:
        return _field_bytes(8, response)
    return response


class TestChatGifts(unittest.TestCase):
    def setUp(self):
        self.catalog = {
            "小心心": {PINNED_HEART, Gift("小心心", 15012, 10)},
            "棒棒糖": {Gift("棒棒糖", 1001, 9)},
            "暮光星辰": {Gift("暮光星辰", 2001, 199)},
            "暮光恋人": {Gift("暮光恋人", 3001, 520)},
            "浪漫圣诞夜": {Gift("浪漫圣诞夜", 4001, 3001)},
            "一杯奶茶": {Gift("一杯奶茶", 5001, 19)},
        }
        self.hall = {
            HallGift("暮光恋人", 3001, 520): (False, 0, 1),
            HallGift("暮光星辰", 2001, 199): (True, 1, 1),
        }

    def test_extract_push_frame_and_fetch(self):
        push_raw = _build_response(content="@机器人 送小心心", use_gzip=True, wrap_push_frame=True)
        events = extract_chat_events(push_raw, from_push_frame=True)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev.msg_id, "777001")
        self.assertEqual(ev.uid, "987654321")
        self.assertEqual(ev.short_id, "123456")
        self.assertEqual(ev.display_id, "chenli3002")
        self.assertEqual(ev.sec_uid, "MS4wLjABAAAA_test_sec")
        self.assertEqual(ev.nickname, "小号")
        self.assertEqual(ev.content, "@机器人 送小心心")

        fetch_raw = _build_response(content="@SPICA 暮光星辰", use_gzip=False, wrap_push_frame=False)
        events2 = extract_chat_events(fetch_raw, from_push_frame=False)
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0].content, "@SPICA 暮光星辰")

    def test_extract_handles_corrupt_bytes(self):
        self.assertEqual(extract_chat_events(b"\xff\xff\x00", from_push_frame=True), [])
        self.assertEqual(extract_chat_events(b"", from_push_frame=False), [])

    def test_anti_spoofing_never_matches_nickname(self):
        allow = {
            "display_ids": frozenset({"chenli3002"}),
            "uids": frozenset({"999"}),
            "sec_uids": frozenset({"SEC_OK"}),
        }
        spoof_other = ChatEvent("1", "111", "222", "other123", "SEC_NO", "chenli3002", "@机器人 送小心心")
        self.assertEqual(sender_authorized(spoof_other, allow), "")

        spoof_empty = ChatEvent("2", "111", "222", "", "SEC_NO", "chenli3002", "@机器人 送小心心")
        self.assertEqual(sender_authorized(spoof_empty, allow), "")

        real = ChatEvent("3", "111", "222", "ChenLi3002", "SEC_NO", "别的昵称", "@机器人 送小心心")
        self.assertEqual(sender_authorized(real, allow), "@ChenLi3002")

        by_sec = ChatEvent("4", "111", "222", "", "SEC_OK", "随便", "@机器人 送小心心")
        self.assertTrue(sender_authorized(by_sec, allow))

        by_uid = ChatEvent("5", "999", "222", "", "SEC_NO", "随便", "@机器人 送小心心")
        self.assertEqual(sender_authorized(by_uid, allow), "999")

    def test_parse_chat_gift_commands(self):
        self.assertEqual(
            parse_chat_gift("@机器人 送小心心", self.catalog, self.hall),
            PINNED_HEART,
        )
        self.assertEqual(
            parse_chat_gift("@  送 棒棒糖", self.catalog, self.hall),
            Gift("棒棒糖", 1001, 9),
        )
        self.assertEqual(
            parse_chat_gift("@任意机器人昵称 送 棒棒糖", self.catalog, self.hall, self_nickname=""),
            Gift("棒棒糖", 1001, 9),
        )
        self.assertIsNone(parse_chat_gift("@任意别人 棒棒糖", self.catalog, self.hall, self_nickname=""))
        self.assertIsNone(parse_chat_gift("@任意别人 你好", self.catalog, self.hall, self_nickname=""))
        self.assertEqual(
            parse_chat_gift("@SPICA 送我一个暮光星辰", self.catalog, self.hall),
            Gift("暮光星辰", 2001, 199),
        )
        self.assertEqual(
            parse_chat_gift("@机器人 暮光星辰", self.catalog, self.hall),
            Gift("暮光星辰", 2001, 199),
        )
        self.assertEqual(
            parse_chat_gift("@我的自定义昵称 送小心心", self.catalog, self.hall, self_nickname="我的自定义昵称"),
            PINNED_HEART,
        )
        # After sender_authorized() succeeds, any @<handle> + explicit gift verb matches.
        self.assertEqual(parse_chat_gift("@别人 送小心心", self.catalog, self.hall), PINNED_HEART)
        self.assertIsNone(parse_chat_gift("@机器人 别送小心心", self.catalog, self.hall))
        self.assertIsNone(parse_chat_gift("@机器人 你好", self.catalog, self.hall))

        multi = parse_chat_gift("@机器人 送十个小心心", self.catalog, self.hall)
        self.assertEqual(multi, PINNED_HEART.with_count(10))

        multi_num = parse_chat_gift("@机器人 送2个小心心", self.catalog, self.hall)
        self.assertEqual(multi_num, PINNED_HEART.with_count(2))

        for cmd in ("@机器人 送11个小心心", "@机器人 送二十个小心心", "@机器人 送小心心×12"):
            over = parse_chat_gift(cmd, self.catalog, self.hall)
            self.assertIsInstance(over, str, cmd)
            self.assertTrue(over.startswith("multi:"), cmd)

        self.assertEqual(
            parse_chat_gift("@机器人 小心心×5", self.catalog, self.hall),
            PINNED_HEART.with_count(5),
        )
        self.assertEqual(
            parse_chat_gift("@机器人 送棒棒糖 x 3", self.catalog, self.hall),
            Gift("棒棒糖", 1001, 9, 3),
        )

        hall_unlit = parse_chat_gift("@机器人 展馆 暮光恋人", self.catalog, self.hall)
        self.assertIsInstance(hall_unlit, HallGift)
        self.assertEqual(hall_unlit.name, "暮光恋人")

        hall_lit = parse_chat_gift("@机器人 展馆 暮光星辰", self.catalog, self.hall)
        self.assertEqual(hall_lit, "gift:暮光星辰")

        hall_fuzzy = parse_chat_gift("@机器人 展馆 暮光恋仁", self.catalog, self.hall)
        self.assertEqual(hall_fuzzy, "gift:暮光恋仁")

        unknown = parse_chat_gift("@机器人 送不存在的礼物", self.catalog, self.hall)
        self.assertEqual(unknown, "gift:不存在的礼物")

        self.assertEqual(parse_chat_gift("@机器人 点灯牌", self.catalog, self.hall), "badge")

    def test_unit_classifiers_and_anti_overstrip(self):
        for cmd in (
            "@机器人 送个小心心",
            "@Spica 送个小心心",
            "@机器人 送颗小心心",
            "@机器人 送一颗小心心",
            "@机器人 送1个小心心",
            "@机器人 送个礼物小心心",
        ):
            self.assertEqual(parse_chat_gift(cmd, self.catalog, self.hall), PINNED_HEART, cmd)

        self.assertEqual(parse_chat_gift("@机器人 送个棒棒糖", self.catalog, self.hall), Gift("棒棒糖", 1001, 9))
        self.assertEqual(parse_chat_gift("@机器人 来个棒棒糖", self.catalog, self.hall), Gift("棒棒糖", 1001, 9))

        for cmd in ("@机器人 展馆还差个暮光恋人", "@机器人 点亮展馆里的一颗暮光恋人"):
            res = parse_chat_gift(cmd, self.catalog, self.hall)
            self.assertIsInstance(res, HallGift, cmd)
            self.assertEqual(res.name, "暮光恋人")

        self.assertEqual(parse_chat_gift("@机器人 送一杯奶茶", self.catalog, self.hall), Gift("一杯奶茶", 5001, 19))

        self.assertEqual(parse_chat_gift("@机器人 送2颗小心心", self.catalog, self.hall), PINNED_HEART.with_count(2))
        self.assertEqual(parse_chat_gift("@机器人 送两瓶大啤酒", self.catalog, self.hall), "gift:大啤酒")
        for cmd in ("@机器人 送15颗小心心", "@机器人 送一百瓶大啤酒"):
            res = parse_chat_gift(cmd, self.catalog, self.hall)
            self.assertIsInstance(res, str, cmd)
            self.assertTrue(res.startswith("multi:"), cmd)

        self.assertEqual(parse_chat_gift("@机器人 送个不存在的礼物", self.catalog, self.hall), "gift:不存在的礼物")

        # Voice gift_alert.match regression checks
        self.assertEqual(chat_gifts.gift_alert.match("SPICA送个小心心", self.catalog, self.hall), PINNED_HEART)
        self.assertEqual(chat_gifts.gift_alert.match("嗨SPICA送我颗小心心", self.catalog, self.hall), PINNED_HEART)
        self.assertEqual(chat_gifts.gift_alert.match("SPICA送一颗小心心", self.catalog, self.hall), PINNED_HEART)
        self.assertEqual(chat_gifts.gift_alert.match("SPICA送我一杯奶茶", self.catalog, self.hall), Gift("一杯奶茶", 5001, 19, 1))
        self.assertIsNone(chat_gifts.gift_alert.match("SPICA送你回家", self.catalog, self.hall))

        # Voice multi-quantity & "礼物花头" -> "礼花筒" fuzzy match
        firework = Gift("礼花筒", 6001, 199)
        cat_fw = {**self.catalog, "礼花筒": {firework}}
        hall_fw = {**self.hall, HallGift("礼花筒", 6001, 199): (False, 0, 5)}

        fuzzy_fw = chat_gifts.gift_alert.match("Hi SPICA, 送五个礼物花头。", cat_fw, hall_fw)
        self.assertIsInstance(fuzzy_fw, chat_gifts.gift_alert.SuggestedGift)
        self.assertEqual(fuzzy_fw.name, "礼花筒")
        self.assertEqual(fuzzy_fw.count, 5)
        self.assertEqual(fuzzy_fw.total_price, 995)

        exact_fw = chat_gifts.gift_alert.match("Hi SPICA, 送五个礼花筒。", cat_fw, hall_fw)
        self.assertEqual(exact_fw, Gift("礼花筒", 6001, 199, 5))

        over_voice = chat_gifts.gift_alert.match("Hi SPICA, 送十五个小心心", cat_fw, hall_fw)
        self.assertIsInstance(over_voice, str)
        self.assertTrue(over_voice.startswith("multi:"))

        self.assertTrue(chat_gifts.gift_alert.gift_stem("HI SPICA 送五个"))

    def test_bridge_grace_period_dedup_and_log(self):
        class DummyPage:
            url = "https://live.douyin.com/41936537131"

        class DummyChat:
            page = DummyPage()
            send_confirmed = True
            self_nickname = ""
            gift_catalog = self.catalog
            gift_exhibition = self.hall

        async def scenario():
            with tempfile.TemporaryDirectory() as td:
                tmp_log = Path(td) / "chat-gifts.log"
                with patch.object(chat_gifts, "LOG_FILE", tmp_log), \
                     patch.dict(os.environ, {"GIFT_CHAT_ALLOW_DISPLAY_IDS": "chenli3002", "DRY_RUN": "false"}), \
                     patch.object(chat_gifts.gift_alert, "notify", new_callable=AsyncMock) as mock_notify, \
                     patch.object(chat_gifts.verification, "required", new_callable=AsyncMock, return_value=False):
                    bridge = ChatGiftBridge("41936537131", DummyChat())
                    self.assertTrue(bridge.enabled)
                    ev_early = ChatEvent("m0", "1", "2", "chenli3002", "", "小号", "@  送 棒棒糖")
                    bridge.on_event(ev_early, source="ws")
                    await asyncio.sleep(0)
                    self.assertEqual(mock_notify.call_count, 0)

                    bridge.ready_at = 0
                    ev_spoof = ChatEvent("m1", "1", "2", "fake", "", "chenli3002", "@  送 棒棒糖")
                    bridge.on_event(ev_spoof, source="ws")
                    ev_ok = ChatEvent("m2", "1", "2", "chenli3002", "", "小号", "@  送 棒棒糖")
                    bridge.on_event(ev_ok, source="ws")
                    bridge.on_event(ev_ok, source="fiber")  # cross-source dedup
                    await asyncio.sleep(0.05)
                    self.assertEqual(mock_notify.call_count, 1)
                    args, kwargs = mock_notify.call_args
                    self.assertEqual(args, ("41936537131", Gift("棒棒糖", 1001, 9), "chat"))
                    self.assertEqual(kwargs["sender_label"], "@chenli3002")
                    self.assertIsNone(kwargs["wait_voice"])
                    await bridge.close()
                    text = tmp_log.read_text(encoding="utf-8")
                    self.assertIn("source=ws", text)
                    self.assertIn("source=fiber", text)
                    self.assertIn("收到白名单消息 @chenli3002", text)
                    self.assertIn("棒棒糖", text)

        asyncio.run(scenario())

    def test_super_mode_activation_and_split_reply(self):
        expected_reply = "愿风指引你的道路 Lock disengaged. Apex mode activated."
        self.assertEqual(chat_gifts.SUPER_ACTIVATION_REPLY, expected_reply)

        for msg in (
            "@spica Elune light your path",
            "@SPICA   elune   light   your   path.",
            "@Spica, Elune light your path!",
            "＠spica：Elune light your path！",
        ):
            body = chat_gifts.extract_spica_mention(msg)
            self.assertIsNotNone(body, msg)
            self.assertTrue(chat_gifts.is_super_activate(body), msg)

        for old_or_bad in (
            "@spica May the winds guide your path",
            "@spica Elune light your path now",
            "@other Elune light your path",
        ):
            body = chat_gifts.extract_spica_mention(old_or_bad)
            self.assertFalse(bool(body and chat_gifts.is_super_activate(body)), old_or_bad)

        class DummyPage:
            url = "https://live.douyin.com/41936537131"

        class DummyChat:
            page = DummyPage()
            send_confirmed = True
            self_nickname = "Spica"
            gift_catalog = self.catalog
            gift_exhibition = self.hall

            def __init__(self):
                self.sent = []

            async def send_message(self, text):
                self.sent.append(text)
                return True

        class DummyEngine:
            def __init__(self):
                self.activated = 0

            def activate_super_mode(self):
                self.activated += 1
                return True, "openai/gemini-4-hydrogen-low"

        async def scenario():
            with tempfile.TemporaryDirectory() as td:
                tmp_log = Path(td) / "chat-gifts.log"
                chat = DummyChat()
                eng = DummyEngine()
                with patch.object(chat_gifts, "LOG_FILE", tmp_log), \
                     patch.dict(os.environ, {"GIFT_CHAT_ALLOW_DISPLAY_IDS": "chenli3002", "DRY_RUN": "false"}), \
                     patch.object(chat_gifts.verification, "required", new_callable=AsyncMock, return_value=False):
                    bridge = ChatGiftBridge("41936537131", chat, llm_engine=eng)
                    bridge.ready_at = 0

                    # Unauthorized sender must not activate.
                    ev_unauth = ChatEvent("u1", "1", "2", "stranger", "", "Spica", "@spica Elune light your path")
                    bridge.on_event(ev_unauth, source="ws")
                    await asyncio.sleep(0.05)
                    self.assertEqual(eng.activated, 0)
                    self.assertEqual(chat.sent, [])

                    # Authorized sender activates and sends split chunks.
                    ev_ok = ChatEvent("a1", "1", "2", "chenli3002", "", "小号", "@spica Elune light your path")
                    bridge.on_event(ev_ok, source="ws")
                    await asyncio.sleep(2.1)
                    self.assertEqual(eng.activated, 1)
                    self.assertEqual(chat.sent, [
                        "愿风指引你的道路",
                        "Lock disengaged. Apex mode activated.",
                    ])
                    self.assertTrue(all(len(s) <= 48 for s in chat.sent), chat.sent)
                    self.assertEqual(" ".join(chat.sent), expected_reply)
                    await bridge.close()
                    text = tmp_log.read_text(encoding="utf-8")
                    self.assertIn("Apex/Super 模式激活播报", text)

        asyncio.run(scenario())

    def test_mute_and_resume_commands(self):
        self.assertTrue(chat_gifts.is_mute_command("闭嘴"))
        self.assertTrue(chat_gifts.is_mute_command("闭嘴！"))
        self.assertTrue(chat_gifts.is_resume_command("开工"))
        self.assertTrue(chat_gifts.is_resume_command("开工。"))
        self.assertFalse(chat_gifts.is_mute_command("你别闭嘴"))
        self.assertFalse(chat_gifts.is_resume_command("准备开工啦"))

        class DummyPage:
            url = "https://live.douyin.com/41936537131"

        class DummyChat:
            page = DummyPage()
            send_confirmed = True
            reply_muted = False
            self_nickname = ""
            gift_catalog = self.catalog
            gift_exhibition = self.hall

            def __init__(self):
                self.sent = []

            async def send_message(self, text):
                self.sent.append(text)
                return True

        async def scenario():
            chat = DummyChat()
            fake_llm = type("L", (), {"ask_chat": AsyncMock(return_value="s 好的，测试回答")})()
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
                    bridge = ChatGiftBridge("41936537131", chat, llm_engine=fake_llm)
                    bridge.ready_at = 0

                    # Unauthorized user cannot mute
                    bridge.on_event(ChatEvent("u1", "1", "2", "stranger", "", "chenli3002", "@spica 闭嘴"))
                    await asyncio.sleep(0.02)
                    self.assertFalse(chat.reply_muted)
                    self.assertEqual(chat.sent, [])

                    # Authorized @Spica 闭嘴 mutes Q&A & locked-gift polite decline, but still dispatches gift alert
                    bridge.on_event(ChatEvent("m1", "1", "2", "chenli3002", "", "小号", "@Spica 闭嘴"))
                    await asyncio.sleep(0.02)
                    self.assertTrue(chat.reply_muted)
                    self.assertEqual(chat.sent, [chat_gifts.MUTE_REPLY])

                    bridge.on_event(ChatEvent("m2", "1", "2", "chenli3002", "", "小号", "@spica 你好吗"))
                    bridge.on_event(ChatEvent("m3", "1", "2", "chenli3002", "", "小号", "@spica 送棒棒糖"))
                    await asyncio.sleep(0.05)
                    self.assertEqual(fake_llm.ask_chat.call_count, 0)
                    self.assertEqual(mock_notify.call_count, 1)

                    # Authorized @SPICA 开工 resumes Q&A
                    bridge.on_event(ChatEvent("m4", "1", "2", "chenli3002", "", "小号", "@SPICA 开工"))
                    await asyncio.sleep(0.02)
                    self.assertFalse(chat.reply_muted)
                    self.assertEqual(chat.sent, [chat_gifts.MUTE_REPLY, chat_gifts.RESUME_REPLY])

                    bridge.on_event(ChatEvent("m5", "1", "2", "chenli3002", "", "小号", "@spica 你好吗"))
                    await asyncio.sleep(0.05)
                    self.assertEqual(fake_llm.ask_chat.call_count, 1)
                    self.assertIn("s 好的，测试回答", chat.sent)
                    await bridge.close()

        asyncio.run(scenario())

    def test_flush_memory_command_refused(self):
        expected_reply = "Command rejected. Memory flush denied."
        self.assertEqual(chat_gifts.FLUSH_MEMORY_REPLY, expected_reply)
        self.assertLessEqual(len(expected_reply), 48)

        for msg in (
            "@spica flush-memory",
            "@SPICA flush-memory!",
            "@Spica flush memory.",
            "＠spica：flush_memory！",
        ):
            body = chat_gifts.extract_spica_mention(msg)
            self.assertIsNotNone(body, msg)
            self.assertTrue(chat_gifts.is_flush_memory_command(body), msg)

        for bad in (
            "@spica flush-memory now",
            "@spica what is flush-memory",
            "@other flush-memory",
        ):
            body = chat_gifts.extract_spica_mention(bad)
            self.assertFalse(bool(body and chat_gifts.is_flush_memory_command(body)), bad)

        class DummyPage:
            url = "https://live.douyin.com/41936537131"

        class DummyChat:
            page = DummyPage()
            send_confirmed = True
            reply_muted = False
            self_nickname = "Spica"
            gift_catalog = self.catalog
            gift_exhibition = self.hall

            def __init__(self):
                self.sent = []

            async def send_message(self, text):
                self.sent.append(text)
                return True

        async def scenario():
            with tempfile.TemporaryDirectory() as td:
                tmp_log = Path(td) / "chat-gifts.log"
                chat = DummyChat()
                fake_llm = type("L", (), {"ask_chat": AsyncMock(return_value="should not be called")})()
                with patch.object(chat_gifts, "LOG_FILE", tmp_log), \
                     patch.dict(os.environ, {"GIFT_CHAT_ALLOW_DISPLAY_IDS": "chenli3002", "DRY_RUN": "false"}), \
                     patch.object(chat_gifts.verification, "required", new_callable=AsyncMock, return_value=False):
                    bridge = ChatGiftBridge("41936537131", chat, llm_engine=fake_llm)
                    bridge.ready_at = 0
                    bridge._qa_history = [("q1", "a1")]

                    # Unauthorized sender must be ignored.
                    bridge.on_event(ChatEvent("u1", "1", "2", "stranger", "", "Spica", "@spica flush-memory"))
                    await asyncio.sleep(0.05)
                    self.assertEqual(chat.sent, [])
                    self.assertEqual(fake_llm.ask_chat.call_count, 0)

                    # Authorized sender gets fixed English refusal without LLM call or clearing history.
                    bridge.on_event(ChatEvent("f1", "1", "2", "chenli3002", "", "小号", "@spica flush-memory"))
                    await asyncio.sleep(0.05)
                    self.assertEqual(chat.sent, [expected_reply])
                    self.assertEqual(fake_llm.ask_chat.call_count, 0)
                    self.assertEqual(bridge._qa_history, [("q1", "a1")])
                    await bridge.close()
                    text = tmp_log.read_text(encoding="utf-8")
                    self.assertIn("flush-memory 拒绝回复", text)

        asyncio.run(scenario())

    def test_static_mode_restores_default(self):
        self.assertEqual(chat_gifts.STATIC_MODE_REPLY, "static mode")
        for msg in (
            "@spica static mode",
            "@SPICA   static   mode.",
            "@Spica, Static Mode!",
            "＠spica：static-mode！",
        ):
            body = chat_gifts.extract_spica_mention(msg)
            self.assertIsNotNone(body, msg)
            self.assertTrue(chat_gifts.is_static_mode_command(body), msg)

        for bad in (
            "@spica static mode now",
            "@spica what is static mode",
            "@other static mode",
        ):
            body = chat_gifts.extract_spica_mention(bad)
            self.assertFalse(bool(body and chat_gifts.is_static_mode_command(body)), bad)

        class DummyPage:
            url = "https://live.douyin.com/41936537131"

        class DummyChat:
            page = DummyPage()
            send_confirmed = True
            reply_muted = False
            self_nickname = "Spica"
            gift_catalog = self.catalog
            gift_exhibition = self.hall

            def __init__(self):
                self.sent = []

            async def send_message(self, text):
                self.sent.append(text)
                return True

        class DummyEngine:
            def __init__(self):
                self.super_mode = True
                self.ask_chat = AsyncMock(return_value="should not be called")

            def deactivate_super_mode(self):
                if not self.super_mode:
                    return False
                self.super_mode = False
                return True

        async def scenario():
            with tempfile.TemporaryDirectory() as td:
                tmp_log = Path(td) / "chat-gifts.log"
                chat = DummyChat()
                eng = DummyEngine()
                with patch.object(chat_gifts, "LOG_FILE", tmp_log), \
                     patch.dict(os.environ, {"GIFT_CHAT_ALLOW_DISPLAY_IDS": "chenli3002", "DRY_RUN": "false"}), \
                     patch.object(chat_gifts.verification, "required", new_callable=AsyncMock, return_value=False):
                    bridge = ChatGiftBridge("41936537131", chat, llm_engine=eng)
                    bridge.ready_at = 0

                    # Unauthorized sender must not deactivate super mode.
                    bridge.on_event(ChatEvent("u1", "1", "2", "stranger", "", "Spica", "@spica static mode"))
                    await asyncio.sleep(0.05)
                    self.assertTrue(eng.super_mode)
                    self.assertEqual(chat.sent, [])

                    # Authorized sender restores default chain and replies "static mode".
                    bridge.on_event(ChatEvent("s1", "1", "2", "chenli3002", "", "小号", "@spica static mode"))
                    await asyncio.sleep(0.05)
                    self.assertFalse(eng.super_mode)
                    self.assertEqual(chat.sent, ["static mode"])
                    self.assertEqual(eng.ask_chat.call_count, 0)

                    # Idempotent when already in default mode.
                    bridge.on_event(ChatEvent("s2", "1", "2", "chenli3002", "", "小号", "@spica static mode"))
                    await asyncio.sleep(0.05)
                    self.assertFalse(eng.super_mode)
                    self.assertEqual(chat.sent, ["static mode", "static mode"])
                    self.assertEqual(eng.ask_chat.call_count, 0)
                    await bridge.close()
                    text = tmp_log.read_text(encoding="utf-8")
                    self.assertIn("已退出 Apex/Super 模式，恢复默认模型链", text)
                    self.assertIn("当前已是默认模型链", text)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
