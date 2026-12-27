"""Strict Douyin public-chat @bot gift trigger restricted by verified sender ID."""
import asyncio
from collections import deque
import gzip
import os
from pathlib import Path
import re
import time
from typing import NamedTuple

from dotenv import dotenv_values

import gift_alert
from gift_alert import Gift, HallGift, SUGGESTED_TYPES, gift_options, hall_match, normalize
import verification

ENV_FILE = Path(__file__).resolve().parent / ".env"
LOG_FILE = Path(__file__).resolve().parent / "logs" / "chat-gifts.log"

DEFAULT_MENTIONS = (
    "spica", "spika", "spiker", "spider",
    "机器人", "斯派克", "斯皮卡", "斯派卡", "斯迈克", "思必卡",
)

_CANCEL_RE = re.compile(r"不行|别送|不要送|不用送|算了|取消")
_MULTI_RE = re.compile(
    r"(?:[二两三四五六七八九十百千万]|[2-9]|[1-9]\d+)\s*(?:个|件|颗|朵|根|瓶|杯|只|张|份|次|发)|[x×*]\s*(?:[2-9]|[1-9]\d+)",
    re.I,
)
_UNIT_CLASS = r"[个件颗朵根瓶杯只张份]"
_UNIT_PREFIX_RE = re.compile(r"^(?:[一1]?\s*" + _UNIT_CLASS + r")?\s*(?:礼物)?\s*")
_EXHIBITION_RE = re.compile(
    r"(?:请)?(?:送礼|送我|给我送|送|帮我点亮|给我点亮|点亮)?\s*"
    r"(?:[一1]?\s*" + _UNIT_CLASS + r")?\s*(?:礼物)?展馆(?:里面|里)?(?:的|还差|差|缺|还缺)?\s*"
    r"(.+)"
)
_VERB_RE = re.compile(
    r"(?:请)?(?:送礼|送我|给我送|送|来|给我来|点亮|点)\s*[:：]?\s*"
    r"(.+)"
)
_HINT_RE = re.compile(r"送|点亮|展馆|小心心|棒棒糖|星光|暮光")

_FIBER_SCAN_JS = r"""() => {
  const out = [];
  const items = Array.from(document.querySelectorAll('#chatroom [class*="webcast-chatroom___item"], #chatroom [class*="item"]'));
  const slice = items.slice(-12);
  const str = v => (v === null || v === undefined) ? '' : String(v);
  const pickUser = obj => {
    if (!obj || typeof obj !== 'object') return null;
    const u = obj.user || obj;
    if (!u || typeof u !== 'object') return null;
    const hasId = ('display_id' in u) || ('displayId' in u) || ('sec_uid' in u) || ('secUid' in u) || ('id_str' in u) || ('idStr' in u);
    const hasName = ('nick_name' in u) || ('nickName' in u) || ('nickname' in u);
    if (!hasId || !hasName) return null;
    return u;
  };
  for (const el of slice) {
    const fk = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
    if (!fk) continue;
    let fiber = el[fk];
    let found = null;
    for (let hops = 0; fiber && hops < 12; hops++, fiber = fiber.return) {
      const props = fiber.memoizedProps || fiber.pendingProps;
      if (!props || typeof props !== 'object') continue;
      const candidates = [props.message, props.msg, props.data, props.item, props.chat, props];
      for (const c of candidates) {
        if (!c || typeof c !== 'object') continue;
        const payload = (c.payload && typeof c.payload === 'object') ? c.payload : c;
        const content = payload.content ?? c.content;
        if (typeof content !== 'string' || !content.trim()) continue;
        const u = pickUser(payload) || pickUser(c);
        if (!u) continue;
        const common = payload.common || c.common || {};
        found = {
          msg_id: str(payload.msg_id ?? payload.msgId ?? c.msg_id ?? c.msgId ?? common.msg_id ?? common.msgId ?? ''),
          uid: str(u.id_str ?? u.idStr ?? u.id ?? ''),
          short_id: str(u.short_id ?? u.shortId ?? ''),
          display_id: str(u.display_id ?? u.displayId ?? ''),
          sec_uid: str(u.sec_uid ?? u.secUid ?? ''),
          nickname: str(u.nick_name ?? u.nickName ?? u.nickname ?? ''),
          content: content.trim(),
        };
        break;
      }
      if (found) break;
    }
    if (found) out.push(found);
  }
  return out;
}"""


