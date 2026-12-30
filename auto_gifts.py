"""Single-card checkout for the two configured rooms."""
import asyncio
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import verification
from gift_alert import Gift, HallGift, balance, gift_options, is_gift_restricted, AUTO_MAX, MAX_MULTI_QTY
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOMS = {"10000000001": "host1", "10000000002": "主播2"}
NAMES = {"badge": ("粉丝团灯牌", "粉丝灯牌"), "heart": ("小心心",)}
DB = Path(__file__).resolve().parent / ".local" / "gift-budget.sqlite3"
DAILY_LIMIT = 40000
HEART_GAP = 60
BLOCKS = ("加入粉丝团","开通粉丝团","自动续费","自动点亮","直播已结束","已下播","余额不足",
          "请先登录","安全验证","确认支付","确认赠送","支付密码","钻石不足","请充值")
RETRYABLE_PREFIXES = (
    "无法确认礼物分类",
    "礼物卡片不唯一",
    "礼物名称或价格不符",
    "卡片或房间已变化",
    "送礼前状态发生变化",
)


def permitted(chat, room, kind, *, check_hall=True):
    if check_hall and isinstance(kind, HallGift) and chat.gift_exhibition.get(kind.unit(), (None,))[0] is not False:
        return False
    if isinstance(kind, Gift):
        base = kind.unit()
        enabled = (os.getenv("AUTO_VOICE_GIFTS") == "true" and kind.id > 0 and kind.price > 0
                   and 1 <= kind.count <= MAX_MULTI_QTY
                   and not is_gift_restricted(kind)
                   and gift_options(chat.gift_catalog, kind.name) == {base})
    else:
        enabled = kind in NAMES and os.getenv("AUTO_"+kind.upper(),"false").lower()=="true"
    return (room in ROOMS and enabled and os.getenv("DRY_RUN","true").lower()=="false"
            and getattr(chat,"send_confirmed",False)
            and getattr(chat,"room_path",None)=="/"+room
            and chat.page.url.split("?")[0].rstrip("/")=="https://live.douyin.com/"+room)


def budget(room, kind, *, reserve=False, remaining=False, count=None, skip_cooldown=False):
    """A click with no receipt consumes its full reservation. Never retry automatically."""
    quoted = isinstance(kind, Gift)
    if room not in ROOMS or (not quoted and kind not in NAMES):
        return False
    if quoted:
        qty = kind.count if count is None else int(count)
        if not 0 < qty <= MAX_MULTI_QTY:
            return False
        amount = kind.price * qty
    else:
        amount = 1
    if not 0 < amount <= DAILY_LIMIT:
        return False
    if quoted:
        kind = f"gift:{kind.id}"
    DB.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DB,timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        day = datetime.fromtimestamp(now,ZoneInfo("Asia/Shanghai")).date().isoformat()
        db.execute("CREATE TABLE IF NOT EXISTS attempts(day TEXT, room TEXT, kind TEXT, stamp REAL)")
        if "amount" not in {row[1] for row in db.execute("PRAGMA table_info(attempts)")}:
            db.execute("ALTER TABLE attempts ADD COLUMN amount INTEGER NOT NULL DEFAULT 1")
        total = db.execute("SELECT COALESCE(SUM(amount),0) FROM attempts WHERE day=?", (day,)).fetchone()[0]
        if remaining:
            return DAILY_LIMIT - total
        count_rows = db.execute("SELECT COUNT(*) FROM attempts WHERE day=? AND room=? AND kind=?",
                                (day,room,kind)).fetchone()[0]
        last = db.execute("SELECT MAX(stamp) FROM attempts WHERE room=? AND kind=?", (room,kind)).fetchone()[0]
        if total + amount > DAILY_LIMIT:
            return False
        if not quoted and (total >= 10 or count_rows >= (1 if kind=="badge" else 10)):
            return False
        if not skip_cooldown and (quoted or kind=="heart") and last is not None and now-last < HEART_GAP:
            return False
        if reserve:
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",(day,room,kind,now,amount))
            print(f"礼物预算已预留 {total+amount}/{DAILY_LIMIT} 钻",flush=True)
        return True


def label_ok(kind, label):
    raw = label or ""
    text = re.sub(r"\s+", "", raw)
    if isinstance(kind, Gift):
        price = f"{kind.price}钻"
        names = (re.sub(r"\s+", "", kind.name),)
    else:
        price = "1钻"
        names = NAMES[kind]
    prices = [re.sub(r"\s+", "", p) for p in re.findall(r"\d+\s*钻", raw)]
    return (
        bool(prices)
        and set(prices) == {price}
        and text.endswith("赠送")
        and any(n in text for n in names)
        and len(text) <= max(len(n) for n in names) + 24
    )


