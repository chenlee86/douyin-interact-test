"""Explicit, one-utterance delivery to the existing notification destinations."""
import asyncio
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from monitor import watch

DB = Path(__file__).resolve().parent / ".local" / "voice-notify.sqlite3"
GAP = r"[\s.,，。!！、·:：]*"
NAME = r"(?:s[\s.·]*p[\s.·]*i[\s.·]*c[\s.·]*a|spika|spiker?|spider|[斯思司丝史施][皮匹比必派][卡咖喀克])"
PREFIX = re.compile(r"^\s*(?:hi|嗨|嘿|海)"+GAP+NAME+GAP+r"[帮幫]\s*我\s*[发發]\s*送\s*(?:信\s*息|消\s*息)",re.I)
INTENT = re.compile(r"[帮幫]\s*我\s*[发發]\s*送\s*(?:信\s*息|消\s*息)")


def is_request(text):
    return bool(INTENT.search(text or ""))


def extract(text):
    # Normalize only the command. Leave the original payload, e.g. C++ or 3+2, intact.
    normalized = "".join(chr(ord(c)-65248) if "！" <= c <= "～" else c for c in text)
    m = PREFIX.match(normalized)
    if not m:
        return ""
    body = text[m.end():].lstrip(" \t\r\n,，。:：、")
    if body.startswith(("+","＋")):
        body = body[1:].lstrip()
    body = body.strip()
    if len(body)>500 or not any(ch.isalnum() for ch in body):
        return ""
    return body


def reserve(room, body):
    now = time.time()
    cleaned = re.sub(r"[\W_]+","",unicodedata.normalize("NFKC",body).casefold())
    digest = sha256(cleaned.encode()).hexdigest()
    DB.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DB,timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS recent(room TEXT, digest TEXT, stamp REAL)")
        db.execute("DELETE FROM recent WHERE stamp<=?", (now-180,))
        if db.execute("SELECT 1 FROM recent WHERE room=? AND (digest=? OR stamp>?)",
                      (room,digest,now-15)).fetchone():
            return False
        db.execute("INSERT INTO recent VALUES(?,?,?)",(room,digest,now))
        return True


async def forward(room, text, *, live):
    body = extract(text)
    if not body:
        print("语音转达：请在同一句中说 HI SPICA 帮我发送信息和正文，最多 500 字",flush=True)
        return
    if not live or os.getenv("DRY_RUN","true").lower()!="false":
        print(f"语音转达：仅预览，未推送（{len(body)} 字）",flush=True)
        return
    try:
        if not reserve(room, body):
            print("语音转达：内容重复或间隔不足 15 秒，已跳过",flush=True)
            return
    except (OSError,sqlite3.Error):
        print("语音转达：无法记录去重状态，已跳过",flush=True)
        return
    title = f"SPICA 直播间语音转达 · {room}"
    url = "https://live.douyin.com/"+room
    results = await asyncio.gather(*(asyncio.to_thread(watch.notify,c,title,body,url)
                                     for c in watch.channels),return_exceptions=True)
    print("语音转达", *(c+(" 已受理" if ok is True else " 未确认") for c,ok in zip(watch.channels,results)),flush=True)
