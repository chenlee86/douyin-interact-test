"""严格解析礼物口令，通知与实际赠送分离。"""
import asyncio
import os
from typing import NamedTuple
import re
import time
import unicodedata

import httpx
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from monitor.watch import cfg

GIFTS = {"heart": "小心心", "badge": "粉丝团灯牌", "call": "为你打call"}
GIFT_WORDS = ("暮光恋人", "闪耀星辰", "浪漫圣诞夜")
MODES = {"gemini": "Gemini 实时转写", "local": "本地单模型", "online": "在线单模型", "dual": "双模型一致"}
_next_alert = {}


AUTO_MAX = 3000


class Gift(NamedTuple):
    name: str
    id: int
    price: int


def normalize(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"[\s.,!。·、]+", "", text)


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


class SuggestedGift(HallGift):
    """A phonetic or spelling suggestion always requires a spoken confirmation."""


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


def hall_match(name, catalog, hall):
    if not name:
        return "展馆未指定礼物"
    options = [g for g in hall if normalize(g.name) == name]
    exact = bool(options)
    if not options and (name.endswith(("吗", "么", "吧", "呢")) or re.match(r"[一二两三四五六七八九十0-9]+个", name)):
        return "gift:" + name
    if not options and not catalog.get(name) and re.fullmatch(r"[\u4e00-\u9fff]{2,16}", name):
        from pypinyin import lazy_pinyin
        sounds = lazy_pinyin(name)
        for gift in hall:
            target = normalize(gift.name)
            if len(name) != len(target):
                continue
            if lazy_pinyin(target) == sounds or (len(name) >= 3 and sum(a != b for a,b in zip(name,target)) == 1):
                options.append(gift)
    if len(options) != 1:
        return "gift:" + name
    gift = options[0]
    if hall[gift][0] is not False or gift_options(catalog, gift.name) != {gift}:
        return "gift:" + gift.name
    return gift if exact else SuggestedGift(*gift)


def normalize_command(text):
    return re.sub(r"^((?:hi|嗨)?)(?:spika|spiker?|spider)(?![a-z0-9_])", r"\1spica", normalize(text))


def match(text, catalog=None, hall=None):
    text = normalize_command(text)
    if re.search(r"不行|别送|不要送|不用送|算了|取消", text):
        return None
    # Only a complete, single-item command can create a payable quote.
    call = r"(?:hi|嗨)?(?:spica|斯皮卡|斯派卡|斯派克|思必卡)"
    indirect = re.fullmatch(
        call + r"(?:(?:你)?(?:能不能|可以|能)(?:带我看(?:看)?|让我(?:看看|见识一下))|我想(?:看看|要))"
        r"(?:[一1]?个)?(礼物)?(.+?)(?:吗|嘛|吧|呢)?[?]?", text)
    if indirect:
        name = indirect[2]
        options = gift_options(catalog or {}, name)
        if len(options) == 1:
            gift = next(iter(options))
            if gift.id > 0 and gift.price > 0:
                return IndirectGift(*gift)
        if name in (catalog or {}) or name in GIFT_WORDS or indirect[1]:
            return "gift:" + name
        return None
    order = re.fullmatch(call + r"(?:送我|给我送)[一1]?个(?:礼物)?(.+)", text)
    exhibition = re.fullmatch(
        call + r"(?:请)?(?:(?:送我|给我送|帮我点亮|给我点亮|点亮)(?:[一1]?个)?(?:礼物)?"
        r"展馆(?:里面|里)?(?:的)?|(?:礼物)?展馆(?:里面|里)?(?:还差|差|缺|还缺))"
        r"(?:[一1]?个)?(?:礼物)?(.*)", text)
    if exhibition:
        return hall_match(exhibition[1], catalog or {}, hall or {})
    if order and catalog:
        options = gift_options(catalog, order[1])
        if order[1] == PINNED_HEART.name and not options:
            return "gift:" + order[1]
        if len(options) == 1:
            gift = next(iter(options))
            if gift.id > 0 and gift.price > 0:
                return gift
        if not options and hall:
            return hall_match(order[1], catalog, hall)
    if re.fullmatch(r"(?:hi|嗨)(?:spica|斯皮卡|斯派卡|斯派克)送我一?个礼物小心心", text):
        return "heart"
    if re.fullmatch(r"(?:spica|斯派克)(?:点|送)(?:一?个)?(?:粉丝团)?灯牌", text):
        return "badge"
    if re.fullmatch(r"(?:spica|斯派克)(?:为我|给我)打(?:一?个)?(?:call|扣)", text):
        return "call"
    request = re.fullmatch(
        call + r"(?:能不能|可以|请)?"
        r"(?:送我|给我送|给我来|来)(?:[一1]?个)?(礼物)?(.+?)[?]?", text)
    if request:
        name = request[2]
        if name in GIFT_WORDS:
            return name
        if catalog is not None:
            for variant in (name, name.removesuffix("吗"), name.removesuffix("吧")):
                if variant in catalog:
                    return "gift:" + variant
            if request[1] and len(name) <= 24:
                return "gift:" + name


