"""Passive live-room received gift and sender statistics (SQLite + daily log + CLI)."""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
from contextlib import closing
from datetime import datetime
import gzip
import os
from pathlib import Path
import sqlite3
import time
from typing import NamedTuple
from zoneinfo import ZoneInfo

from chat_gifts import _decode_str, _iter_fields, _parse_user

ROOT = Path(__file__).resolve().parent
DB = ROOT / ".local" / "room-gifts.sqlite3"
LOG_DIR = ROOT / "logs" / "gift-stats"
TZ = ZoneInfo("Asia/Shanghai")
ROOM_LABELS = {"41936537131": "qi qi", "68518845364": "期期"}
_COMBO_TTL = 180.0
_TG_BODY_LIMIT = 3600


class RoomGiftEvent(NamedTuple):
    msg_id: str
    gift_id: int
    gift_name: str
    diamond_count: int
    group_count: int
    repeat_count: int
    combo_count: int
    repeat_end: int
    group_id: int
    fan_ticket_count: int
    uid: str
    short_id: str
    display_id: str
    sec_uid: str
    nickname: str
    describe: str


def _parse_gift_struct(buf: bytes) -> dict:
    info = {"id": 0, "name": "", "describe": "", "diamond_count": 0}
    for fn, wt, val in _iter_fields(buf):
        if fn == 2 and wt == 2:
            info["describe"] = _decode_str(val)
        elif fn == 5 and wt == 0:
            info["id"] = int(val)
        elif fn == 12 and wt == 0:
            info["diamond_count"] = int(val)
        elif fn == 16 and wt == 2:
            info["name"] = _decode_str(val)
    return info


def extract_gift_events(raw: bytes, *, from_push_frame: bool) -> list[RoomGiftEvent]:
    if not raw:
        return []
    payload = None
    if from_push_frame:
        for fn, wt, val in _iter_fields(raw):
            if fn == 8 and wt == 2:
                payload = val
                break
        if not payload:
            return []
    else:
        payload = raw

    if payload[:2] == b"\x1f\x8b":
        try:
            payload = gzip.decompress(payload)
        except Exception:
            return []

    events: list[RoomGiftEvent] = []
    for fn, wt, msg_bytes in _iter_fields(payload):
        if fn != 1 or wt != 2:
            continue
        method = ""
        body = b""
        outer_msg_id = ""
        for mfn, mwt, mval in _iter_fields(msg_bytes):
            if mfn == 1 and mwt == 2:
                method = _decode_str(mval)
            elif mfn == 2 and mwt == 2:
                body = mval
            elif mfn == 3 and mwt == 0:
                outer_msg_id = str(mval)
        if method != "WebcastGiftMessage" or not body:
            continue

        common_msg_id = ""
        common_describe = ""
        gift_id = 0
        fan_ticket_count = 0
        group_count = 0
        repeat_count = 0
        combo_count = 0
        repeat_end = 0
        group_id = 0
        user = {"uid": "", "short_id": "", "display_id": "", "sec_uid": "", "nickname": ""}
        gift_info = {"id": 0, "name": "", "describe": "", "diamond_count": 0}

        for cfn, cwt, cval in _iter_fields(body):
            if cfn == 1 and cwt == 2:
                for cmfn, cmwt, cmval in _iter_fields(cval):
                    if cmfn == 2 and cmwt == 0:
                        common_msg_id = str(cmval)
                    elif cmfn == 7 and cmwt == 2:
                        common_describe = _decode_str(cmval)
            elif cfn == 2 and cwt == 0:
                gift_id = int(cval)
            elif cfn == 3 and cwt == 0:
                fan_ticket_count = int(cval)
            elif cfn == 4 and cwt == 0:
                group_count = int(cval)
            elif cfn == 5 and cwt == 0:
                repeat_count = int(cval)
            elif cfn == 6 and cwt == 0:
                combo_count = int(cval)
            elif cfn == 7 and cwt == 2:
                user = _parse_user(cval)
            elif cfn == 9 and cwt == 0:
                repeat_end = int(cval)
            elif cfn == 11 and cwt == 0:
                group_id = int(cval)
            elif cfn == 15 and cwt == 2:
                gift_info = _parse_gift_struct(cval)

        resolved_gid = gift_id or gift_info["id"]
        if resolved_gid <= 0 and not gift_info["name"]:
            continue
        gift_name = gift_info["name"] or gift_info["describe"] or common_describe or f"礼物#{resolved_gid}"
        events.append(RoomGiftEvent(
            msg_id=outer_msg_id or common_msg_id,
            gift_id=resolved_gid,
            gift_name=gift_name,
            diamond_count=max(0, int(gift_info["diamond_count"])),
            group_count=int(group_count),
            repeat_count=int(repeat_count),
            combo_count=int(combo_count),
            repeat_end=int(repeat_end),
            group_id=int(group_id),
            fan_ticket_count=int(fan_ticket_count),
            uid=user["uid"],
            short_id=user["short_id"],
            display_id=user["display_id"],
            sec_uid=user["sec_uid"],
            nickname=user["nickname"],
            describe=common_describe or gift_info["describe"],
        ))
    return events


