"""Offline unit tests for live-room received gift and sender statistics."""
import asyncio
import gzip
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gift_alert
import gift_stats


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field_varint(fn: int, n: int) -> bytes:
    return _varint((fn << 3) | 0) + _varint(n)


def _field_bytes(fn: int, raw: bytes) -> bytes:
    return _varint((fn << 3) | 2) + _varint(len(raw)) + raw


def _field_str(fn: int, text: str) -> bytes:
    return _field_bytes(fn, text.encode("utf-8"))


def _build_user(*, uid: int, nickname: str, display_id: str = "", sec_uid: str = "") -> bytes:
    buf = _field_varint(1, uid) + _field_str(3, nickname)
    if display_id:
        buf += _field_str(38, display_id)
    if sec_uid:
        buf += _field_str(46, sec_uid)
    return buf


def _build_gift_struct(*, gift_id: int, name: str, diamond_count: int, describe: str = "") -> bytes:
    buf = _field_varint(5, gift_id) + _field_varint(12, diamond_count) + _field_str(16, name)
    if describe:
        buf += _field_str(2, describe)
    return buf


def _build_gift_response(
    *,
    msg_id: int,
    gift_id: int,
    gift_name: str,
    diamond_count: int,
    uid: int,
    nickname: str,
    display_id: str = "",
    group_count: int = 1,
    repeat_count: int = 1,
    combo_count: int = 1,
    repeat_end: int = 0,
    group_id: int = 0,
    use_gzip: bool = False,
    wrap_push_frame: bool = False,
) -> bytes:
    common = _field_varint(2, msg_id) + _field_str(7, f"送出 {gift_name}")
    user = _build_user(uid=uid, nickname=nickname, display_id=display_id)
    gs = _build_gift_struct(gift_id=gift_id, name=gift_name, diamond_count=diamond_count)
    body = (
        _field_bytes(1, common)
        + _field_varint(2, gift_id)
        + _field_varint(4, group_count)
        + _field_varint(5, repeat_count)
        + _field_varint(6, combo_count)
        + _field_bytes(7, user)
        + _field_varint(9, repeat_end)
        + _field_varint(11, group_id)
        + _field_bytes(15, gs)
    )
    msg = _field_str(1, "WebcastGiftMessage") + _field_bytes(2, body) + _field_varint(3, msg_id)
    payload = _field_bytes(1, msg)
    if use_gzip:
        payload = gzip.compress(payload)
    if wrap_push_frame:
        return _field_bytes(8, payload)
    return payload


