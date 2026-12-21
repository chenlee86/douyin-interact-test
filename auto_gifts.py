"""Only the two configured rooms and two exact one-diamond gift cards."""
import asyncio
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import verification
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOMS = {"41936537131": "qiqi", "68518845364": "期期"}
NAMES = {"badge": ("粉丝团灯牌", "粉丝灯牌"), "heart": ("小心心",)}
DB = Path(__file__).resolve().parent / ".local" / "gift-budget.sqlite3"
DAILY_LIMIT = 10
HEART_GAP = 60
BLOCKS = ("加入粉丝团","开通粉丝团","自动续费","自动点亮","直播已结束","已下播","余额不足",
          "请先登录","安全验证","确认支付","确认赠送","支付密码","钻石不足","请充值")


def permitted(chat, room, kind):
    return (room in ROOMS and kind in NAMES and os.getenv("DRY_RUN","true").lower()=="false"
            and os.getenv("AUTO_"+kind.upper(),"false").lower()=="true"
            and getattr(chat,"send_confirmed",False)
            and getattr(chat,"room_path",None)=="/"+room
            and chat.page.url.split("?")[0].rstrip("/")=="https://live.douyin.com/"+room)


def budget(room, kind, *, reserve=False):
    """A click with no receipt consumes its full reservation. Never retry automatically."""
    if room not in ROOMS or kind not in NAMES:
        return False
    DB.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DB,timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        day = datetime.fromtimestamp(now,ZoneInfo("Asia/Shanghai")).date().isoformat()
        db.execute("CREATE TABLE IF NOT EXISTS attempts(day TEXT, room TEXT, kind TEXT, stamp REAL)")
        total = db.execute("SELECT COUNT(*) FROM attempts WHERE day=?", (day,)).fetchone()[0]
        count = db.execute("SELECT COUNT(*) FROM attempts WHERE day=? AND room=? AND kind=?",
                           (day,room,kind)).fetchone()[0]
        last = db.execute("SELECT MAX(stamp) FROM attempts WHERE room=? AND kind=?", (room,kind)).fetchone()[0]
        if total >= DAILY_LIMIT or count >= (1 if kind=="badge" else 10):
            return False
        if kind=="heart" and last is not None and now-last < HEART_GAP:
            return False
        if reserve:
            db.execute("INSERT INTO attempts VALUES (?,?,?,?)",(day,room,kind,now))
            print(f"礼物预算已预留 {total+1}/{DAILY_LIMIT} 钻",flush=True)
        return True


def label_ok(kind, label):
    text = re.sub(r"\s+","",label)
    return any(text in (f"1钻{name}赠送",f"1钻{name}1钻赠送") for name in NAMES[kind])


async def safe_room(chat, room, kind):
    if not permitted(chat,room,kind):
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


async def submit(chat, room, kind):
    if not permitted(chat,room,kind) or not budget(room,kind):
        return "权限、冷却或预算限制，跳过"
    if not await safe_room(chat,room,kind):
        return "直播、登录或灯牌状态未通过检查"
    page = chat.page
    selector = ".gift_item_gift_grid"
    if kind=="badge":
        selector += ".id-685"
    name_pattern = re.compile("|".join(NAMES[kind]))
    panel = page.locator(selector).filter(has_text=name_pattern)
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
        if not label_ok(kind,await card.inner_text(timeout=1800)):
            return "礼物名称或价格不符"
        button = card.locator('[data-e2e="gift-btn"]:visible').filter(has_text=re.compile("^赠送$"))
        handle = await button.element_handle(timeout=1800)
        await handle.click(trial=True, timeout=1800)
        if not await safe_room(chat,room,kind):
            return "送礼前状态发生变化"
        snapshot = await handle.evaluate("""btn=>{
            const c=btn.closest('.gift_item_gift_grid');
            if(!c || !btn.isConnected || btn.innerText.trim()!=='赠送' ||
               c.querySelector('input,select,[role=spinbutton],[contenteditable=true]') ||
               document.querySelector('[role=dialog] [data-e2e=gift-btn]')) return null;
            return c.textContent;
        }""")
        if not snapshot or not label_ok(kind,snapshot) or not permitted(chat,room,kind):
            return "卡片或房间已变化"
        def receipt(r):
            u=urlsplit(r.url)
            return (u.hostname or "").endswith(".douyin.com") and "gift" in u.path and "send" in u.path and r.request.method=="POST"
        if await verification.required(page):
            return "验证期间暂停送礼"
        if not budget(room,kind,reserve=True):
            return "已达限额或冷却中"
        try:
            async with page.expect_response(receipt, timeout=5500) as event:
                await handle.click(timeout=1500)
            response = await event.value
            if response.status==200 and (await response.json()).get("status_code")==0:
                return "平台返回成功"
        except Exception:
            pass
        return "已预留，结果未确认，不重试"
    finally:
        if opened and permitted(chat,room,kind) and not await verification.required(page) and await page.locator(".gift_item_gift_grid:visible").count():
            await page.keyboard.press("Escape")


async def attempt(chat, room, kind):
    try:
        return await asyncio.wait_for(submit(chat,room,kind),22)
    except Exception as exc:
        return f"未确认送出，不重试 ({type(exc).__name__})"
