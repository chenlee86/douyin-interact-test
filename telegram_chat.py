"""One Telegram reader per active room. Only owner mentions can post public chat."""
import asyncio
import os
import re
import time

import httpx

import verification
from monitor.watch import cfg


class TelegramInbox:
    def __init__(self, room, chat):
        self.room = room
        self.chat = chat
        self.owner = cfg.get("TG_APPROVER_ID", "")
        self.group = os.getenv("TG_CHAT_ID") or cfg.get("TG_CHAT_ID")
        self.token = os.getenv("TG_BOT_TOKEN") or cfg.get("TG_BOT_TOKEN")
        self.started = time.time()
        self.seen = set()
        self.pending = {}

    async def approval(self, message_id):
        answer = asyncio.get_running_loop().create_future()
        self.pending[message_id] = answer
        try:
            return await answer
        finally:
            self.pending.pop(message_id, None)

    def parse(self, msg, username):
        user = msg.get("from", {})
        mid = msg.get("message_id")
        if (not self.owner or not mid or mid in self.seen
                or str(msg.get("chat", {}).get("id")) != self.group
                or str(user.get("id")) != self.owner or user.get("is_bot") is not False
                or "sender_chat" in msg or "forward_origin" in msg or "via_bot" in msg
                or "edit_date" in msg or msg.get("date", 0) <= self.started):
            return
        text = msg.get("text", "").strip()
        answer = self.pending.get(msg.get("reply_to_message", {}).get("message_id"))
        if answer and not answer.done() and text in ("同意", "拒绝", "不同意", "取消"):
            self.seen.add(mid)
            answer.set_result(text == "同意")
            return
        command = re.fullmatch(r"(?:/send)?@" + re.escape(username) + r"\s*转发消息\s*[:：](.*)", text, re.I | re.S)
        if command and -5 <= time.time() - msg["date"] <= 30:
            self.seen.add(mid)
            return command[1].strip()

    async def forward(self, text, sent_at):
        if not text or len(text.splitlines()) != 1 or any(ord(ch) < 32 for ch in text):
            return "未提交，请填写一行弹幕内容。"
        chat = self.chat
        page = chat.page
        url = "https://live.douyin.com/" + self.room
        if (os.getenv("DRY_RUN", "true") != "false" or not chat.send_confirmed
                or chat.room_path != "/" + self.room or page.url.split("?")[0].rstrip("/") != url
                or await verification.required(page)
                or not any(c["name"] == "sessionid" for c in await page.context.cookies(url))
                or not await page.evaluate("""() => !/直播已结束|已下播|暂未开播/.test(document.body.innerText)
                    && [...document.querySelectorAll('video')].some(v => !v.paused && v.readyState >= 2)""")):
            return "未提交，直播、登录或验证状态异常。"
        if chat.ui_lock.locked() or time.time() - sent_at > 30:
            return "未提交，页面忙或消息已过期。"
        if not await chat.send_message(text):
            return "未提交，请检查弹幕框或直播状态。"
        if getattr(chat, "last_chat_status", "") == "本机聊天区已出现相同消息":
            return "已提交，本机看到了弹幕回显。"
        return "已按回车，未确认回显，不重发。"

    async def run(self):
        if not self.token or not self.group or not self.owner or not self.owner.isdecimal():
            print("Telegram 转发未启用，缺少机器人、群或审批账号")
            return
        async with httpx.AsyncClient(timeout=12, proxy=os.getenv("TG_PROXY") or cfg.get("TG_PROXY")) as client:
            async def api(method, **data):
                response = await client.post(f"https://api.telegram.org/bot{self.token}/{method}", json=data)
                response.raise_for_status()
                return response.json()["result"]

            username = None
            offset = None
            dedicated = False
            delay = 2
            while True:
                try:
                    if not username:
                        me = await api("getMe")
                        username = me["username"]
                        dedicated = str(me.get("id")) == cfg.get("TG_DEDICATED_BOT_ID")
                        print(f"Telegram 转发监听 · @{username} 转发消息：内容", flush=True)
                    # Only the configured dedicated bot may acknowledge incoming updates.
                    updates = await api("getUpdates", timeout=6, **({"offset": offset} if offset else {}))
                    if not dedicated and len(updates) == 100:
                        print("Telegram 共享收件队列已满，可能漏收新消息", flush=True)
                    for update in updates:
                        if dedicated and offset is not None and update["update_id"] < offset:
                            continue
                        msg = update.get("message", {})
                        text = self.parse(msg, username)
                        if dedicated:
                            offset = update["update_id"] + 1
                        if text is None:
                            continue
                        try:
                            status = await self.forward(text, msg["date"])
                        except Exception as exc:
                            status = f"提交状态未知，不重试（{type(exc).__name__}）。"
                        print(f"[{self.room}] Telegram 转发：{status}", flush=True)
                        await api("sendMessage", chat_id=self.group, text=f"SPICA 转发 · {self.room}\n{status}",
                                  reply_parameters={"message_id": msg["message_id"]})
                    delay = 2
                    if updates and not dedicated:
                        await asyncio.sleep(delay)
                except Exception as exc:
                    code = getattr(getattr(exc, "response", None), "status_code", None)
                    print("Telegram 收发异常", code or type(exc).__name__, "已提交的弹幕不会重发", flush=True)
                    delay = min(delay * 2, 30)
                    await asyncio.sleep(delay)