def describe(key, catalog):
    if isinstance(key, Gift):
        return f"{key.name} × 1 · {key.price} 钻"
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
    async def query(timeout):
        return await page.request.get(
            "https://www.douyin.com/webcast/wallet_api/get_exchange_income/",
            params={"account_type": "0", "aid": "1128"}, timeout=timeout, max_redirects=0)

    try:
        try:
            response = await query(5000)
        except (TimeoutError, PlaywrightTimeoutError):
            if not alert_only:
                raise
            print("提醒查询余额超时，重查一次，不触发送礼", flush=True)
            response = await query(3000)
        try:
            obj = await response.json() if response.ok else {}
            if obj.get("status_code") == 0:
                value = obj["data"]["user_money"]["diamond"]
                if type(value) is int and value >= 0:
                    return value
        finally:
            await response.dispose()
    except Exception as exc:
        print("余额查询失败", type(exc).__name__)
    return None


def voice_answer(text):
    text = normalize_command(text)
    if re.search(r"不要|别送|算了|取消|不用送|不送|不确定", text):
        return False
    if re.fullmatch(r"(?:spica|斯皮卡|斯派卡|斯派克|思必卡)?(?:确定送吧|确认赠送|确定要送)", text):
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
                f"直播间 {room}\n{gift.name} × 1，实际扣除 {gift.price:,} 钻\n"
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


async def notify(room, key, mode, *, live, chat, catalog, wait_voice=None):
    from auto_gifts import attempt, budget, permitted
    item = describe(key, catalog)
    body = f"礼物请求 · {MODES[mode]}\n房间 {room}\n{item}"
    hall = getattr(chat, "gift_exhibition", {})
    entries = [(g, progress) for g, progress in hall.items() if
               (g == key if isinstance(key, Gift) else normalize(g.name) == normalize(key.removeprefix("gift:")))]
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
                stop = "仅提醒，未送礼、未扣钻。"
            elif available is None or available < key.price:
                stop = "余额不足或无法确认，未赠送。"
            elif not budget(room, key):
                stop = "超出每日预算或仍在冷却，未赠送。"
            if stop:
                print(f"[{room}] {stop}", flush=True)
                await api("sendMessage", chat_id=group, text=body+"\n"+stop)
                return

            body += f"\n请求时今日剩余预算：{budget(room, key, remaining=True)} 钻"
            needs_voice = isinstance(key, (SuggestedGift, IndirectGift)) and key.price > AUTO_MAX
            if isinstance(key, IndirectGift):
                body += "\n委婉索礼，需主播确认。" if needs_voice else "\n委婉索礼，3000 钻内免确认。"
            elif isinstance(key, SuggestedGift):
                body += "\n谐音或错字候选，需主播确认。" if needs_voice else "\n谐音或错字候选，3000 钻内免确认。"
            approval_text = "60 秒内本机点同意，或群创建者直接回复本条「同意」。回复「拒绝」可取消。"
            notice = approval_text if key.price > AUTO_MAX else "小额免确认，正在核对礼物。"
            if needs_voice:
                notice = "等待主播语音确认，30 秒超时取消。"
            msg = await api("sendMessage", chat_id=group, text=body+"\n"+notice)

            async def status(text):
                await api("editMessageText", chat_id=group, message_id=msg["message_id"],
                          text=body+"\n"+text)

            deadline = 0
            channel = "小额免确认"
            if needs_voice:
                question = f"送1个{key.name}，{key.price}钻，确定请说“确定送吧”"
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
            if key.price > AUTO_MAX:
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
                deadline = time.monotonic() + 22
            async with chat.ui_lock:
                result = await attempt(chat, room, key, approved_until=deadline)
            print("礼物处理", result, flush=True)
            await status(channel + "\n" + result + f"\n今日剩余预算：{budget(room, key, remaining=True)} 钻")
            if permitted(chat, room, key):
                if result == "平台返回成功":
                    await chat.send_message(f"{key.name}送到啦～")
                else:
                    await chat.send_message("这次没确认送出，先不重复送啦")
    except Exception as exc:
        print("礼物通知或处理异常，不重试", type(exc).__name__)