async def safe_room(chat, room, kind, *, check_hall=True):
    if not permitted(chat,room,kind,check_hall=check_hall):
        return False
    page = chat.page
    if await verification.required(page):
        return False
    title = re.sub(r"\s+","",await page.title()).lower()
    if not title.startswith(ROOMS[room]+"的抖音直播间"):
        return False
    if not any(c["name"]=="sessionid" for c in await chat._context.cookies(page.url)):
        return False
    body = await page.locator("body").inner_text(timeout=2000)
    if any(word in body for word in BLOCKS):
        return False
    if kind=="badge" and re.search("灯牌已点亮|已点亮灯牌|今日已点亮|已点亮粉丝团|灯牌已亮",body):
        return False
    return await page.evaluate("Array.from(document.querySelectorAll('video')).some(v=>!v.paused && v.readyState>=2)")


async def submit(chat, room, kind, *, approved_until=0, state=None):
    quoted = isinstance(kind, Gift)
    qty = kind.count if quoted else 1
    total_cost = kind.total_price if quoted else 1
    def expired():
        return quoted and kind.total_price > AUTO_MAX and time.monotonic() >= approved_until
    if expired():
        return "未授权或确认已过期，跳过"
    if not permitted(chat,room,kind) or not budget(room,kind):
        return "权限、冷却或预算限制，跳过"
    if not await safe_room(chat,room,kind):
        return "直播、登录或灯牌状态未通过检查"
    page = chat.page
    selector = ".gift_item_gift_grid"
    if quoted:
        panel = page.locator(selector + f".id-{kind.id}")
    else:
        if kind=="badge":
            selector += ".id-685"
        panel = page.locator(selector).filter(has_text=re.compile("|".join(NAMES[kind])))
    entrance = page.locator("#giftPanelEntrance")
    opened = not await page.locator(".gift_item_gift_grid:visible").count()
    if opened:
        await entrance.click(timeout=3500)
    try:
        await panel.first.wait_for(state="attached",timeout=3000)
        if not await panel.filter(visible=True).count():
            tab_id = await panel.first.evaluate("e=>e.closest('[role=tabpanel]')?.id")
            if not tab_id or not re.fullmatch("semiTabPanel[0-9]+",tab_id):
                return "无法确认礼物分类"
            await page.locator("#"+tab_id.replace("Panel","")+":visible").click(timeout=2000)
        card = panel.filter(visible=True)
        if await card.count()!=1:
            return "礼物卡片不唯一"
        await card.hover(timeout=2500)
        await asyncio.sleep(.8)
        card_text = await card.inner_text(timeout=1800)
        if not label_ok(kind, card_text):
            preview = re.sub(r"\s+", "", card_text)[:30]
            return f"礼物名称或价格不符（{preview}）"
        button = card.locator('[data-e2e="gift-btn"]:visible').filter(has_text=re.compile("^赠送$"))
        handle = await button.element_handle(timeout=1800)
        await handle.click(trial=True, timeout=1800)
        if quoted:
            available = await balance(page)
            if available is None:
                return "余额无法读取，未赠送"
            if available < total_cost:
                return f"钻石不足，还缺 {total_cost - available:,} 钻，未赠送"
        if not await safe_room(chat,room,kind):
            return "送礼前状态发生变化"
        snapshot = await handle.evaluate("""(btn, id)=>{
            const c=btn.closest('.gift_item_gift_grid');
            if(!c || !btn.isConnected || btn.innerText.trim()!=='赠送' ||
               c.querySelector('input,select,[role=spinbutton],[contenteditable=true]') ||
               document.querySelector('[role=dialog] [data-e2e=gift-btn]')) return null;
            if(id && (!c.classList.contains('id-'+id) || c.querySelector('[contenteditable=true], [aria-haspopup]'))) return null;
            return c.innerText;
        }""", kind.id if quoted else None)
        if not snapshot or not label_ok(kind,snapshot) or not permitted(chat,room,kind):
            return "卡片或房间已变化"
        def receipt(r):
            u=urlsplit(r.url)
            return (u.hostname or "").endswith(".douyin.com") and "gift" in u.path and "send" in u.path and r.request.method=="POST"
        sent = 0
        for idx in range(qty):
            if idx > 0:
                await asyncio.sleep(0.45)
                if expired():
                    return f"部分送出：已确认 {sent}/{qty} 件，授权已过期，已停止不重试"
                if not await safe_room(chat, room, kind, check_hall=False):
                    return f"部分送出：已确认 {sent}/{qty} 件，第 {idx + 1} 件送礼前状态变化，已停止不重试"
                card = panel.filter(visible=True)
                if await card.count() != 1:
                    return f"部分送出：已确认 {sent}/{qty} 件，第 {idx + 1} 件卡片不可用，已停止不重试"
                await card.hover(timeout=2500)
                await asyncio.sleep(0.2)
                card_text = await card.inner_text(timeout=1800)
                if not label_ok(kind, card_text):
                    return f"部分送出：已确认 {sent}/{qty} 件，第 {idx + 1} 件名称或价格变化，已停止不重试"
                button = card.locator('[data-e2e="gift-btn"]:visible').filter(has_text=re.compile("^赠送$"))
                handle = await button.element_handle(timeout=1800)
                snapshot = await handle.evaluate("""(btn, id)=>{
                    const c=btn.closest('.gift_item_gift_grid');
                    if(!c || !btn.isConnected || btn.innerText.trim()!=='赠送' ||
                       c.querySelector('input,select,[role=spinbutton],[contenteditable=true]') ||
                       document.querySelector('[role=dialog] [data-e2e=gift-btn]')) return null;
                    if(id && (!c.classList.contains('id-'+id) || c.querySelector('[contenteditable=true], [aria-haspopup]'))) return null;
                    return c.innerText;
                }""", kind.id if quoted else None)
                if not snapshot or not label_ok(kind, snapshot) or not permitted(chat, room, kind, check_hall=False):
                    return f"部分送出：已确认 {sent}/{qty} 件，第 {idx + 1} 件卡片或房间变化，已停止不重试"
            if expired():
                return "授权已过期，未赠送" if sent == 0 else f"部分送出：已确认 {sent}/{qty} 件，授权已过期，已停止不重试"
            if not budget(room, kind, reserve=True, count=1, skip_cooldown=(idx > 0)):
                return "已达限额或冷却中" if sent == 0 else f"部分送出：已确认 {sent}/{qty} 件，已达限额，已停止不重试"
            if state is not None:
                state["reserved"] = True
            ok = False
            try:
                async with page.expect_response(receipt, timeout=5500) as event:
                    timeout = 1500
                    if quoted and kind.total_price > AUTO_MAX:
                        timeout = min(timeout, int((approved_until-time.monotonic())*1000))
                        if timeout <= 0:
                            raise TimeoutError
                    await handle.click(timeout=timeout)
                response = await event.value
                if response.status==200 and (await response.json()).get("status_code")==0:
                    ok = True
            except Exception:
                ok = False
            if not ok:
                if qty == 1:
                    return "已预留，结果未确认，不重试"
                return f"部分送出：已确认 {sent}/{qty} 件，第 {idx + 1} 件已预留但结果未确认，已停止不重试"
            sent += 1
        return "平台返回成功"
    finally:
        if opened and permitted(chat,room,kind,check_hall=False) and not await verification.required(page) and await page.locator(".gift_item_gift_grid:visible").count():
            await page.keyboard.press("Escape")


async def attempt(chat, room, kind, *, approved_until=0):
    limit = 22 + 6 * (kind.count - 1) if isinstance(kind, Gift) and kind.count > 1 else 22
    for turn in range(2):
        state = {"reserved": False}
        retry = False
        try:
            result = await asyncio.wait_for(
                submit(chat, room, kind, approved_until=approved_until, state=state), limit
            )
            if not state["reserved"] and result.startswith(RETRYABLE_PREFIXES):
                retry = True
            elif not state["reserved"] and result != "平台返回成功" and turn == 1:
                return f"{result}（已重试1次）"
            else:
                return result
        except Exception as exc:
            if state["reserved"]:
                return "已预留，结果未确认，不重试"
            is_timeout = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or type(exc).__name__ == "TimeoutError"
            if is_timeout:
                result = f"未确认送出，不重试 ({type(exc).__name__})"
                retry = True
            else:
                suffix = "（已重试1次）" if turn == 1 else ""
                return f"未确认送出，不重试 ({type(exc).__name__}){suffix}"
        if retry and turn == 0:
            print(f"[{room}] 送礼前失败未扣钻（{result}），1 秒后自动重试一次", flush=True)
            await asyncio.sleep(1.0)
            continue
        return f"{result}（已重试1次）"
