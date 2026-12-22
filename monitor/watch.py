import re
import json, time, sys, os
from pathlib import Path
from dotenv import dotenv_values
import httpx

root = Path(__file__).resolve().parent
cfg = dotenv_values(root / ".env")
room_id = os.getenv("WATCH_ROOM_ID","41936537131")
if not re.fullmatch("[0-9]+", room_id):
    raise ValueError("无效房间号")
label = {"41936537131":"qi qi","68518845364":"期期"}.get(room_id,room_id)
room = "https://live.douyin.com/"+room_id
channels = ("Bark", "Telegram")

def notify(channel, title, body, room=room):
    try:
        if channel == "Bark":
            r = httpx.post("https://api.day.app/push", json={
                "device_key": cfg["BARK_KEY"], "title": title, "body": body,
                "url": room, "group": "Douyin", "ttl": 600}, timeout=12)
            ok = r.json().get("code") == 200
        else:
            r = httpx.post("https://api.telegram.org/bot" + cfg["TG_BOT_TOKEN"] + "/sendMessage",
                json={"chat_id": cfg["TG_CHAT_ID"], "text": title+"\n"+body+"\n"+room,
                      "disable_web_page_preview": True}, proxy=os.getenv("TG_PROXY") or cfg.get("TG_PROXY"), timeout=12)
            ok = r.json().get("ok") is True
        print(channel, r.status_code, ok, flush=True)
        return ok
    except Exception as error:
        print(channel, type(error).__name__, flush=True)
        return False

if __name__ == "__main__" and "--test" in sys.argv:
    for channel in channels:
        notify(channel, "抖音开播提醒 · 测试", f"{label}｜仅测试通知，非开播消息。来自 S23 的通道测试。")
    sys.exit()

def probe(browser):
    page = browser.new_page(locale="zh-CN")
    media = []
    def observe(response):
        from urllib.parse import urlsplit
        u = urlsplit(response.url)
        if (response.ok and (u.hostname or "").endswith(".douyincdn.com")
                and u.path.endswith((".flv", ".m3u8"))):
            media.append(True)
    page.on("response", observe)
    try:
        page.goto(room, wait_until="domcontentloaded", timeout=25000)
        for delay in (2000, 6000, 9000):
            page.wait_for_timeout(delay)
            if page.url.split("?")[0].rstrip("/") != room:
                return "unknown"
            body = page.locator("body").inner_text(timeout=4000)
            if any(t in body for t in ("安全验证","验证后继续","请完成验证")):
                return "unknown"
            if any(t in body for t in ("直播已结束","暂未开播","已下播","主播未开播")):
                return "offline"
            html = page.content().replace(chr(92), "")
            match = re.search(r'"roomStore":\{"roomInfo":\{"room":\{[^{}]{0,512}?"status":([24]),',html)
            if match:
                return "live" if match[1]=="2" else "offline"
        playing = page.evaluate("Array.from(document.querySelectorAll('video')).some(v=>v.readyState>=2 && !v.paused && v.currentTime>0)")
        if media and (playing or "直播中" in body):
            return "live"
        return "unknown"
    finally:
        page.close()

def main():
    from playwright.sync_api import sync_playwright
    once = "--once" in sys.argv
    path = Path(os.getenv("STATE_DIRECTORY",root)) / ("watch-state.json" if room_id=="41936537131" else f"watch-state-{room_id}.json")
    state = json.loads(path.read_text("utf8")) if path.exists() else {"last":None,"pending":{}}
    def save():
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state),encoding="utf8")
        tmp.replace(path)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_PATH"), headless=True)
        errors = off = 0
        while True:
            start = time.monotonic()
            try:
                status = probe(browser)
            except Exception as exc:
                print(type(exc).__name__,flush=True)
                status = "unknown"
            print(time.strftime("%F %T"),status,flush=True)
            if once:
                browser.close()
                return
            errors = errors+1 if status=="unknown" else 0
            off = off+1 if status=="offline" else 0
            if status=="live" or off>=2:
                if state["last"] != status:
                    send = status=="live" or state["last"]=="live"
                    state["last"] = status
                    state["pending"] = {c:time.time()+600 for c in channels} if send else {}
                    save()
            if errors==10 and time.time()-state.get("warn",0)>3600:
                state["warn"]=time.time()
                save()
                for c in channels:
                    notify(c,"监控异常",f"连续十次无法判断 {label} 直播状态，请检查网络或平台验证。")
            for c, expiry in list(state["pending"].items()):
                if time.time()>=expiry or (status==state["last"] and notify(c,
                        f"{label} 开播了" if status=="live" else f"{label} 已下播", f"抖音直播间 {room_id}")):
                    del state["pending"][c]
                    save()
            if errors>=10 or not browser.is_connected():
                raise SystemExit(1)
            time.sleep(max(1,30-(time.monotonic()-start)))

if __name__=="__main__":
    main()