def _init_db(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=3)) as con, con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS gift_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                day TEXT NOT NULL,
                room TEXT NOT NULL,
                source TEXT NOT NULL,
                msg_id TEXT NOT NULL,
                sender_key TEXT NOT NULL,
                display_id TEXT NOT NULL,
                uid TEXT NOT NULL,
                nickname TEXT NOT NULL,
                gift_id INTEGER NOT NULL,
                gift_name TEXT NOT NULL,
                unit_diamonds INTEGER NOT NULL,
                delta_count INTEGER NOT NULL,
                delta_diamonds INTEGER NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_gift_day_room ON gift_events(day, room)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_gift_sender ON gift_events(day, room, sender_key)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_gift_item ON gift_events(day, room, gift_id)")


def _sender_identity(ev: RoomGiftEvent) -> tuple[str, str, str, str]:
    display_id = (ev.display_id or "").strip().lstrip("@＠")
    uid = (ev.uid or ev.short_id or "").strip()
    sec_uid = (ev.sec_uid or "").strip()
    nickname = (ev.nickname or "").strip()
    if display_id:
        key = display_id.lower()
    elif uid:
        key = f"uid:{uid}"
    elif sec_uid:
        key = f"sec:{sec_uid}"
    elif nickname:
        key = f"nick:{nickname}"
    else:
        key = "unknown"
    return key, display_id, uid, nickname or key


def _catalog_lookup(catalog: dict | None, gift_id: int) -> tuple[str, int] | None:
    if not catalog or gift_id <= 0:
        return None
    for options in catalog.values():
        for gift in options:
            if getattr(gift, "id", 0) == gift_id:
                name = getattr(gift, "name", "") or ""
                price = int(getattr(gift, "price", 0) or 0)
                if name or price > 0:
                    return name, max(0, price)
    return None