def log_chat_gift(room: str, message: str):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{room}] {message}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


class ChatEvent(NamedTuple):
    msg_id: str
    uid: str
    short_id: str
    display_id: str
    sec_uid: str
    nickname: str
    content: str


def _read_varint(buf: bytes, idx: int):
    shift = 0
    val = 0
    n = len(buf)
    while idx < n:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def _iter_fields(buf: bytes):
    idx = 0
    n = len(buf)
    while idx < n:
        try:
            tag, idx = _read_varint(buf, idx)
        except ValueError:
            return
        fn, wt = tag >> 3, tag & 7
        if fn == 0:
            return
        if wt == 0:
            try:
                val, idx = _read_varint(buf, idx)
            except ValueError:
                return
            yield fn, wt, val
        elif wt == 1:
            if idx + 8 > n:
                return
            yield fn, wt, buf[idx:idx + 8]
            idx += 8
        elif wt == 2:
            try:
                ln, idx = _read_varint(buf, idx)
            except ValueError:
                return
            if ln < 0 or idx + ln > n:
                return
            yield fn, wt, buf[idx:idx + ln]
            idx += ln
        elif wt == 5:
            if idx + 4 > n:
                return
            yield fn, wt, buf[idx:idx + 4]
            idx += 4
        else:
            return


def _decode_str(raw: bytes) -> str:
    return raw.decode("utf-8", "ignore").strip()


def _parse_user(buf: bytes) -> dict:
    info = {"uid": "", "short_id": "", "display_id": "", "sec_uid": "", "nickname": ""}
    for fn, wt, val in _iter_fields(buf):
        if fn == 1 and wt == 0:
            info["uid"] = str(val)
        elif fn == 2 and wt == 0:
            info["short_id"] = str(val)
        elif fn == 3 and wt == 2:
            info["nickname"] = _decode_str(val)
        elif fn == 38 and wt == 2:
            info["display_id"] = _decode_str(val)
        elif fn == 46 and wt == 2:
            info["sec_uid"] = _decode_str(val)
        elif fn == 1028 and wt == 2:
            id_str = _decode_str(val)
            if id_str:
                info["uid"] = id_str
    return info


def extract_chat_events(raw: bytes, *, from_push_frame: bool) -> list[ChatEvent]:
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

    events: list[ChatEvent] = []
    for fn, wt, msg_bytes in _iter_fields(payload):
        if fn != 1 or wt != 2:
            continue
        method = ""
        body = b""
        msg_id = ""
        for mfn, mwt, mval in _iter_fields(msg_bytes):
            if mfn == 1 and mwt == 2:
                method = _decode_str(mval)
            elif mfn == 2 and mwt == 2:
                body = mval
            elif mfn == 3 and mwt == 0:
                msg_id = str(mval)
        if method != "WebcastChatMessage" or not body:
            continue

        content = ""
        user = {"uid": "", "short_id": "", "display_id": "", "sec_uid": "", "nickname": ""}
        common_msg_id = ""
        for cfn, cwt, cval in _iter_fields(body):
            if cfn == 1 and cwt == 2:
                for cmfn, cmwt, cmval in _iter_fields(cval):
                    if cmfn == 2 and cmwt == 0:
                        common_msg_id = str(cmval)
                        break
            elif cfn == 2 and cwt == 2:
                user = _parse_user(cval)
            elif cfn == 3 and cwt == 2:
                content = _decode_str(cval)
        if not content:
            continue
        events.append(ChatEvent(
            msg_id=msg_id or common_msg_id,
            uid=user["uid"],
            short_id=user["short_id"],
            display_id=user["display_id"],
            sec_uid=user["sec_uid"],
            nickname=user["nickname"],
            content=content,
        ))
    return events


