"""Gemini reply provider limited to a verified Free Tier key and one model."""
import asyncio
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import logging
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import httpx

MODEL = "gemini-3.5-flash-lite"
URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
DB = Path(__file__).resolve().parent / ".local" / "gemini.sqlite3"
log = logging.getLogger(__name__)


def today():
    return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()


def ledger(day, action, limit):
    """Reserve before network I/O. Both rooms and concurrent processes share the cap."""
    DB.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DB, timeout=3)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("CREATE TABLE IF NOT EXISTS quota(day TEXT PRIMARY KEY, used INTEGER, blocked INTEGER)")
        con.execute("INSERT OR IGNORE INTO quota VALUES(?,0,0)", (day,))
        if action == "block":
            con.execute("UPDATE quota SET blocked=1 WHERE day=?", (day,))
        elif action == "reserve":
            updated = con.execute("UPDATE quota SET used=used+1 WHERE day=? AND blocked=0 AND (? IS NULL OR used<?)",
                                  (day, limit, limit))
            if updated.rowcount != 1:
                return None
        return con.execute("SELECT used,blocked FROM quota WHERE day=?", (day,)).fetchone()


class GeminiFreeProvider:
    def __init__(self, model):
        if model != MODEL:
            raise ValueError("免费模式禁止切换模型")
        setting = os.environ["GEMINI_DAILY_LIMIT"].strip().lower()
        self.limit = None if setting == "unlimited" else int(setting)
        if self.limit is not None and self.limit < 0:
            raise ValueError("每日上限应为非负整数或 unlimited")
        self.keyfile = Path(os.environ["GEMINI_KEY_FILE"])
        self.fingerprint = os.environ["GEMINI_KEY_SHA256"]
        self.stopped = None
        self._key()
        today()

    def _key(self):
        key = self.keyfile.read_text(encoding="utf-8-sig").strip()
        if not key or sha256(key.encode()).hexdigest() != self.fingerprint:
            raise ValueError("密钥已变更，需重新核对项目免费层")
        return key

    async def generate(self, prompt, system_prompt=None):
        try:
            day = today()
            if self.stopped == day:
                return ""
            key = self._key()
            usage = ledger(day, "reserve", self.limit)
            if usage is None:
                self.stopped = day
                log.warning("Gemini 已达上限或被限流，太平洋时间次日再启用")
                return ""
            limit = "本地不限次" if self.limit is None else f"上限 {self.limit} 次"
            print(f"Gemini 当日回复请求 {usage[0]} 次（{limit}）", flush=True)
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": 256, "candidateCount": 1, "temperature": 0.6},
            }
            if system_prompt:
                payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
            async with httpx.AsyncClient(timeout=12, follow_redirects=False, proxy=os.getenv("GEMINI_PROXY") or None) as client:
                response = await asyncio.wait_for(client.post(
                    URL, headers={"x-goog-api-key": key}, json=payload), timeout=18)
            if not response.is_success:
                try:
                    status = response.json()["error"]["status"]
                except (ValueError, KeyError, TypeError):
                    status = ""
                if response.status_code in (401, 402, 403, 429) or status == "RESOURCE_EXHAUSTED":
                    self.stopped = day
                    ledger(day, "block", self.limit)
                    log.warning("Gemini 配额或授权受限，已停止当天调用")
                log.warning("Gemini HTTP %d，无重试或备用接口", response.status_code)
                return ""
            item = response.json()["candidates"][0]
            if item.get("finishReason") != "STOP":
                return ""
            return "".join(p.get("text","") for p in item["content"]["parts"] if not p.get("thought")).strip()
        except Exception as exc:
            log.warning("Gemini 调用已跳过 (%s)", type(exc).__name__)
            return ""