class GiftStatsRecorder:
    """Tracks received gifts per live room with combo delta deduplication."""

    def __init__(self, room: str, chat=None, *, db_path: Path = DB, log_dir: Path = LOG_DIR):
        self.room = str(room)
        self.chat = chat
        self.db_path = Path(db_path)
        self.log_dir = Path(log_dir)
        self._seen_order: deque[str] = deque(maxlen=2000)
        self._seen_set: set[str] = set()
        self._combos: dict[tuple[str, int, str], tuple[int, float]] = {}
        self.session_count = 0
        self.session_diamonds = 0
        self.session_senders: set[str] = set()
        _init_db(self.db_path)

    def _remember_msg(self, msg_id: str) -> bool:
        if not msg_id:
            return True
        if msg_id in self._seen_set:
            return False
        if len(self._seen_order) == self._seen_order.maxlen:
            old = self._seen_order.popleft()
            self._seen_set.discard(old)
        self._seen_order.append(msg_id)
        self._seen_set.add(msg_id)
        return True

    def _prune_combos(self, now_mono: float):
        if len(self._combos) < 64:
            return
        cutoff = now_mono - _COMBO_TTL
        stale = [k for k, (_, ts) in self._combos.items() if ts < cutoff]
        for k in stale:
            self._combos.pop(k, None)

    def _resolve_gift(self, ev: RoomGiftEvent) -> tuple[str, int]:
        catalog = getattr(self.chat, "gift_catalog", None) if self.chat is not None else None
        hit = _catalog_lookup(catalog, ev.gift_id)
        if hit:
            cat_name, cat_price = hit
            name = cat_name or ev.gift_name
            price = cat_price if cat_price > 0 else ev.diamond_count
            return name, max(0, price)
        return ev.gift_name, max(0, ev.diamond_count)

    def on_event(self, ev: RoomGiftEvent, *, source: str = "ws", now: float | None = None) -> int:
        if not isinstance(ev, RoomGiftEvent):
            return 0
        if not self._remember_msg(ev.msg_id):
            return 0

        now_wall = time.time() if now is None else float(now)
        now_mono = time.monotonic()
        self._prune_combos(now_mono)

        sender_key, display_id, uid, nickname = _sender_identity(ev)
        group_key = f"g:{ev.group_id}" if ev.group_id else f"m:{ev.msg_id or time.monotonic_ns()}"
        combo_key = (sender_key, ev.gift_id, group_key)

        current_total = max(ev.group_count, 1) * max(ev.combo_count, ev.repeat_count, 1)
        prev_total, _ = self._combos.get(combo_key, (0, now_mono))
        delta = current_total - prev_total

        if ev.repeat_end == 1:
            self._combos.pop(combo_key, None)
        elif delta > 0:
            self._combos[combo_key] = (current_total, now_mono)

        if delta <= 0:
            return 0

        gift_name, unit_diamonds = self._resolve_gift(ev)
        delta_diamonds = delta * unit_diamonds
        dt = datetime.fromtimestamp(now_wall, TZ)
        day = dt.date().isoformat()

        try:
            with closing(sqlite3.connect(self.db_path, timeout=3)) as con, con:
                con.execute(
                    """
                    INSERT INTO gift_events(
                        ts, day, room, source, msg_id,
                        sender_key, display_id, uid, nickname,
                        gift_id, gift_name, unit_diamonds, delta_count, delta_diamonds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_wall, day, self.room, source, ev.msg_id,
                        sender_key, display_id, uid, nickname,
                        ev.gift_id, gift_name, unit_diamonds, delta, delta_diamonds,
                    ),
                )
        except sqlite3.Error as exc:
            print(f"[{self.room}] 礼物统计写库失败: {type(exc).__name__}", flush=True)
            return 0

        self.session_count += delta
        self.session_diamonds += delta_diamonds
        self.session_senders.add(sender_key)

        who = f"{nickname}(@{display_id})" if display_id else nickname
        price_note = f"{delta_diamonds:,} 钻" if unit_diamonds > 0 else "单价未知"
        line = f"{dt:%H:%M:%S} [{source}] {who} 送出 {gift_name} × {delta}（{price_note}）"
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with (self.log_dir / f"{day}_{self.room}.log").open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        return delta

    def session_line(self) -> str:
        return (
            f"[{self.room}] 本场收到礼物统计：{len(self.session_senders)} 位观众，"
            f"共 {self.session_count:,} 件，{self.session_diamonds:,} 钻"
        )


def summarize(
    *,
    day: str | None = None,
    room: str | None = None,
    top: int = 20,
    since_ts: float | None = None,
    db_path: Path = DB,
) -> dict:
    target_day = day or (
        datetime.fromtimestamp(float(since_ts), TZ).date().isoformat()
        if since_ts is not None
        else datetime.now(TZ).date().isoformat()
    )
    path = Path(db_path)
    result = {
        "day": target_day,
        "room": room or "全部房间",
        "total_count": 0,
        "total_diamonds": 0,
        "unique_senders": 0,
        "event_rows": 0,
        "gifts": [],
        "senders": [],
    }
    if not path.exists():
        return result

    if since_ts is not None:
        where = ["ts >= ?"]
        params: list = [float(since_ts)]
    else:
        where = ["day = ?"]
        params = [target_day]
    if room:
        where.append("room = ?")
        params.append(str(room))
    clause = " AND ".join(where)

    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        has_table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gift_events'"
        ).fetchone()
        if not has_table:
            return result

        totals = con.execute(
            f"""
            SELECT COALESCE(SUM(delta_count), 0),
                   COALESCE(SUM(delta_diamonds), 0),
                   COUNT(DISTINCT sender_key),
                   COUNT(*)
            FROM gift_events
            WHERE {clause}
            """,
            params,
        ).fetchone()
        result["total_count"] = int(totals[0] or 0)
        result["total_diamonds"] = int(totals[1] or 0)
        result["unique_senders"] = int(totals[2] or 0)
        result["event_rows"] = int(totals[3] or 0)

        gift_rows = con.execute(
            f"""
            SELECT gift_id,
                   MAX(gift_name) AS gift_name,
                   MAX(unit_diamonds) AS unit_diamonds,
                   SUM(delta_count) AS cnt,
                   SUM(delta_diamonds) AS diamonds,
                   COUNT(DISTINCT sender_key) AS senders
            FROM gift_events
            WHERE {clause}
            GROUP BY gift_id
            ORDER BY diamonds DESC, cnt DESC, gift_name ASC
            LIMIT ?
            """,
            [*params, max(1, int(top))],
        ).fetchall()
        result["gifts"] = [
            {
                "gift_id": r[0],
                "gift_name": r[1],
                "unit_diamonds": r[2],
                "count": int(r[3] or 0),
                "diamonds": int(r[4] or 0),
                "senders": int(r[5] or 0),
            }
            for r in gift_rows
        ]

        sender_rows = con.execute(
            f"""
            SELECT sender_key,
                   MAX(nickname) AS nickname,
                   MAX(display_id) AS display_id,
                   SUM(delta_count) AS cnt,
                   SUM(delta_diamonds) AS diamonds
            FROM gift_events
            WHERE {clause}
            GROUP BY sender_key
            ORDER BY diamonds DESC, cnt DESC, sender_key ASC
            LIMIT ?
            """,
            [*params, max(1, int(top))],
        ).fetchall()

        senders = []
        for sk, nick, did, cnt, diamonds in sender_rows:
            breakdown_rows = con.execute(
                f"""
                SELECT MAX(gift_name) AS gname,
                       SUM(delta_count) AS gcnt,
                       SUM(delta_diamonds) AS gdia
                FROM gift_events
                WHERE {clause} AND sender_key = ?
                GROUP BY gift_id
                ORDER BY gdia DESC, gcnt DESC, gname ASC
                """,
                [*params, sk],
            ).fetchall()
            breakdown = "、".join(f"{gname}×{int(gcnt)}" for gname, gcnt, _ in breakdown_rows)
            senders.append({
                "sender_key": sk,
                "nickname": nick,
                "display_id": did,
                "count": int(cnt or 0),
                "diamonds": int(diamonds or 0),
                "gifts_breakdown": breakdown,
            })
        result["senders"] = senders
    return result


def format_summary(data: dict) -> str:
    header = f"直播间收到礼物统计 · {data['day']} · {data['room']}"
    if data["event_rows"] == 0:
        return f"{header}\n暂无收到礼物记录"
    lines = [
        header,
        f"总计：{data['unique_senders']} 位送礼人 · {data['total_count']:,} 件礼物 · {data['total_diamonds']:,} 钻",
    ]
    if data["gifts"]:
        lines.append("\n【礼物排行】")
        for idx, g in enumerate(data["gifts"], 1):
            unit = f"{g['unit_diamonds']:,}钻/件" if g["unit_diamonds"] > 0 else "单价未知"
            lines.append(
                f"  {idx}. {g['gift_name']}（{unit}）× {g['count']:,} = {g['diamonds']:,} 钻（{g['senders']} 人）"
            )
    if data["senders"]:
        lines.append("\n【送礼人排行】")
        for idx, s in enumerate(data["senders"], 1):
            who = f"{s['nickname']}(@{s['display_id']})" if s["display_id"] else s["nickname"]
            lines.append(
                f"  {idx}. {who}：{s['diamonds']:,} 钻 / {s['count']:,} 件 · {s['gifts_breakdown']}"
            )
    return "\n".join(lines)


def format_telegram_report(
    room: str,
    *,
    since_ts: float,
    end_ts: float | None = None,
    top: int = 20,
    db_path: Path = DB,
) -> tuple[str, str]:
    room_s = str(room)
    label = ROOM_LABELS.get(room_s, room_s)
    title = f"SPICA 下播礼物统计 · {label}（{room_s}）"

    start_dt = datetime.fromtimestamp(float(since_ts), TZ)
    end_val = time.time() if end_ts is None else float(end_ts)
    end_dt = datetime.fromtimestamp(end_val, TZ)
    if start_dt.date() == end_dt.date():
        window = f"{start_dt:%Y-%m-%d %H:%M} ~ {end_dt:%H:%M}"
    else:
        window = f"{start_dt:%Y-%m-%d %H:%M} ~ {end_dt:%Y-%m-%d %H:%M}"

    session = summarize(room=room_s, top=top, since_ts=since_ts, db_path=db_path)
    lines = [f"时段：{window}（北京时间）"]
    if session["event_rows"] == 0:
        lines.append("本场暂未记录到收到礼物")
    else:
        lines.append(
            f"本场总计：{session['unique_senders']} 位送礼人 · "
            f"{session['total_count']:,} 件 · {session['total_diamonds']:,} 钻"
        )
        if session["gifts"]:
            lines.append("\n【本场礼物排行】")
            for idx, g in enumerate(session["gifts"][:15], 1):
                unit = f"{g['unit_diamonds']:,}钻/件" if g["unit_diamonds"] > 0 else "单价未知"
                lines.append(
                    f"{idx}. {g['gift_name']}（{unit}）× {g['count']:,} = {g['diamonds']:,} 钻（{g['senders']} 人）"
                )
        if session["senders"]:
            lines.append("\n【本场送礼人排行】")
            for idx, s in enumerate(session["senders"][: max(1, int(top))], 1):
                who = f"{s['nickname']}(@{s['display_id']})" if s["display_id"] else s["nickname"]
                lines.append(
                    f"{idx}. {who}：{s['diamonds']:,} 钻 / {s['count']:,} 件 · {s['gifts_breakdown']}"
                )

    today_day = end_dt.date().isoformat()
    daily = summarize(day=today_day, room=room_s, top=1, db_path=db_path)
    if daily["total_diamonds"] > session["total_diamonds"] or daily["total_count"] > session["total_count"]:
        lines.append(
            f"\n今日累计：{daily['unique_senders']} 位送礼人 · "
            f"{daily['total_count']:,} 件 · {daily['total_diamonds']:,} 钻"
        )

    body = "\n".join(lines)
    if len(body) > _TG_BODY_LIMIT:
        suffix = "\n...（完整明细请在本机运行 gift_stats.py 查看）"
        keep = _TG_BODY_LIMIT - len(suffix)
        cut = body.rfind("\n", 0, keep)
        body = (body[:cut] if cut > 0 else body[:keep]) + suffix
    return title, body


async def push_end_summary(
    room: str,
    *,
    since_ts: float,
    live: bool,
    db_path: Path = DB,
) -> bool:
    room_s = str(room)
    title, body = format_telegram_report(room_s, since_ts=since_ts, db_path=db_path)
    summary_line = body.splitlines()[1] if len(body.splitlines()) > 1 else body
    print(f"[{room_s}] 下播礼物统计：{summary_line}", flush=True)
    if not live or os.getenv("DRY_RUN", "true").lower() != "false":
        print(f"[{room_s}] 预览或非正式模式，跳过下播 Telegram 推送", flush=True)
        return False
    try:
        from monitor import watch
        ok = bool(await asyncio.to_thread(
            watch.notify, "Telegram", title, body, f"https://live.douyin.com/{room_s}"
        ))
        print(f"[{room_s}] 下播礼物统计推送 Telegram：{'成功' if ok else '未成功'}", flush=True)
        return ok
    except Exception as exc:
        print(f"[{room_s}] 下播礼物统计推送异常: {type(exc).__name__}", flush=True)
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="查看抖音直播间收到的礼物与送礼人统计")
    parser.add_argument("--day", default=None, help="日期 YYYY-MM-DD（默认今日北京时间）")
    parser.add_argument("--room", default=None, help="房间号（默认全部房间）")
    parser.add_argument("--top", type=int, default=20, help="显示前 N 名（默认 20）")
    args = parser.parse_args(argv)
    print(format_summary(summarize(day=args.day, room=args.room, top=args.top)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