def _env_value(name: str) -> str:
    val = os.getenv(name)
    if val is not None:
        return val
    if ENV_FILE.exists():
        return str(dotenv_values(ENV_FILE).get(name) or "")
    return ""


def _split_ids(raw: str, *, lower: bool = False, strip_at: bool = False) -> frozenset[str]:
    items = []
    for part in re.split(r"[,;\s]+", raw or ""):
        token = part.strip()
        if strip_at:
            token = token.lstrip("@＠")
        if lower:
            token = token.lower()
        if token:
            items.append(token)
    return frozenset(items)


def allowed_senders() -> dict[str, frozenset[str]]:
    return {
        "display_ids": _split_ids(_env_value("GIFT_CHAT_ALLOW_DISPLAY_IDS"), lower=True, strip_at=True),
        "uids": _split_ids(_env_value("GIFT_CHAT_ALLOW_UIDS")),
        "sec_uids": _split_ids(_env_value("GIFT_CHAT_ALLOW_SEC_UIDS")),
    }


def sender_authorized(event: ChatEvent, allowed: dict[str, frozenset[str]] | None = None) -> str:
    """Strictly verify sender by stable Douyin identifiers. NEVER match nickname."""
    allow = allowed if allowed is not None else allowed_senders()
    display_id = (event.display_id or "").strip().lstrip("@＠")
    if display_id and display_id.lower() in allow["display_ids"]:
        return "@" + display_id
    if event.sec_uid and event.sec_uid in allow["sec_uids"]:
        return event.sec_uid[:12] + "..."
    if event.uid and event.uid in allow["uids"]:
        return event.uid
    if event.short_id and event.short_id in allow["uids"]:
        return event.short_id
    return ""


def extra_bot_mentions() -> tuple[str, ...]:
    raw = _env_value("GIFT_CHAT_BOT_MENTIONS")
    return tuple(part.strip().lstrip("@＠") for part in re.split(r"[,，;；]+", raw or "") if part.strip())


def strip_bot_mention(content: str, *, self_nickname: str = "", extra_mentions=()) -> str | None:
    text = (content or "").lstrip()
    if not text or text[0] not in ("@", "＠"):
        return None
    aliases = set(DEFAULT_MENTIONS)
    for item in extra_mentions or ():
        item = (item or "").strip().lstrip("@＠")
        if item:
            aliases.add(item)
    nick = (self_nickname or "").strip().lstrip("@＠")
    if nick:
        aliases.add(nick)
    body = text[1:]
    for alias in sorted(aliases, key=len, reverse=True):
        m = re.match(re.escape(alias) + r"(?=$|[\s:：,，、!！。])", body, re.I)
        if m:
            return body[m.end():].lstrip(" \t\r\n:：,，、!！。").strip()
    return None


def _exact_gift(raw_name: str, catalog: dict):
    base = normalize(raw_name)
    candidates = [base]
    trimmed = normalize(re.sub(r"[吗嘛吧呢呀啊哦?？!！。~～]+$", "", raw_name))
    if trimmed and trimmed != base:
        candidates.append(trimmed)
    for cand in candidates:
        if cand in ("粉丝团灯牌", "灯牌"):
            return "badge"
        opts = gift_options(catalog or {}, cand)
        if len(opts) == 1:
            gift = next(iter(opts))
            if gift.id > 0 and gift.price > 0:
                return gift
    return None


