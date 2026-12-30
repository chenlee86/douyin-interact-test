"""单独测试 Workers AI，默认使用合成样本，--live 仅比较一次真实直播音频。"""
import base64
import sys
import wave
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request
import httpx

MODEL = "@cf/openai/whisper-large-v3-turbo"

def live_sample():
    import io, re, threading
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from douyin_interact import ROOMS, get_stream, ffmpeg_audio
    import local_asr
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        for rid in reversed(ROOMS):
            page = browser.new_page(locale="zh-CN")
            urls = []
            def observe(response):
                u = urlsplit(response.url)
                if response.ok and (u.hostname or "").endswith(".douyincdn.com") and u.path.endswith(".flv"):
                    urls.append(response.url)
            page.on("response",observe)
            room = "https://live.douyin.com/"+rid
            page.goto(room,wait_until="domcontentloaded",timeout=25000)
            page.wait_for_timeout(7000)
            html = page.content().replace(chr(92),"")
            m=re.search(r'"roomStore":\{"roomInfo":\{"room":\{[^{}]{0,512}?"status":([24]),',html)
            print(rid,page.title(),m[1] if m else "unknown",len(urls))
            if page.url.split("?")[0].rstrip("/") != room or not m or m[1]!="2":
                page.close()
                continue
            url=urls[-1] if urls else get_stream(rid).get("url")
            if not url:
                continue
            ff=ffmpeg_audio(url)
            timer=threading.Timer(28,ff.kill)
            timer.start()
            try:
                raw=ff.stdout.read(32000*10)
            finally:
                timer.cancel()
                ff.kill()
                ff.wait()
            if len(raw)<32000 or not any(local_asr.phrases(io.BytesIO(raw))):
                print("未检测到语音")
                continue
            browser.close()
            return raw
    raise SystemExit("两间均无可用语音")

def main():
    import io
    if "--live" in sys.argv:
        raw=live_sample()
        buf=io.BytesIO()
        with wave.open(buf,"wb") as out:
            out.setparams((1,2,16000,0,"NONE","not compressed"))
            out.writeframes(raw)
        print("直播音频秒数",len(raw)/32000)
        try:
            if "--compare" in sys.argv:
                for hint in [False,True]:
                    print("提示词",hint,flush=True)
                    cloud(buf.getvalue(),hint)
            else:
                cloud(buf.getvalue(), "--hint" in sys.argv)
        finally:
            import local_asr
            local_asr.gpu()
            start=time.monotonic()
            result=local_asr.recognize(raw)
            print("Qwen",round(time.monotonic()-start,2),result)
        return
    sample = Path(__file__).parent / "logs" / "workers_zh.wav"
    if "--mix" in sys.argv:
        sample = sample.with_name("workers_mix.wav")
    if not sample.is_file() or sample.stat().st_size > 1000000:
        raise SystemExit("请先生成短中文测试音频")
    cloud(sample.read_bytes(), "--hint" in sys.argv)

_client = None
_path = None
_expiry = 0

def build_initial_prompt(gift_exhibition=None, extra_words=None, max_chars=180):
    """Build a bounded Whisper initial_prompt prioritized by core and unlit exhibition gifts."""
    from gift_alert import GIFTS, GIFT_WORDS

    prefix = "中文直播间，观众昵称 SPICA、斯派克。常见礼物："
    candidates = []
    seen = set()

    def add_word(word):
        w = (word or "").strip()
        if not w:
            return
        key = w.lower()
        if key in seen:
            return
        seen.add(key)
        candidates.append(w)

    for w in GIFTS.values():
        add_word(w)
    for w in GIFT_WORDS:
        add_word(w)

    if isinstance(gift_exhibition, dict) and gift_exhibition:
        def _rank(item):
            gift, meta = item
            state = meta[0] if isinstance(meta, (tuple, list)) and meta else None
            bucket = 0 if state is False else (1 if state is None else 2)
            price = getattr(gift, "price", 0) or 0
            name = getattr(gift, "name", str(gift))
            return (bucket, price, name)

        for gift, _ in sorted(gift_exhibition.items(), key=_rank):
            add_word(getattr(gift, "name", str(gift)))

    if extra_words:
        for w in extra_words:
            add_word(w)

    if not candidates:
        return "中文直播间，观众昵称 SPICA、斯派克。"

    chosen = []
    cur_len = len(prefix) + 1  # reserve trailing '。'
    for w in candidates:
        sep = 1 if chosen else 0
        if cur_len + sep + len(w) > max_chars:
            continue
        chosen.append(w)
        cur_len += sep + len(w)

    if not chosen:
        return "中文直播间，观众昵称 SPICA、斯派克。"
    return prefix + "、".join(chosen) + "。"


