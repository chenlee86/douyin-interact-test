"""手动单次送礼。默认只检查，绝不由直播或定时任务调用。"""
import asyncio
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit
from douyin_chat import DouyinChat

ROOM = "https://live.douyin.com/10000000001"
GIFTS = {
    "badge": ("粉丝团灯牌", 685, 1, "粉丝团"),
    "call": ("为你打call", 21160, 9, "嘉年华"),
}


async def attempt(chat, send, gift, lock):
    name, gift_id, price, category = gift
    page = chat.page
    page.set_default_timeout(5000)
    await page.goto(ROOM, wait_until="domcontentloaded", timeout=30000)
    await page.locator("#giftPanelEntrance").wait_for(timeout=20000)
    await asyncio.sleep(4)
    if not any(c["name"]=="sessionid" for c in await chat._context.cookies(ROOM)):
        return "未登录"
    for _ in range(15):
        if "的抖音直播间" in await page.title():
            break
        await asyncio.sleep(1)
    print("房间标题",await page.title(), flush=True)
    if re.sub(r"\s+", "", await page.title()).lower().split("的抖音直播间")[0] != "host1":
        return "主播不匹配"
    await page.locator("#giftPanelEntrance").click()
    panel = page.locator(".gift_item_gift_grid.id-" + str(gift_id))
    await panel.first.wait_for(state="attached")
    if not await panel.filter(visible=True).count():
        tabs = page.locator("[role=tab]:visible")
        panel_id = await panel.first.evaluate("e=>e.closest('[role=tabpanel]')?.id")
        tab = tabs.filter(has_text=re.compile("^"+category+"$"))
        if panel_id and re.fullmatch(r"semiTabPanel[0-9]+",panel_id):
            tab = page.locator("#"+panel_id.replace("Panel","")+":visible")
        await tab.click()
    card = panel.filter(visible=True)
    await card.hover()
    await asyncio.sleep(1)
    label = re.sub(r"\s+", "", await card.text_content())
    print("礼物卡片", label[:55],flush=True)
    if label not in (f"{price}钻{name}赠送", f"{price}钻{name}{price}钻赠送"):
        return "礼物或单价不匹配"
    button = card.locator('[data-e2e="gift-btn"]:visible').filter(has_text=re.compile("^赠送$"))
    await button.click(trial=True)
    await asyncio.sleep(.3)
    body = await page.locator("body").inner_text()
    blocks = ["加入粉丝团","开通粉丝团","自动续费","自动点亮","直播已结束","余额不足","请先登录","安全验证"]
    if any(word in body for word in blocks):
        return "停止，页面提示 "+",".join(word for word in blocks if word in body)
    if page.url.split("?")[0].rstrip("/") != ROOM or not await page.evaluate("Array.from(document.querySelectorAll('video')).some(v=>!v.paused && v.readyState>=2)"):
        return "不能确认目标房间正在播放"
    if await card.locator("input,select,[role=spinbutton]").count():
        return "存在数量选项，停止"
    if not send:
        return "只检查，未发送"
    # 本机已启用每日共享限额。旧的手动开关不能绕过预览或单价上限。
    import os
    from auto_gifts import budget
    if os.getenv("DRY_RUN","true")!="false" or gift!=GIFTS["badge"]:
        return "预览中或不符合单次 1 钻上限"
    results=[]
    async def observe(response):
        path = urlsplit(response.url).path
        if "gift" not in path or "send" not in path:
            return
        try:
            obj=await response.json()
            code=obj.get("status_code")
            results.append((response.status,code))
            print("送礼回执",response.status,code,flush=True)
        except Exception:
            print("未能读取回执",flush=True)
    page.on("response",observe)
    if re.sub(r"\s+", "", await card.text_content()) != label:
        return "卡片发生变化"
    lock.parent.mkdir(exist_ok=True)
    with lock.open("x") as f:
        f.write("attempted")
    if not budget("10000000001", "badge", reserve=True):
        return "已达当日上限"
    await button.click(timeout=2500)
    print("已单击一次，不重试",flush=True)
    alerts=set()
    for _ in range(16):
        await asyncio.sleep(.5)
        visible=await page.locator("body").inner_text()
        alerts.update(word for word in blocks+["钻石不足","充值后","确认赠送","确认支付","赠送成功","送出成功","赠送失败","送礼失败","支付密码","确定赠送","钻石充值","钻不足","请充值"] if word in visible)
    print("页面提示",sorted(alerts))
    return "平台返回成功" if results==[(200,0)] else "未确认成功，禁止重试"


async def main():
    args = sys.argv[1:]
    if args not in ([], ["--call"], ["--send-one-1-diamond"], ["--send-one-call-9"]):
        return
    gift = GIFTS["call" if args in (["--call"], ["--send-one-call-9"]) else "badge"]
    lock = Path(__file__).resolve().parent / "logs" / f"gift-10000000001-{gift[1]}.once"
    send = args in (["--send-one-1-diamond"], ["--send-one-call-9"])
    if send and lock.exists():
        print("这次操作已锁定，不会重复提交")
        return
    chat = DouyinChat()
    try:
        await chat.start()
        print(await attempt(chat,send,gift,lock))
    except Exception as exc:
        print(type(exc).__name__,re.sub(r"https?://\S+", "[url]", str(exc).splitlines()[0])[:220],exc.__traceback__.tb_next.tb_lineno if exc.__traceback__.tb_next else 0)
    finally:
        await chat.close()


if __name__ == "__main__":
    asyncio.run(main())