def _parse_gift_body(remainder: str, catalog: dict, hall: dict, *, allow_bare: bool):
    if not remainder:
        return None
    if _CANCEL_RE.search(remainder):
        return None
    if _MULTI_RE.search(remainder):
        return "multi:" + remainder[:24]

    exh = _EXHIBITION_RE.fullmatch(remainder)
    if exh:
        raw_name = exh.group(1).strip()
        stripped = _UNIT_PREFIX_RE.sub("", raw_name).strip()
        for cand in dict.fromkeys(c for c in (normalize(raw_name), normalize(stripped)) if c):
            res = hall_match(cand, catalog or {}, hall or {}, unlit_only=True)
            if isinstance(res, HallGift) and not isinstance(res, SUGGESTED_TYPES):
                return res
        name = normalize(stripped or raw_name)
        if not name:
            return None
        return "gift:" + name

    verb = _VERB_RE.fullmatch(remainder)
    if verb:
        raw_name = verb.group(1).strip()
        if not raw_name:
            return None
        exact = _exact_gift(raw_name, catalog)
        if exact is not None:
            return exact
        stripped = _UNIT_PREFIX_RE.sub("", raw_name).strip()
        if stripped and stripped != raw_name:
            exact = _exact_gift(stripped, catalog)
            if exact is not None:
                return exact
        fallback = stripped or raw_name
        return "gift:" + (normalize(fallback) or fallback[:24])

    if allow_bare:
        bare = re.sub(r"[?？!！。~～]+$", "", remainder).strip()
        if bare:
            exact = _exact_gift(bare, catalog)
            if exact is not None:
                return exact
    return None


def parse_chat_gift(content: str, catalog: dict, hall: dict, *, self_nickname: str = "", extra_mentions=()):
    remainder = strip_bot_mention(content, self_nickname=self_nickname, extra_mentions=extra_mentions)
    if remainder is not None:
        return _parse_gift_body(remainder, catalog, hall, allow_bare=True)

    text = (content or "").lstrip()
    if not text or text[0] not in ("@", "＠"):
        return None
    body = text[1:]

    # Bare '@' followed by whitespace and an explicit gift/exhibition verb (e.g. "@  送 棒棒糖").
    m_bare = re.match(r"[\s:：,，、!！。]+(.+)", body)
    if m_bare:
        return _parse_gift_body(m_bare.group(1).strip(), catalog, hall, allow_bare=False)

    # Single @<handle> followed by separator and explicit gift/exhibition verb.
    # Safe because callers strictly authorize the sender by displayId/uid/secUid first.
    m_any = re.match(r"[^\s:：,，、!！。]+[\s:：,，、!！。]+(.+)", body)
    if m_any:
        return _parse_gift_body(m_any.group(1).strip(), catalog, hall, allow_bare=False)
    return None


