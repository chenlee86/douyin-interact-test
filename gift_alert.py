"""严格解析礼物口令，通知与实际赠送分离。"""
import asyncio
from collections import Counter
from datetime import datetime
from difflib import SequenceMatcher
import os
from typing import NamedTuple
import re
import time
import unicodedata
from zoneinfo import ZoneInfo

import httpx
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from monitor.watch import cfg

GIFTS = {"heart": "小心心", "badge": "粉丝团灯牌", "call": "为你打call"}
GIFT_WORDS = ("暮光恋人", "闪耀星辰", "浪漫圣诞夜", "暮光星辰")
MODES = {"gemini": "Gemini 实时转写", "local": "本地单模型", "online": "在线单模型", "dual": "双模型一致", "chat": "公屏指令"}
_next_alert = {}


AUTO_MAX = 3000
MAX_MULTI_QTY = 10
GIFT_STEM_WINDOW = 4.0

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "俩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_QTY_RE = r"(?:[一二两俩三四五六七八九十百千万]+|\d+)?"


def parse_qty(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return 1
    if re.fullmatch(r"\d+", s):
        val = int(s)
        return val if val >= 1 else None
    if any(ch in s for ch in ("百", "千", "万")):
        return 100
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十")
        if len(parts) != 2:
            return None
        tens = 1 if parts[0] == "" else _CN_DIGITS.get(parts[0])
        ones = 0 if parts[1] == "" else _CN_DIGITS.get(parts[1])
        if tens is None or ones is None:
            return None
        val = tens * 10 + ones
        return val if val >= 1 else None
    if len(s) == 1 and s in _CN_DIGITS:
        val = _CN_DIGITS[s]
        return val if val >= 1 else None
    return None


class Gift(NamedTuple):
    name: str
    id: int
    price: int
    count: int = 1

    @property
    def total_price(self) -> int:
        return self.price * self.count

    def unit(self) -> "Gift":
        return Gift(self.name, self.id, self.price)

    def with_count(self, count: int) -> "Gift":
        return type(self)(self.name, self.id, self.price, count)


def normalize(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"[\s.,!。·、]+", "", text)


def active_gift_allowlist(*, now: float | None = None) -> tuple[str, ...]:
    raw = (os.getenv("GIFT_ALLOW_ONLY") or "").strip()
    if not raw:
        return ()
    limit_date = (os.getenv("GIFT_ALLOW_ONLY_DATE") or "").strip()
    if limit_date:
        ts = time.time() if now is None else now
        today_str = datetime.fromtimestamp(ts, ZoneInfo("Asia/Shanghai")).date().isoformat()
        if today_str != limit_date:
            return ()
    items = []
    for part in re.split(r"[,，;；\s]+", raw):
        name = normalize(part)
        if name and name not in items:
            items.append(name)
    return tuple(items)


def is_gift_restricted(gift, *, now: float | None = None) -> bool:
    allow = active_gift_allowlist(now=now)
    if not allow:
        return False
    if isinstance(gift, Gift):
        return normalize(gift.name) not in allow
    if isinstance(gift, str):
        if gift == "heart":
            return normalize("小心心") not in allow
        if gift.startswith("gift:"):
            return normalize(gift.removeprefix("gift:")) not in allow
        if gift.startswith("multi:"):
            return True
    return True


PINNED_HEART = Gift("小心心", 463, 1)


def gift_options(catalog, name):
    name = normalize(name)
    options = catalog.get(name, set())
    if name == PINNED_HEART.name:
        pinned = {g for g in options if g.id == PINNED_HEART.id}
        return pinned if pinned == {PINNED_HEART} else set()
    return options


def catalog_from(data):
    catalog = {}
    groups = [data.get("gifts") or []]
    for page in data.get("pages") or []:
        for field in ("gifts", "remaining_gifts", "lite_gifts"):
            groups.append(page.get(field) or [])
    for group in groups:
        for gift in group:
            if not isinstance(gift, dict) or not gift.get("name"):
                continue
            name, price = gift["name"], gift.get("diamond_count")
            gid = gift.get("id")
            catalog.setdefault(normalize(name), set()).add(Gift(
                name, gid if type(gid) is int else 0, price if type(price) is int else 0))
    return catalog


class IndirectGift(Gift):
    """An indirect request always needs the host's explicit confirmation."""


class HallGift(Gift):
    """A single item requested through the exhibition, gated by its latest status."""


class SuggestedGift(Gift):
    """A phonetic or fuzzy exhibition suggestion always requires a spoken confirmation."""


class SuggestedHallGift(HallGift):
    """A fuzzy exhibition suggestion gated by unlit status."""


SUGGESTED_TYPES = (SuggestedGift, SuggestedHallGift)


def exhibition_from(data):
    hall = {}
    for field in ("lighted_items", "unlighted_items", "lighted_rare_gifts", "unlighted_rare_gifts", "all_normal_items"):
        for row in data.get(field) or []:
            obj = row.get("gift") or row
            name, gid, price = obj.get("name"), obj.get("gift_id"), obj.get("diamond_count")
            if not name or type(gid) is not int or type(price) is not int or min(gid, price) <= 0:
                continue
            gift = HallGift(name, gid, price)
            lit = row.get("is_lighted")
            if type(lit) is not bool:
                lit = None if field == "all_normal_items" else field.startswith("lighted_")
            progress = (lit, row.get("received_count"), row.get("lighted_threshold"))
            if gift in hall and hall[gift][0] != lit:
                progress = (None, None, None)
            hall[gift] = progress
    return hall


def exhibition_quote(room, hall):
    lines = [f"展馆报价预览 · 房间 {room} · 仅供参考"]
    if not hall:
        return lines[0] + "\n暂无展馆礼物数据"
    total = 0
    complete = True
    for state, title in ((False, "未点亮"), (True, "已点亮"), (None, "状态未知")):
        items = [g for g in hall if hall[g][0] is state]
        if not items:
            continue
        lines.append(f"【{title} · {len(items)} 种】")
        for g in sorted(items, key=lambda gift: (gift.price, gift.name)):
            _, count, goal = hall[g]
            valid = type(count) is int and type(goal) is int and count >= 0 and goal > 0
            progress = f"{count}/{goal}" if valid else "未知"
            line = f"{g.name} · {g.price:,} 钻/件 · 进度 {progress}"
            if state is False and valid and goal > count:
                need = goal - count
                total += need * g.price
                line += f" · 还差 {need} 件，约 {need*g.price:,} 钻"
            elif state is not True:
                complete = False
                line += " · 待核实"
            lines.append(line)
    lines.append(f"全部点亮预计还需 {total:,} 钻" if complete else f"可计算部分还需 {total:,} 钻，未计待核实项")
    return "\n".join(lines)


def _fuzzy_pinyin(text):
    from pypinyin import lazy_pinyin
    out = []
    for syl in lazy_pinyin(text):
        for old, new in (("zh", "z"), ("ch", "c"), ("sh", "s")):
            if syl.startswith(old):
                syl = new + syl[len(old):]
                break
        for old, new in (("ing", "in"), ("eng", "en"), ("ang", "an")):
            if syl.endswith(old):
                syl = syl[:-len(old)] + new
                break
        out.append(syl)
    return out


def _dice(a, b):
    ca, cb = Counter(a), Counter(b)
    total = sum(ca.values()) + sum(cb.values())
    if not total:
        return 0.0
    return 2.0 * sum((ca & cb).values()) / total


def _hall_similarity(name, target):
    if {name, target} == {"小星星", "小心心"}:
        return 0.0
    py_a, py_b = _fuzzy_pinyin(name), _fuzzy_pinyin(target)
    char_seq = SequenceMatcher(None, name, target).ratio()
    char_bag = _dice(name, target)
    py_seq = SequenceMatcher(None, "".join(py_a), "".join(py_b)).ratio()
    py_bag = _dice(py_a, py_b)
    score = max(char_seq, py_seq, 0.5 * char_bag + 0.5 * py_bag)
    if len(name) == len(target):
        score += 0.05
    if min(len(name), len(target)) >= 2 and (name in target or target in name):
        score += 0.08
    return score


def hall_match(name, catalog, hall, *, unlit_only=True):
    if not name:
        return "展馆未指定礼物"
    options = [g for g in hall if normalize(g.name) == name]
    if options:
        if len(options) != 1:
            return "gift:" + name
        gift = options[0]
        if (unlit_only and hall[gift][0] is not False) or gift_options(catalog, gift.name) != {gift}:
            return "gift:" + gift.name
        return gift
    if name.endswith(("吗", "么", "吧", "呢")) or re.match(r"[一二两三四五六七八九十0-9]+" + _GIFT_UNIT, name):
        return "gift:" + name
    if not catalog.get(name) and re.fullmatch(r"[\u4e00-\u9fff0-9a-z]{2,16}", name):
        scored = []
        for gift in hall:
            if unlit_only and hall[gift][0] is not False:
                continue
            if gift_options(catalog, gift.name) != {gift}:
                continue
            score = _hall_similarity(name, normalize(gift.name))
            if score >= 0.62:
                scored.append((score, gift))
        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            top_score = scored[0][0]
            if len(scored) == 1 or top_score - scored[1][0] >= 0.05:
                gift = scored[0][1]
                return SuggestedHallGift(*gift) if unlit_only else SuggestedGift(*gift)
            if not unlit_only:
                tied = [g for s, g in scored if top_score - s < 0.05]
                unlit_tied = [g for g in tied if hall[g][0] is False]
                if len(unlit_tied) == 1:
                    return SuggestedGift(*unlit_tied[0])
    return "gift:" + name


def _match_hall_candidates(raw_candidates, catalog, hall, *, unlit_only=True):
    candidates = list(dict.fromkeys(normalize(c) for c in raw_candidates if normalize(c)))
    if not candidates or not hall:
        return None
    best = None
    best_score = -1.0
    tied = False
    for cand in candidates:
        res = hall_match(cand, catalog or {}, hall, unlit_only=unlit_only)
        if isinstance(res, HallGift) and not isinstance(res, SUGGESTED_TYPES):
            return res
        if isinstance(res, SUGGESTED_TYPES):
            score = _hall_similarity(cand, normalize(res.name))
            if best is None or score > best_score + 1e-9:
                best = res
                best_score = score
                tied = False
            elif abs(score - best_score) <= 1e-9 and res.unit() != best.unit():
                tied = True
    return None if tied else best


def normalize_command(text):
    return re.sub(r"^((?:hi|嗨)?)(?:spika|spiker?|spider)(?![a-z0-9_])", r"\1spica", normalize(text))


_GIFT_CALL = r"(?:hi|嗨)?(?:spica|斯皮卡|斯派卡|斯派克|斯迈克|思必卡)"
_GIFT_UNIT = r"[个颗件朵根瓶杯只张份]"
_GIFT_STEM_RE = re.compile(
    _GIFT_CALL
    + r"(?:"
    + r"(?:送我|给我送|送)" + _QTY_RE + _GIFT_UNIT + r"(?:礼物)?"
    + r"|(?:请)?(?:(?:送我|给我送|帮我点亮|给我点亮|点亮)(?:" + _QTY_RE + _GIFT_UNIT + r")?(?:礼物)?展馆(?:里面|里)?(?:的)?|(?:礼物)?展馆(?:里面|里)?(?:还差|差|缺|还缺))(?:" + _QTY_RE + _GIFT_UNIT + r")?(?:礼物)?"
    + r"|(?:(?:你)?(?:能不能|可以|能)(?:带我看(?:看)?|让我(?:看看|见识一下))|我想(?:看看|要))(?:" + _QTY_RE + _GIFT_UNIT + r")?(?:礼物)?"
    + r")$"
)


def gift_stem(text):
    norm = re.sub(r"(?<![a-z0-9_])(?:spika|spiker?|spider)(?![a-z0-9_])", "spica", normalize(text))
    if not norm or re.search(r"不行|别送|不要送|不用送|算了|取消", norm):
        return ""
    m = _GIFT_STEM_RE.search(norm)
    return m.group(0) if m else ""


def _resolve_catalog_name(raw_name, catalog, *, full_tail=""):
    if full_tail:
        opts = gift_options(catalog or {}, full_tail)
        if len(opts) == 1:
            g = next(iter(opts))
            if g.id > 0 and g.price > 0:
                return g
    stripped = raw_name.removeprefix("礼物")
    for cand in dict.fromkeys(c for c in (raw_name, stripped) if c):
        if cand == PINNED_HEART.name and not gift_options(catalog or {}, cand):
            return "gift:" + cand
        opts = gift_options(catalog or {}, cand)
        if len(opts) == 1:
            g = next(iter(opts))
            if g.id > 0 and g.price > 0:
                return g
    return None


def match(text, catalog=None, hall=None):
    text = normalize_command(text)
    if re.search(r"不行|别送|不要送|不用送|算了|取消", text):
        return None
    # Complete command supporting 1..MAX_MULTI_QTY items.
    call = _GIFT_CALL
    indirect = re.fullmatch(
        call + r"(?:(?:你)?(?:能不能|可以|能)(?:带我看(?:看)?|让我(?:看看|见识一下))|我想(?:看看|要))"
        r"(" + _QTY_RE + r")(" + _GIFT_UNIT + r")?(.+?)(?:吗|嘛|吧|呢)?[?]?", text)
    if indirect:
        qty_str, unit, raw_name = indirect[1], indirect[2] or "", indirect[3]
        qty = parse_qty(qty_str) if unit else 1
        if qty is None:
            return None
        stripped = raw_name.removeprefix("礼物")
        if qty > MAX_MULTI_QTY:
            return f"multi:{(stripped or raw_name)[:24]}×{qty}"
        full_tail = (qty_str + unit + raw_name) if (qty == 1 and unit) else ""
        resolved = _resolve_catalog_name(raw_name, catalog, full_tail=full_tail)
        if isinstance(resolved, Gift):
            return IndirectGift(resolved.name, resolved.id, resolved.price, qty)
        if isinstance(resolved, str):
            return resolved
        if hall:
            suggested = _match_hall_candidates([raw_name, stripped], catalog or {}, hall, unlit_only=False)
            if isinstance(suggested, Gift):
                return suggested.with_count(qty)
        if raw_name in (catalog or {}) or stripped in (catalog or {}) or stripped in GIFT_WORDS or raw_name.startswith("礼物"):
            return "gift:" + (stripped or raw_name)
        return None
    exhibition = re.fullmatch(
        call + r"(?:请)?(?:(?:送我|给我送|帮我点亮|给我点亮|点亮)(?:(" + _QTY_RE + r")(" + _GIFT_UNIT + r"))?(?:礼物)?"
        r"展馆(?:里面|里)?(?:的)?|(?:礼物)?展馆(?:里面|里)?(?:还差|差|缺|还缺))"
        r"(?:(" + _QTY_RE + r")(" + _GIFT_UNIT + r"))?(.*)", text)
    if exhibition:
        qty_str = exhibition[3] or exhibition[1] or ""
        unit = exhibition[4] or exhibition[2] or ""
        raw_name = exhibition[5]
        qty = parse_qty(qty_str) if unit else 1
        if qty is None:
            return None
        stripped = raw_name.removeprefix("礼物")
        if qty > MAX_MULTI_QTY:
            return f"multi:{(stripped or raw_name)[:24]}×{qty}"
        if not raw_name:
            return "展馆未指定礼物"
        if qty == 1 and unit:
            full_res = hall_match(qty_str + unit + raw_name, catalog or {}, hall or {}, unlit_only=True)
            if isinstance(full_res, HallGift) and not isinstance(full_res, SUGGESTED_TYPES):
                return full_res
        res = _match_hall_candidates([raw_name, stripped], catalog or {}, hall or {}, unlit_only=True)
        if isinstance(res, Gift):
            return res.with_count(qty)
        return "gift:" + (stripped or raw_name)
    order = re.fullmatch(
        call + r"(?:送我|给我送|送)(" + _QTY_RE + r")(" + _GIFT_UNIT + r")(.+)", text)
    if order:
        qty_str, unit, raw_name = order[1], order[2], order[3]
        qty = parse_qty(qty_str)
        if qty is None:
            return None
        stripped = raw_name.removeprefix("礼物")
        if qty > MAX_MULTI_QTY:
            return f"multi:{(stripped or raw_name)[:24]}×{qty}"
        if catalog:
            full_tail = (qty_str + unit + raw_name) if qty == 1 else ""
            resolved = _resolve_catalog_name(raw_name, catalog, full_tail=full_tail)
            if isinstance(resolved, Gift):
                return resolved.with_count(qty)
            if isinstance(resolved, str):
                return resolved
            if hall:
                hall_res = _match_hall_candidates([raw_name, stripped], catalog, hall, unlit_only=False)
                if isinstance(hall_res, Gift):
                    return hall_res.with_count(qty)
    if re.fullmatch(r"(?:hi|嗨)(?:spica|斯皮卡|斯派卡|斯派克)送我一?个礼物小心心", text):
        return "heart"
    if re.fullmatch(r"(?:spica|斯派克)(?:点|送)(?:一?个)?(?:粉丝团)?灯牌", text):
        return "badge"
    if re.fullmatch(r"(?:spica|斯派克)(?:为我|给我)打(?:一?个)?(?:call|扣)", text):
        return "call"
    request = re.fullmatch(
        call + r"(?:能不能|可以|请)?"
        r"(?:送我|给我送|送|给我来|来)(?:(" + _QTY_RE + r")(" + _GIFT_UNIT + r"))?(礼物)?(.+?)[?]?", text)
    if request:
        name = request[4]
        if name in GIFT_WORDS:
            return name
        if catalog is not None:
            for variant in (name, name.removesuffix("吗"), name.removesuffix("吧")):
                if variant in catalog:
                    return "gift:" + variant
            if request[3] and len(name) <= 24:
                return "gift:" + name


def describe(key, catalog):
    if isinstance(key, Gift):
        if key.count > 1:
            return f"{key.name} × {key.count} · 共 {key.total_price:,} 钻（单价 {key.price:,} 钻）"
        return f"{key.name} × 1 · {key.price} 钻"
    if isinstance(key, str) and key.startswith("multi:"):
        return f"{key.removeprefix('multi:')}（超过单次上限 {MAX_MULTI_QTY} 件，仅提醒，不赠送）"
    name = GIFTS.get(key, key.removeprefix("gift:"))
    options = gift_options(catalog, name)
    if normalize(name) == PINNED_HEART.name and not options:
        return "小心心 · 未核实固定 ID 463 的单价为 1 钻，仅提醒，不赠送。"
    prices = {g.price for g in options if g.price > 0}
    if options:
        name = min(g.name for g in options)
    if len(options) > 1:
        details = "、".join(f"ID {g.id}（{g.price} 钻）" if g.price > 0 else f"ID {g.id}（价格未知）"
                           for g in sorted(options))
        return f"{name} · 同名礼物无法唯一确定，仅提醒，不赠送。{details}"
    if not prices:
        return f"{name}（当前列表未确认价格）"
    return f"{name} · 单价 {next(iter(prices))} 钻"


async def balance(page, *, alert_only=False):
    attempts = (
        ("https://www.douyin.com/webcast/wallet_api/get_exchange_income/", 5000),
        ("https://live.douyin.com/webcast/wallet_api/get_exchange_income/", 4000),
        ("https://www.douyin.com/webcast/wallet_api/get_exchange_income/", 3000),
    )
    last_reason = "no_attempt"
    for idx, (url, timeout) in enumerate(attempts):
        response = None
        try:
            response = await page.request.get(
                url, params={"account_type": "0", "aid": "1128"}, timeout=timeout, max_redirects=0)
            if not response.ok:
                last_reason = f"HTTP_{response.status}"
                continue
            obj = await response.json()
            if obj.get("status_code") == 0:
                value = obj["data"]["user_money"]["diamond"]
                if type(value) is int and value >= 0:
                    return value
                last_reason = "invalid_value"
            else:
                last_reason = f"status_code_{obj.get('status_code')}"
        except (TimeoutError, PlaywrightTimeoutError) as exc:
            last_reason = type(exc).__name__
        except Exception as exc:
            last_reason = type(exc).__name__
        finally:
            if response is not None:
                try:
                    await response.dispose()
                except Exception:
                    pass
        if idx < len(attempts) - 1:
            await asyncio.sleep(0.3)
    print(f"余额查询失败: {last_reason}", flush=True)
    return None


def voice_answer(text):
    text = normalize_command(text)
    if re.search(r"不要|别送|算了|取消|不用送|不送|不确定|不是|不对", text):
        return False
    if re.fullmatch(r"(?:spica|斯皮卡|斯派卡|斯派克|斯迈克|思必卡)?(?:确定送吧|确认赠送|确定要送|就是这个送吧|是这个送吧|对送吧)", text):
        return True


async def owner_approval(inbox, message_id, room, gift, available):
    deadline = time.monotonic() + 60
    remote = None
    window = None
    choice = asyncio.get_running_loop().create_future()

    def choose(value):
        if not choice.done():
            choice.set_result(value)

    try:
        if inbox and inbox.owner:
            remote = asyncio.create_task(inbox.approval(message_id))
        try:
            import tkinter as tk
            from tkinter import ttk
            window = tk.Tk()
            window.title("SPICA · 确认实付")
            window.attributes("-topmost", True)
            window.protocol("WM_DELETE_WINDOW", lambda: choose(False))
            window.bind("<Escape>", lambda _: choose(False))
            ttk.Label(window, padding=18, text=(
                f"直播间 {room}\n{gift.name} × {gift.count}，实际扣除 {gift.total_price:,} 钻\n"
                f"查询时余额 {available:,} 钻\n60 秒内可在此处或 Telegram 确认。")).pack()
            ttk.Button(window, text="取消", command=lambda: choose(False)).pack(side="left", padx=15, pady=12)
            ttk.Button(window, text="同意赠送", command=lambda: choose(True)).pack(side="right", padx=15, pady=12)
        except Exception as exc:
            print("本机弹窗不可用", type(exc).__name__)
            if window:
                window.destroy()
                window = None

        while time.monotonic() < deadline:
            if window:
                window.update()
            if remote and remote.done():
                try:
                    accepted = remote.result()
                except Exception as exc:
                    print("Telegram 回传不可用，仅可本机确认", type(exc).__name__)
                    remote = None
                else:
                    if accepted and (not choice.done() or choice.result()) and time.monotonic() < deadline:
                        return "Telegram"
                    return None
            if choice.done():
                return "本机" if choice.result() and time.monotonic() < deadline else None
            if not window and not remote:
                return None
            await asyncio.sleep(.05)
    finally:
        if window:
            window.destroy()
        if remote:
            remote.cancel()
            await asyncio.gather(remote, return_exceptions=True)


async def notify(room, key, mode, *, live, chat, catalog, wait_voice=None, sender_label=""):
    from auto_gifts import attempt, budget, permitted
    item = describe(key, catalog)
    body = f"礼物请求 · {MODES[mode]}\n房间 {room}\n{item}"
    if sender_label:
        body += f"\n触发账号：{sender_label}"
    hall = getattr(chat, "gift_exhibition", {})
    entries = [(g, progress) for g, progress in hall.items() if
               (g == key.unit() if isinstance(key, Gift) else normalize(g.name) == normalize(key.removeprefix("gift:")))]
    for gift, (lit, count, goal) in entries:
        state = {True: "已点亮", False: "未点亮", None: "状态不明"}[lit]
        progress = f" {count}/{goal}" if type(count) is int and type(goal) is int else ""
        body += f"\n展馆 · {gift.name} {gift.price} 钻 · {state}{progress}"
    print(f"[{time.strftime('%H:%M:%S')}] {body}", flush=True)
    if not live or os.getenv("DRY_RUN","true").lower() != "false":
        return
    now = time.monotonic()
    cooldown = (room, normalize(key.name) if isinstance(key, Gift) else key)
    if now < _next_alert.get(cooldown, 0):
        print("同一口令提醒冷却中")
        return
    _next_alert[cooldown] = now + 60
    available = await balance(chat.page, alert_only=not isinstance(key, Gift))
    body += "\n请求时余额：" + (f"{available} 钻" if available is not None else "未能读取")
    token = os.getenv("TG_BOT_TOKEN") or cfg.get("TG_BOT_TOKEN")
    group = os.getenv("TG_CHAT_ID") or cfg.get("TG_CHAT_ID")
    if not token or not group:
        print("Telegram 未配置，未赠送")
        return
    try:
        async with httpx.AsyncClient(timeout=8, proxy=os.getenv("TG_PROXY") or cfg.get("TG_PROXY")) as client:
            async def api(method, **payload):
                response = await client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload)
                obj = response.json()
                if not response.is_success or not obj.get("ok"):
                    raise RuntimeError("Telegram 请求失败")
                return obj["result"]

            stop = ""
            if not isinstance(key, Gift) or not permitted(chat, room, key):
                if isinstance(key, Gift) and is_gift_restricted(key):
                    allowed_desc = "/".join(active_gift_allowlist())
                    stop = f"今日仅允许赠送{allowed_desc}，已转普通回复委婉拒绝，未送礼、未扣钻。"
                elif isinstance(key, Gift) and os.getenv("AUTO_VOICE_GIFTS", "false").lower() != "true":
                    stop = "当前送礼已锁定，已转普通回复委婉拒绝，未送礼、未扣钻。"
                else:
                    stop = "仅提醒，未送礼、未扣钻。"
                if available is not None:
                    if isinstance(key, Gift):
                        price = key.total_price if key.total_price > 0 else None
                    else:
                        name = GIFTS.get(key, key.removeprefix("gift:"))
                        prices = {g.price for g in gift_options(catalog, name) if g.price > 0}
                        price = next(iter(prices)) if len(prices) == 1 else None
                    if price and available < price:
                        stop = f"钻石不足，还缺 {price - available:,} 钻。{stop}"
            elif available is None:
                stop = "余额无法确认，未赠送。"
            elif available < key.total_price:
                stop = f"钻石不足，还缺 {key.total_price - available:,} 钻，未赠送。"
            elif not budget(room, key):
                stop = "超出每日预算或仍在冷却，未赠送。"
            if stop:
                print(f"[{room}] {stop}", flush=True)
                await api("sendMessage", chat_id=group, text=body+"\n"+stop)
                return

            body += f"\n请求时今日剩余预算：{budget(room, key, remaining=True)} 钻"
            needs_voice = isinstance(key, SUGGESTED_TYPES) or (isinstance(key, IndirectGift) and key.total_price > AUTO_MAX)
            if isinstance(key, IndirectGift):
                body += "\n委婉索礼，需主播确认。" if needs_voice else "\n委婉索礼，3000 钻内免确认。"
            elif isinstance(key, SUGGESTED_TYPES):
                body += "\n展馆相近名称候选，需主播确认。"
            approval_text = "60 秒内本机点同意，或群创建者直接回复本条「同意」。回复「拒绝」可取消。"
            notice = approval_text if key.total_price > AUTO_MAX else "小额免确认，正在核对礼物。"
            if needs_voice:
                notice = "等待主播语音确认，30 秒超时取消。"
            msg = await api("sendMessage", chat_id=group, text=body+"\n"+notice)

            async def status(text):
                await api("editMessageText", chat_id=group, message_id=msg["message_id"],
                          text=body+"\n"+text)

            deadline = 0
            channel = "小额免确认"
            if needs_voice:
                if isinstance(key, SUGGESTED_TYPES):
                    question = (
                        f"是不是展馆里的「{key.name}」×{key.count}（共{key.total_price}钻）？是的话说“确定送吧”"
                        if key.count > 1
                        else f"是不是展馆里的「{key.name}」？是的话说“确定送吧”"
                    )
                else:
                    question = (
                        f"送{key.count}个{key.name}，共{key.total_price}钻，确定请说“确定送吧”"
                        if key.count > 1
                        else f"送1个{key.name}，{key.price}钻，确定请说“确定送吧”"
                    )
                if not wait_voice or not await chat.send_message(question):
                    await status("确认弹幕未提交，未赠送。")
                    return
                if not await wait_voice():
                    await status("主播取消或未明确确认，未赠送。")
                    return
                if not permitted(chat, room, key):
                    await status("房间或礼物发生变化，未赠送。")
                    return
                channel = "主播已确认"
            if key.total_price > AUTO_MAX:
                if needs_voice:
                    await status("主播已确认，请回复下一条授权消息。")
                    msg = await api("sendMessage", chat_id=group, text=body+"\n主播已确认。"+approval_text)
                else:
                    channel = "准确匹配"
                via = await owner_approval(chat.inbox, msg["message_id"], room, key, available)
                if not via:
                    await status("未获授权或已取消，未赠送。")
                    return
                channel += f"，{via}已同意"
                deadline = time.monotonic() + (22 + 6 * (key.count - 1))
            async with chat.ui_lock:
                result = await attempt(chat, room, key, approved_until=deadline)
            print("礼物处理", result, flush=True)
            await status(channel + "\n" + result + f"\n今日剩余预算：{budget(room, key, remaining=True)} 钻")
            if permitted(chat, room, key, check_hall=False):
                if result == "平台返回成功":
                    msg_text = f"{key.name}×{key.count}送到啦～" if key.count > 1 else f"{key.name}送到啦～"
                    await chat.send_message(msg_text)
                elif result.startswith("部分送出"):
                    await chat.send_message("部分送出，其余未确认先不重复送啦")
                else:
                    await chat.send_message("这次没确认送出，先不重复送啦")
    except Exception as exc:
        print("礼物通知或处理异常，不重试", type(exc).__name__)
