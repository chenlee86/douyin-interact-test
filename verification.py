"""Pause automation for the user. Never interact with the verification controls."""
import asyncio
import re
import os
import time
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError

TITLE = re.compile(r"验证码中间页|安全验证|请完成验证|验证码验证|滑块验证")
PROMPT = re.compile(r"请完成(?:下列|以下)?验证后继续|请完成安全验证|请完成验证|按住左边按钮拖动|拖动滑块完成拼图|^安全验证$")
VISIBLE = ('iframe[src*="captcha" i]:visible,iframe[src*="/verify/" i]:visible,'
           'iframe[title*="验证"]:visible,#captcha_container:visible,'
           '#captcha-verify-image:visible,[class*="captcha_verify_container"]:visible')


async def required(page):
    if page.is_closed():
        return True
    try:
        url = urlsplit(page.url)
        if TITLE.search(await page.title()) or re.search(r"/(?:captcha|verifycenter|verify_center)(?:/|$)", url.path, re.I):
            return True
        if await page.locator(VISIBLE).count():
            return True
        return await page.get_by_text(PROMPT).filter(visible=True).count() > 0
    except PlaywrightError:
        # A redirect can temporarily destroy the execution context. Do not click or navigate.
        return True


_last_notice = 0
_pending = set()


async def wait_for_user(page):
    global _last_notice
    if page.is_closed() or not await required(page):
        return False
    print("检测到抖音验证，暂停切房、刷新和互动。请在浏览器手动完成验证。", flush=True)
    if os.getenv("DRY_RUN","true")=="false" and time.time()-_last_notice>3600:
        from monitor.watch import notify
        _last_notice = time.time()
        notice = asyncio.create_task(asyncio.to_thread(notify, "Bark", "本机抖音需要验证",
            "已暂停互动和切房，请在电脑浏览器完成验证。", "https://live.douyin.com/"))
        _pending.add(notice)
        notice.add_done_callback(_pending.discard)
    clear = 0
    while not page.is_closed():
        await asyncio.sleep(1)
        if page.is_closed():
            break
        clear = 0 if await required(page) else clear + 1
        if clear >= 3:
            print("验证页面已消失，恢复检查。", flush=True)
            break
    return True