class ChatGiftBridge:
    def __init__(self, room: str, chat):
        self.room = room
        self.chat = chat
        self.allowed = allowed_senders()
        self.ready_at = time.monotonic() + 2.0
        self._seen_order: deque = deque(maxlen=500)
        self._seen_set: set = set()
        self._source_logged: set[str] = set()
        self._ignored_keys: set = set()
        self.tasks: set[asyncio.Task] = set()
        self.loop = asyncio.get_running_loop()

    @property
    def enabled(self) -> bool:
        return bool(self.allowed["display_ids"] or self.allowed["uids"] or self.allowed["sec_uids"])

    def _remember(self, key) -> bool:
        if key in self._seen_set:
            return False
        if len(self._seen_order) == self._seen_order.maxlen:
            old = self._seen_order.popleft()
            self._seen_set.discard(old)
        self._seen_order.append(key)
        self._seen_set.add(key)
        return True

    def on_event(self, event: ChatEvent, *, source: str = "ws"):
        if not self.enabled or time.monotonic() < self.ready_at:
            return
        if source not in self._source_logged:
            self._source_logged.add(source)
            did_status = "可用" if event.display_id else "为空"
            uid_status = "有" if (event.uid or event.short_id) else "无"
            sec_status = "有" if event.sec_uid else "无"
            log_chat_gift(
                self.room,
                f"公屏弹幕监听已收到消息 source={source} displayId={did_status} uid={uid_status} secUid={sec_status}",
            )
        dedup_key = event.msg_id or (event.uid, event.content, int(time.time() // 5))
        if not self._remember(dedup_key):
            return
        sender = sender_authorized(event, self.allowed)
        if not sender:
            if (("@" in event.content or "＠" in event.content)
                    and _HINT_RE.search(event.content)
                    and len(self._ignored_keys) < 10):
                hint_key = (event.uid, event.content[:16])
                if hint_key not in self._ignored_keys:
                    self._ignored_keys.add(hint_key)
                    did_note = "空" if not event.display_id else "不匹配"
                    sec_note = "有" if event.sec_uid else "无"
                    log_chat_gift(
                        self.room,
                        f"已忽略 @消息：auth=未通过 displayId={did_note} uid={event.uid or '无'} secUid={sec_note}",
                    )
            return

        nick = getattr(self.chat, "self_nickname", "")
        log_chat_gift(self.room, f"收到白名单消息 {sender}: {event.content[:60]}")
        key = parse_chat_gift(
            event.content,
            getattr(self.chat, "gift_catalog", {}),
            getattr(self.chat, "gift_exhibition", {}),
            self_nickname=nick,
            extra_mentions=extra_bot_mentions(),
        )
        if key is None:
            log_chat_gift(self.room, f"未匹配礼物口令（self_nickname={nick or '空'}）")
            return
        log_chat_gift(self.room, f"公屏送礼指令 {sender} -> {key}")
        task = self.loop.create_task(self._dispatch(key, sender))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _probe_self_nickname(self):
        if getattr(self.chat, "self_nickname", ""):
            return
        page = getattr(self.chat, "page", None)
        if not page or page.is_closed():
            return
        for url in (
            "https://live.douyin.com/webcast/user/me/",
            "https://www.douyin.com/passport/web/account/info/",
        ):
            try:
                resp = await page.request.get(url, timeout=3000)
                try:
                    if resp.ok:
                        obj = await resp.json()
                        data = obj.get("data") if isinstance(obj, dict) else None
                        if isinstance(data, dict):
                            nick = (data.get("nickname") or data.get("screen_name") or "").strip()
                            if nick:
                                self.chat.self_nickname = nick
                                log_chat_gift(self.room, f"已读取本机登录号昵称：{nick}")
                                return
                finally:
                    await resp.dispose()
            except Exception:
                continue

    async def run(self):
        if not self.enabled:
            return
        await self._probe_self_nickname()
        while True:
            try:
                page = getattr(self.chat, "page", None)
                if not page or page.is_closed():
                    return
                if getattr(self.chat, "room_path", None) == "/" + self.room:
                    rows = await page.evaluate(_FIBER_SCAN_JS)
                    for row in rows or ():
                        if not isinstance(row, dict) or not row.get("content"):
                            continue
                        ev = ChatEvent(
                            msg_id=str(row.get("msg_id") or ""),
                            uid=str(row.get("uid") or ""),
                            short_id=str(row.get("short_id") or ""),
                            display_id=str(row.get("display_id") or ""),
                            sec_uid=str(row.get("sec_uid") or ""),
                            nickname=str(row.get("nickname") or ""),
                            content=str(row.get("content") or ""),
                        )
                        self.on_event(ev, source="fiber")
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(1.5)

    async def _dispatch(self, key, sender: str):
        import auto_gifts
        chat = self.chat
        url = "https://live.douyin.com/" + self.room
        live = (
            self.room in auto_gifts.ROOMS
            and os.getenv("DRY_RUN", "true").lower() == "false"
            and getattr(chat, "send_confirmed", False)
            and chat.page.url.split("?")[0].rstrip("/") == url
            and not await verification.required(chat.page)
        )
        sender_label = sender
        notify_key = key
        if isinstance(key, str) and key.startswith("multi:"):
            notify_key = "gift:" + key.removeprefix("multi:")
            sender_label = f"{sender}（暂仅支持单次送 1 件）"
        await gift_alert.notify(
            self.room,
            notify_key,
            "chat",
            live=live,
            chat=chat,
            catalog=getattr(chat, "gift_catalog", {}),
            wait_voice=None,
            sender_label=sender_label,
        )

    async def close(self):
        pending = list(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.tasks.clear()