def connect():
    global _client, _path, _expiry
    if _client is not None and time.monotonic() < _expiry:
        return _client, _path
    env = dict(os.environ, WRANGLER_HIDE_BANNER="true", WRANGLER_SEND_METRICS="false")
    for proto, value in urllib.request.getproxies().items():
        if proto in ("http","https"):
            env.setdefault(proto.upper()+"_PROXY",value)
    cmd = os.getenv("WRANGLER_BIN") or shutil.which("wrangler.cmd") or shutil.which("wrangler")
    if not cmd:
        parent = Path(__file__).resolve().parent.parent
        candidates = sorted(parent.glob("*/node_modules/.bin/wrangler.cmd")) + sorted(
            parent.glob("*/node_modules/.bin/wrangler")
        )
        for cand in candidates:
            if cand.is_file():
                cmd = str(cand)
                break
    if not cmd:
        raise RuntimeError("未找到 Wrangler")
    r=subprocess.run([cmd,"auth","token","--json"],capture_output=True,env=env,timeout=8)
    if r.returncode:
        raise RuntimeError("请检查 Wrangler 登录")
    token=json.loads(r.stdout)["token"]
    with httpx.Client(base_url="https://api.cloudflare.com/client/v4/",headers={"Authorization":"Bearer "+token},timeout=10) as client:
        accounts=client.get("accounts").json().get("result") or []
        if len(accounts)!=1:
            raise RuntimeError("无法确定唯一账号")
        path="accounts/"+accounts[0]["id"]+"/ai/run/"+MODEL
    if _client is not None:
        _client.close()
    _client = httpx.Client(base_url="https://api.cloudflare.com/client/v4/",
                           headers={"Authorization":"Bearer "+token}, timeout=12)
    _path = path
    _expiry = time.monotonic()+1200
    return _client, _path


def cloud(audio, hint, *, diagnostic=True, initial_prompt=None, gift_exhibition=None):
    global _expiry
    client,path=connect()
    payload=dict(audio=base64.b64encode(audio).decode(),language="zh",task="transcribe")
    if hint:
        payload["initial_prompt"] = (
            initial_prompt
            if initial_prompt is not None
            else build_initial_prompt(gift_exhibition=gift_exhibition)
        )
    start=time.monotonic()
    resp=client.post(path,json=payload)
    if resp.status_code in (401,403):
        _expiry=0
    resp.raise_for_status()
    data=resp.json()
    print(MODEL,resp.status_code,round(time.monotonic()-start,2),"秒")
    if not data.get("success"):
        raise RuntimeError("Workers AI 未返回成功状态")
    text = data["result"]["text"].strip()
    if diagnostic:
        print(text)
    return text


def review_pcm(raw, *, gift_exhibition=None, initial_prompt=None):
    import io
    buf = io.BytesIO()
    with wave.open(buf,"wb") as out:
        out.setparams((1,2,16000,0,"NONE","not compressed"))
        out.writeframes(raw)
    try:
        return cloud(
            buf.getvalue(),
            True,
            diagnostic=False,
            initial_prompt=initial_prompt,
            gift_exhibition=gift_exhibition,
        )
    except SystemExit as exc:
        raise RuntimeError("检查 Wrangler 登录") from exc

if __name__=="__main__":
    try:
        main()
    except (httpx.HTTPError,ValueError,KeyError,subprocess.TimeoutExpired) as e:
        raise SystemExit(type(e).__name__)