class TestGiftStats(unittest.TestCase):
    def test_extract_ws_gzip_and_http_raw(self):
        raw_ws = _build_gift_response(
            msg_id=101, gift_id=463, gift_name="小心心", diamond_count=1,
            uid=1001, nickname="观众A", display_id="user_a",
            use_gzip=True, wrap_push_frame=True,
        )
        evs = gift_stats.extract_gift_events(raw_ws, from_push_frame=True)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].msg_id, "101")
        self.assertEqual(evs[0].gift_id, 463)
        self.assertEqual(evs[0].gift_name, "小心心")
        self.assertEqual(evs[0].diamond_count, 1)
        self.assertEqual(evs[0].display_id, "user_a")
        self.assertEqual(evs[0].nickname, "观众A")

        raw_http = _build_gift_response(
            msg_id=102, gift_id=2001, gift_name="棒棒糖", diamond_count=9,
            uid=1002, nickname="观众B", display_id="user_b",
            combo_count=3, group_id=999,
        )
        evs2 = gift_stats.extract_gift_events(raw_http, from_push_frame=False)
        self.assertEqual(len(evs2), 1)
        self.assertEqual(evs2[0].combo_count, 3)
        self.assertEqual(evs2[0].group_id, 999)

    def test_corrupt_and_non_gift_frames_safe(self):
        self.assertEqual(gift_stats.extract_gift_events(b"", from_push_frame=True), [])
        self.assertEqual(gift_stats.extract_gift_events(b"\xff\xff\xff\x01\x02", from_push_frame=False), [])
        non_gift = _field_bytes(1, _field_str(1, "WebcastChatMessage") + _field_bytes(2, b"\x08\x01"))
        self.assertEqual(gift_stats.extract_gift_events(non_gift, from_push_frame=False), [])

    def test_combo_dedup_multi_unit_catalog_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "room-gifts.sqlite3"
            log_dir = Path(tmp) / "gift-stats"
            fake_chat = type("C", (), {
                "gift_catalog": {"棒棒糖": {gift_alert.Gift("棒棒糖", 2001, 9)}}
            })()
            rec = gift_stats.GiftStatsRecorder("41936537131", fake_chat, db_path=db, log_dir=log_dir)
            base_ts = 1798440000.0  # 2026-12-28 14:40:00+08:00

            def ev(**kw):
                defaults = dict(
                    msg_id="m0", gift_id=463, gift_name="小心心", diamond_count=1,
                    group_count=1, repeat_count=1, combo_count=1, repeat_end=0, group_id=0,
                    fan_ticket_count=0, uid="1001", short_id="", display_id="alice", sec_uid="",
                    nickname="爱丽丝", describe="",
                )
                defaults.update(kw)
                return gift_stats.RoomGiftEvent(**defaults)

            # 1. Single gift (repeat_end=0) recorded immediately
            self.assertEqual(rec.on_event(ev(msg_id="s1"), source="ws", now=base_ts), 1)
            # Duplicate msg_id over HTTP ignored
            self.assertEqual(rec.on_event(ev(msg_id="s1"), source="http", now=base_ts), 0)

            # 2. Combo streak: 1 -> 2 -> 5 -> 5(repeat_end=1) = total 5
            self.assertEqual(rec.on_event(ev(msg_id="c1", group_id=77, combo_count=1, repeat_count=1), now=base_ts), 1)
            self.assertEqual(rec.on_event(ev(msg_id="c2", group_id=77, combo_count=2, repeat_count=2), now=base_ts), 1)
            self.assertEqual(rec.on_event(ev(msg_id="c3", group_id=77, combo_count=5, repeat_count=5), now=base_ts), 3)
            self.assertEqual(rec.on_event(ev(msg_id="c4", group_id=77, combo_count=5, repeat_count=5, repeat_end=1), now=base_ts), 0)

            # 3. Multi-unit tap (group_count=10, combo_count=1 -> 2) with catalog price override (0 -> 9)
            self.assertEqual(rec.on_event(ev(
                msg_id="b1", gift_id=2001, gift_name="旧名", diamond_count=0,
                group_count=10, combo_count=1, repeat_count=1, group_id=88,
                uid="1002", display_id="bob", nickname="鲍勃",
            ), now=base_ts), 10)
            self.assertEqual(rec.on_event(ev(
                msg_id="b2", gift_id=2001, gift_name="旧名", diamond_count=0,
                group_count=10, combo_count=2, repeat_count=2, group_id=88, repeat_end=1,
                uid="1002", display_id="bob", nickname="鲍勃",
            ), now=base_ts), 10)

            summary = gift_stats.summarize(day="2026-12-28", room="41936537131", db_path=db)
            self.assertEqual(summary["unique_senders"], 2)
            self.assertEqual(summary["total_count"], 26)
            self.assertEqual(summary["total_diamonds"], 6 * 1 + 20 * 9)  # 186

            # Top gift should be 棒棒糖 (180 diamonds)
            self.assertEqual(summary["gifts"][0]["gift_name"], "棒棒糖")
            self.assertEqual(summary["gifts"][0]["count"], 20)
            self.assertEqual(summary["gifts"][0]["diamonds"], 180)
            # Top sender should be bob (180 diamonds)
            self.assertEqual(summary["senders"][0]["display_id"], "bob")
            self.assertEqual(summary["senders"][0]["gifts_breakdown"], "棒棒糖×20")
            self.assertEqual(summary["senders"][1]["display_id"], "alice")
            self.assertEqual(summary["senders"][1]["gifts_breakdown"], "小心心×6")

            text = gift_stats.format_summary(summary)
            self.assertIn("186 钻", text)
            self.assertIn("鲍勃(@bob)", text)
            self.assertIn("爱丽丝(@alice)", text)

            log_file = log_dir / "2026-12-28_41936537131.log"
            self.assertTrue(log_file.exists())
            self.assertIn("棒棒糖 × 10（90 钻）", log_file.read_text(encoding="utf-8"))

            self.assertIn("2 位观众", rec.session_line())
            self.assertIn("186 钻", rec.session_line())

    def test_since_ts_isolation_and_cross_midnight(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "room-gifts.sqlite3"
            log_dir = Path(tmp) / "gift-stats"
            rec = gift_stats.GiftStatsRecorder("41936537131", db_path=db, log_dir=log_dir)

            # 2026-12-28 10:00:00+08:00 (earlier session)
            ts_morning = 1798423200.0
            # 2026-12-28 23:50:00+08:00 (late session start)
            ts_late = 1798473000.0
            # 2026-12-29 00:10:00+08:00 (after midnight, same session)
            ts_next_day = 1798474200.0

            def ev(msg_id, uid, display_id, nick, price=10):
                return gift_stats.RoomGiftEvent(
                    msg_id=msg_id, gift_id=500, gift_name="星辰", diamond_count=price,
                    group_count=1, repeat_count=1, combo_count=1, repeat_end=1, group_id=0,
                    fan_ticket_count=0, uid=uid, short_id="", display_id=display_id, sec_uid="",
                    nickname=nick, describe="",
                )

            rec.on_event(ev("m1", "1", "u1", "早场观众", price=100), now=ts_morning)
            rec.on_event(ev("m2", "2", "u2", "晚场观众", price=20), now=ts_late)
            rec.on_event(ev("m3", "3", "u3", "跨零点观众", price=30), now=ts_next_day)

            session = gift_stats.summarize(room="41936537131", since_ts=ts_late, db_path=db)
            self.assertEqual(session["unique_senders"], 2)
            self.assertEqual(session["total_count"], 2)
            self.assertEqual(session["total_diamonds"], 50)

            title, body = gift_stats.format_telegram_report(
                "41936537131", since_ts=ts_late, end_ts=ts_next_day, db_path=db
            )
            self.assertIn("qi qi（41936537131）", title)
            self.assertIn("2026-12-28 23:50 ~ 2026-12-29 00:10", body)
            self.assertIn("50 钻", body)
            # Same-day end_ts report should include cumulative line when morning session exists
            _, body_same_day = gift_stats.format_telegram_report(
                "41936537131", since_ts=ts_late, end_ts=ts_late + 300, db_path=db
            )
            self.assertIn("今日累计：2 位送礼人 · 2 件 · 120 钻", body_same_day)

    def test_telegram_report_empty_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "room-gifts.sqlite3"
            log_dir = Path(tmp) / "gift-stats"
            ts = 1798440000.0
            title, body = gift_stats.format_telegram_report(
                "68518845364", since_ts=ts, end_ts=ts + 600, db_path=db
            )
            self.assertIn("期期（68518845364）", title)
            self.assertIn("本场暂未记录到收到礼物", body)
            self.assertNotIn("今日累计", body)

            rec = gift_stats.GiftStatsRecorder("68518845364", db_path=db, log_dir=log_dir)
            for i in range(100):
                rec.on_event(
                    gift_stats.RoomGiftEvent(
                        msg_id=f"big{i}", gift_id=100 + (i % 20),
                        gift_name=f"超级豪华定制礼物名称_{i % 20}",
                        diamond_count=100 + i, group_count=1, repeat_count=1,
                        combo_count=1, repeat_end=1, group_id=0, fan_ticket_count=0,
                        uid=str(10000 + i), short_id="", display_id=f"very_long_user_id_{i:03d}",
                        sec_uid="", nickname=f"非常长的观众昵称_{i:03d}_测试截断逻辑", describe="",
                    ),
                    now=ts + i,
                )
            _, long_body = gift_stats.format_telegram_report(
                "68518845364", since_ts=ts, end_ts=ts + 600, top=100, db_path=db
            )
            self.assertLessEqual(len(long_body), 3700)
            self.assertIn("完整明细请在本机运行 gift_stats.py 查看", long_body)

    def test_push_end_summary_gating_and_error_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "room-gifts.sqlite3"
            ts = 1798440000.0
            with patch("monitor.watch.notify", return_value=True) as mock_notify:
                # Preview mode (DRY_RUN=true) skips notify
                with patch.dict("os.environ", {"DRY_RUN": "true"}):
                    ok = asyncio.run(gift_stats.push_end_summary("41936537131", since_ts=ts, live=True, db_path=db))
                    self.assertFalse(ok)
                    mock_notify.assert_not_called()

                # live=False skips notify even when DRY_RUN=false
                with patch.dict("os.environ", {"DRY_RUN": "false"}):
                    ok = asyncio.run(gift_stats.push_end_summary("41936537131", since_ts=ts, live=False, db_path=db))
                    self.assertFalse(ok)
                    mock_notify.assert_not_called()

                # Formal mode sends via Telegram
                with patch.dict("os.environ", {"DRY_RUN": "false"}):
                    ok = asyncio.run(gift_stats.push_end_summary("41936537131", since_ts=ts, live=True, db_path=db))
                    self.assertTrue(ok)
                    mock_notify.assert_called_once()
                    args = mock_notify.call_args[0]
                    self.assertEqual(args[0], "Telegram")
                    self.assertIn("41936537131", args[1])
                    self.assertEqual(args[3], "https://live.douyin.com/41936537131")

            # Exceptions from notify are caught safely
            with patch("monitor.watch.notify", side_effect=RuntimeError("boom")):
                with patch.dict("os.environ", {"DRY_RUN": "false"}):
                    ok = asyncio.run(gift_stats.push_end_summary("41936537131", since_ts=ts, live=True, db_path=db))
                    self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
