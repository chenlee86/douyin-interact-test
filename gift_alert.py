"""严格解析礼物口令，通知与实际赠送分离。"""
import os
import re
import time
import unicodedata
from pathlib import Path

import httpx
from dotenv import dotenv_values

GIFTS = {"heart": ("小心心", 1), "badge": ("粉丝团灯牌", 1), "call": ("为你打call", 9)}
MODES = {"gemini": "Gemini 实时转写", "local": "本地单模型", "online": "在线单模型", "dual": "双模型一致"}
_next_alert = {}


def match(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[\s.,!。·、]+", "", text)
    if re.fullmatch(r"(?:hi|嗨)(?:spica|斯皮卡|斯派卡|斯派克)送我一?个礼物小心心", text):
        return "heart"
    if re.fullmatch(r"(?:spica|斯派克)(?:点|送)(?:一?个)?(?:粉丝团)?灯牌", text):
        return "badge"
    if re.fullmatch(r"(?:spica|斯派克)(?:为我|给我)打(?:一?个)?(?:call|扣)", text):
        return "call"


async def notify(room, key, mode, *, live, outcome=None):
    name, price = GIFTS[key]
    status = outcome or "仅提醒，未送礼、未扣钻。"
    body = (f"语音口令提醒 · {MODES[mode]}\n房间 {room}\n"
            f"{name} × 1（参考价 {price} 钻）\n{status}")
    print(body)
    if not live or os.getenv("DRY_RUN", "true").lower() != "false":
        return
    now = time.monotonic()
    if now < _next_alert.get((room,key), 0):
        print("同一口令提醒冷却中")
        return
    _next_alert[room,key] = now + 60
    try:
        cfg = dotenv_values(Path(__file__).resolve().parent / "monitor" / ".env")
        token = os.getenv("TG_BOT_TOKEN") or cfg["TG_BOT_TOKEN"]
        group = os.getenv("TG_CHAT_ID") or cfg["TG_CHAT_ID"]
        async with httpx.AsyncClient(timeout=6, proxy=os.getenv("TG_PROXY") or cfg.get("TG_PROXY")) as client:
            r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                  json={"chat_id": group, "text": body})
            if r.is_success and r.json().get("ok"):
                print("Telegram 口令提醒已发送")
            else:
                print("Telegram 提醒失败", r.status_code)
    except Exception as exc:
        print("Telegram 提醒失败", type(exc).__name__)
