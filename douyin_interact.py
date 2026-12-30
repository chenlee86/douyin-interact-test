#!/usr/bin/env python3
"""
抖音直播间实时互动系统 — 火山引擎 ASR + LLM 智能决策 + 自动弹幕

链路:
  抖音直播流 → ffmpeg PCM → 火山 BigModel ASR → LLM 决策引擎 → 拟人化弹幕发送
                                                ↘ 关键词匹配（兜底）

用法:
  python douyin_interact.py <直播间URL或房间ID>

环境变量 (.env):
  VOLC_APP_ID        - 火山语音应用 APP ID
  VOLC_ACCESS_TOKEN  - Access Token
  VOLC_SECRET_KEY    - Secret Key
  VOLC_RESOURCE_ID   - 资源 ID (默认: volc.seedasr.sauc.duration)
  KEYWORDS           - 互动关键词，逗号分隔
  LLM_PROVIDER       - LLM provider (openai / ollama，默认 ollama)
  LLM_MODEL          - 模型名 (默认 deepseek-r1:7b)
  LLM_API_KEY        - API 密钥（openai 模式需要）
  LLM_BASE_URL       - API 地址
  OLLAMA_URL         - Ollama 地址 (默认 http://localhost:11434)
"""

import asyncio
import json
import os
import re
import struct
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Windows 控制台 UTF-8 兼容
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import httpx
except ImportError:
    sys.exit("pip install httpx")

try:
    import websockets
except ImportError:
    sys.exit("pip install websockets")

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

# 弹幕发送模块（可选）
try:
    from douyin_chat import DouyinChat
    CHAT_AVAILABLE = True
except ImportError:
    CHAT_AVAILABLE = False
    DouyinChat = None

# LLM 智能决策引擎（可选）
try:
    from llm_engine import create_engine_from_env, LLMReplyGenerator
    LLM_AVAILABLE = True
except ImportError:
    LLM_AVAILABLE = False

# ── 配置 ──────────────────────────────────────────────

VOLC_APP_ID = os.getenv("VOLC_APP_ID", "")
VOLC_ACCESS_TOKEN = os.getenv("VOLC_ACCESS_TOKEN", "")
VOLC_RESOURCE_ID = os.getenv("VOLC_RESOURCE_ID", "volc.seedasr.sauc.duration")

WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"

CHUNK_MS = 200
CHUNK_SIZE = 16000 * 2 * CHUNK_MS // 1000   # 6400 bytes

# 火山引擎 auto-assigns sequence: FullClientRequest=1, first audio=2
AUDIO_START_SEQ = 2

# ── 互动规则 ──────────────────────────────────
# 每条规则: (主播话术关键词列表, 自动回复内容)
# 从上到下匹配 ASR 识别文本，命中第一条就发送对应回复
DEFAULT_REPLY_RULES = [
    # 1) 初轮摸底憋单 — 引导扣1统计人数
    (["扣1","扣个1","打1","统一扣","全屏扣","没扣1","扣一波","统计人数","人够了才开","人够了"], "1111111"),

    # 2) 报尺码互动（服饰/鞋品） — 问L码能穿到多大
    (["尺码","穿的尺码","报尺码","穿什么码","多大码","预留库存","按大家报的尺码","M码","L码","XL码","S码","把尺码"], "L码能穿到多大"),

    # 3) 选颜色互动（多色款） — 喜欢哪个颜色直接打出来
    (["什么颜色","想要什么颜色","要什么颜色","喜欢什么颜色","选颜色","拍颜色","扣黑","扣白","经典色","统计色系","统计完色系"], "要白色"),

    # 4) 精准锁客互动 — 确定要带一单的扣确定
    (["确定","带一单","扣确定","锁库存","优先安排发货","优先锁库存","带一单回家","确定的家人"], "确定"),

    # 5) 最终集结 + 倒计时互动 — 还没报的抓紧补
    (["最后30秒","最后三十秒","准备就绪","倒计时开","还没报尺码","还没选颜色","抓紧补","倒数直接开","我倒数"], "L码能穿到多大"),

    # 6) 补单回流互动 — 没抢到的扣补货
    (["补货","加库存","没抢到","没赶上","申请加库存","呼声高","追加库存","没抢到的家人","没赶上的家人"], "补货"),

    # 7) 加急互动 — 主播说加急安排
    (["加急","加急安排","加急发","加急单","加急处理"], "加急"),

    # 9) 尾单清场互动 — 最后库存，纠结尺码颜色的赶紧打出来
    (["最后库存","最后少量","清完这波","直接下架","不再补单","清仓","尾单","纠结尺码","纠结颜色"], "L码能穿到多大"),

    # 10) 身高体重（直播通用）
    (["身高","体重","多重","多高","身高体重","报身高","报体重","多少斤","多少公斤","多胖","多瘦","三围"], "160 110"),

]

# 兼容 .env 中 KEYWORDS 配置（追加为兜底规则）
_env_kw = [k.strip() for k in os.getenv("KEYWORDS", "").split(",") if k.strip()]
if _env_kw:
    DEFAULT_REPLY_RULES.append((_env_kw, os.getenv("REPLY_TEXT", "1111111")))
REPLY_RULES = DEFAULT_REPLY_RULES

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36"


# ── 火山引擎二进制协议 ──────────────────────────────

def make_header(msg_type: int, flags: int = 0, serial: int = 1, comp: int = 0) -> bytes:
    """4字节: [proto=1|hdr_sz=1] [msg|flags] [serial|comp] [reserved]"""
    return struct.pack("BBBB",
        (1 << 4) | 1,          # byte 0
        (msg_type << 4) | flags,  # byte 1
        (serial << 4) | comp,     # byte 2
        0,                        # byte 3
    )


def pack(header: bytes, payload: bytes, seq: int | None = None) -> bytes:
    """Header + [Sequence 4B] + PayloadSize 4B + Payload"""
    buf = bytearray(header)
    if seq is not None:
        buf.extend(struct.pack(">i", seq))
    buf.extend(struct.pack(">I", len(payload)))
    buf.extend(payload)
    return bytes(buf)


def full_client_request() -> bytes:
    params = {
        "user": {"uid": "douyin_interact"},
        "audio": {"format": "pcm", "rate": 16000, "bits": 16, "channel": 1, "codec": "raw", "language": "zh-CN"},
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "result_type": "single",
        },
    }
    return pack(make_header(1, flags=0, serial=1), json.dumps(params).encode())


def audio_frame(audio: bytes, seq: int, last: bool = False) -> bytes:
    """Audio Only: msg_type=2, flags=1(positive seq), audio payload"""
    flags = 0x03 if last else 0x01  # 0x03 = negative seq (end)
    seq_val = -(seq) if last else seq
    return pack(make_header(2, flags, 0), audio, seq_val)


def parse_response(data: bytes):
    """解析服务器响应 — 跳过可能的前导非JSON字节"""
    if len(data) < 8:
        return None
    try:
        payload = data[8:]
        start = payload.find(b"{")
        if start < 0:
            return None
        obj = json.loads(payload[start:].decode())
        if "error" in obj:
            return obj
        return obj
    except Exception:
        return None


# ── 直播流 ────────────────────────────────────────

def extract_room_id(s: str) -> str:
    for p in [r"live\.douyin\.com/(\d+)", r"/live/(\d+)"]:
        m = re.search(p, s)
        if m:
            return m.group(1)
    if s.strip().isdigit():
        return s.strip()
    raise ValueError(f"无法解析: {s}")


def get_stream(room_id: str) -> dict:
    url = f"https://live.douyin.com/{room_id}"
    h = {"User-Agent": UA, "Referer": "https://live.douyin.com/"}
    with httpx.Client(headers=h, follow_redirects=True, timeout=30) as c:
        resp = c.get(url)
        resp.raise_for_status()
        html = resp.text.replace("\\u0026", "&")

    flv = re.findall(r'(https?://[^"\s<>]+\.douyincdn\.com[^"\s<>]*\.flv[^"\s<>]*)', html)
    anchor = re.search(r'"nickname"\s*:\s*"([^"]*)"', html)
    status = re.search(r'"status"\s*:\s*(\d+)', html)
    if status and int(status.group(1)) == 4:
        return {}
    if not flv:
        return {}

    def rank(u):
        if "_or4" in u: return 10
        if "_hd" in u: return 7
        return 1

    return {
        "url": max(flv, key=rank),
        "anchor": anchor.group(1) if anchor else "?",
        "live": True,
    }


def ffmpeg_audio(url: str) -> subprocess.Popen:
    return subprocess.Popen([
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-user_agent", UA,
        "-headers", "Referer: https://live.douyin.com/\r\n",
        "-rw_timeout", "30000000", "-reconnect", "1", "-reconnect_streamed", "1",
        "-i", url, "-vn", "-ac", "1", "-ar", "16000", "-sample_fmt", "s16",
        "-f", "s16le", "-",
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


# ── 主逻辑 ────────────────────────────────────────

LOCAL = os.getenv("ASR_BACKEND","cuda") == "cuda"
AUTO_REPLY_ROOMS = frozenset()
MAX_REPLY_AGE = 30.0
FOLLOWUP_WINDOW = 30.0
FOLLOWUP_MAX_SKIPS = 5

def normalize_call(text):
    import unicodedata
    return unicodedata.normalize("NFKC", text).lower().translate(str.maketrans("嗎還歡來","吗还欢来"))

WAKE_NAME = (r"(?:[斯思司丝史施][\s·,，]*(?:[皮批匹比碧必派拍培贝迈][\s·,，]*[卡咖喀克加]|派克)"
             r"|(?<![a-z0-9_])(?:(?:hi|hey)[\s,，!！]*)?(?:" + r"[\s.·,，]*".join("spica") + r"|spika|spiker?|spider|spack(?:er|a)?|spag)(?![a-z0-9_]))")


def wake_candidate(text):
    return "exact" if re.search(WAKE_NAME, normalize_call(text)) else None


def wake_prompt(text):
    import unicodedata
    return re.sub(WAKE_NAME, "SPICA", unicodedata.normalize("NFKC", text), flags=re.I)


GREETING = "HI,我是SPICA，可以使用HI SPICA+内容和我聊天"
CHRISTMAS_GREETING = "圣诞快乐！HI,我是SPICA，可以使用HI SPICA+内容和我聊天"
CHRISTMAS_DATES = {(2026, 12, 24), (2026, 12, 25)}


def current_greeting(now=None):
    if now is None:
        now = datetime.now(timezone(timedelta(hours=8)))
    if (now.year, now.month, now.day) in CHRISTMAS_DATES:
        return CHRISTMAS_GREETING
    return GREETING


TRANSCRIPT_DIR = Path(__file__).resolve().parent / "logs" / "transcripts"


def log_transcript(room_id, tag, speaker, text):
    if not text or not text.strip():
        return
    now = datetime.now()
    path = TRANSCRIPT_DIR / f"{now:%Y-%m-%d}_{room_id}.txt"
    line = " ".join(text.split())
    if voice_notify.is_request(line):
        line = "[语音转达，正文已隐藏]"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="replace") as f:
            f.write(f"{now:%H:%M:%S} [{tag}] {speaker}：{line}\n")
    except OSError as exc:
        print(f"转写日志写入失败：{exc}")


async def announce(room_id, chat):
    from pathlib import Path
    from monitor.watch import channels, notify
    if room_id not in AUTO_REPLY_ROOMS or os.getenv("DRY_RUN","true").lower() != "false":
        return
    url = "https://live.douyin.com/" + room_id
    if chat.page.url.split("?")[0].rstrip("/") != url:
        return
    folder = Path(__file__).parent / "logs"
    folder.mkdir(exist_ok=True)
    def claim(action):
        path = folder / f"entry-{room_id}-{action}.flag"
        try:
            path.touch(exist_ok=False)
            return True
        except FileExistsError:
            return False
    async def push(channel):
        if claim(channel):
            ok = await asyncio.to_thread(notify, channel, "本机检测到开播", f"已进入直播间 {room_id}", url)
            if not ok:
                print(channel, "通知失败")
    async def greet():
        if chat.send_confirmed and claim("greeting"):
            greeting = current_greeting()
            ok = await chat.send_message(greeting)
            log_transcript(room_id, "已按回车" if ok else "未提交", "SPICA", greeting)
            print("欢迎语已提交" if ok else "欢迎语未提交，本场不重复尝试")
        if chat.send_confirmed and os.getenv("AUTO_BADGE","false")=="true" and claim("badge"):
            from auto_gifts import attempt
            print(f"[{room_id}] 粉丝团灯牌",await attempt(chat,room_id,"badge"),flush=True)
    results = await asyncio.gather(greet(), *(push(c) for c in channels), return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            print("进房操作异常",type(result).__name__)


def clear_entry(room_id):
    from pathlib import Path
    for action in ("greeting","badge","Bark","Telegram"):
        (Path(__file__).parent / "logs" / f"entry-{room_id}-{action}.flag").unlink(missing_ok=True)


MAX_RETRIES = 11  # 首次尝试 + 最多 10 次重连后退出

def _default_headless() -> bool:
    override = os.getenv("ZHIBO_HEADLESS", "").strip().lower()
    if override in ("1", "true", "yes"):
        return True
    if override in ("0", "false", "no"):
        return False
    # 仅无图形环境的 Linux VPS 默认无头；macOS (darwin) 与 Windows 桌面默认保留可见窗口
    return sys.platform.startswith("linux") and not os.getenv("DISPLAY") and not os.getenv("WAYLAND_DISPLAY")


async def run(room_id: str):
    print("=" * 50)
    print("直播语音识别" if LOCAL else "火山 ASR")
    print("=" * 50)

    # 0. 初始化弹幕模块（只做一次，跨重连复用）
    chat = None
    if CHAT_AVAILABLE:
        try:
            chat = DouyinChat(headless=_default_headless())
            await chat.start()

            # 自动处理登录：先尝试已有 cookies，失效则打开页面让用户扫码
            if os.getenv("DRY_RUN","true").lower() == "false":
                if await chat.ensure_login():
                    chat.send_confirmed = room_id in AUTO_REPLY_ROOMS or input("输入 确认发送 才会公开发送弹幕：") == "确认发送"
                else:
                    print("登录未确认，降级为预览")
            else:
                print("仅预览，跳过强制登录")

            room_url = f"https://live.douyin.com/{room_id}"
            await chat.open_room(room_url)
            if chat.is_ready:
                print("  ✅ 弹幕模块已就绪")
            else:
                print("  ⚠️ 弹幕模块已启动（输入框未确认，运行中会重试）")
        except Exception as e:
            print(f"  ⚠️ 弹幕模块初始化失败: {e}")
            print("     ASR 仍会运行，但不会自动发送弹幕")
            if chat:
                await chat.close()
            chat = None
    else:
        print("  ⚠️ 弹幕模块未安装 (需 pip install playwright)")

    # 0.5 初始化 LLM 决策引擎（只做一次，跨重连复用）
    llm_engine = None
    if LLM_AVAILABLE:
        try:
            llm_engine = create_engine_from_env()
            if llm_engine.is_available:
                print(f"  ✅ LLM 决策引擎已就绪: {llm_engine.provider_name}/{llm_engine.model}")
            else:
                print(f"  ⚠️ LLM 引擎未就绪（API 未配置），将使用关键词兜底")
        except Exception as e:
            print(f"  ⚠️ LLM 引擎初始化失败: {e}")
            print("     将使用传统关键词匹配")
            llm_engine = None
    else:
        print("  ⚠️ LLM 引擎模块未找到，使用传统关键词匹配")

    try:
        retry = 0
        while retry < MAX_RETRIES:
            retry += 1
            if retry > 1:
                print(f"\n🔁 第 {retry} 次重连 ({time.strftime('%H:%M:%S')})...")
                await asyncio.sleep(3)

            try:
                await _run_once(room_id, chat, llm_engine)
            except websockets.ConnectionClosed as e:
                print(f"\n  ⚠️ WebSocket 断开: {e}")
                print(f"  等待 5 秒后重连...")
                await asyncio.sleep(5)
                continue
            except (OSError, ConnectionError, asyncio.TimeoutError) as e:
                print(f"\n  ⚠️ 网络异常: {e}")
                print(f"  等待 8 秒后重连...")
                await asyncio.sleep(8)
                continue
            except Exception as e:
                # 非预期异常：打印堆栈然后重试
                import traceback
                traceback.print_exc()
                print(f"\n  ⚠️ 未知错误: {e}")
                print(f"  等待 10 秒后重连...")
                await asyncio.sleep(10)
                continue

        print(f"\n  ⛔ 已达最大重连次数 ({MAX_RETRIES - 1} 次)，程序退出")
    finally:
        if chat:
            await chat.close()


ROOMS = ("41936537131", "68518845364")


import verification
import voice_notify
import gift_alert
from standby import Standby
from telegram_chat import TelegramInbox
from chat_gifts import ChatGiftBridge, log_chat_gift
from gift_stats import GiftStatsRecorder, push_end_summary

SHOW_ON_START = False


async def run_both(targets=ROOMS):
    """一次只打开一个房间，音频中断后恢复检查。"""
    chat = DouyinChat(headless=_default_headless())
    offline = dict.fromkeys(targets, 0)
    active_since: dict[str, float] = {}
    engines = {}
    standby = Standby() if len(targets)>1 else None
    first_round = SHOW_ON_START
    def mark_status(room_id, ended):
        offline[room_id] = offline[room_id]+1 if ended else 0
        if offline[room_id] >= 2 and room_id in AUTO_REPLY_ROOMS and os.getenv("DRY_RUN","true")=="false":
            clear_entry(room_id)
    async def notify_broadcast_ended(room_id):
        since = active_since.pop(room_id, None)
        if since is None:
            return
        live_allowed = room_id in AUTO_REPLY_ROOMS and os.getenv("DRY_RUN", "true").lower() == "false"
        await push_end_summary(room_id, since_ts=since, live=live_allowed)
    try:
        while True:
            delay_next = 120
            for room_id in reversed(targets):
                chat.send_confirmed = False
                if chat.page:
                    await verification.wait_for_user(chat.page)
                    if chat.page.is_closed():
                        return
                if standby and not first_round:
                    try:
                        state = await standby.check(room_id)
                    except Exception as error:
                        print("后台检查异常",type(error).__name__,flush=True)
                        state = "unknown"
                    if state == "verify":
                        delay_next = 900
                        print("公开页要求验证，暂停后台检查 15 分钟，不弹窗。",flush=True)
                        break
                    if state != "live":
                        if state == "offline" and room_id in active_since:
                            await notify_broadcast_ended(room_id)
                        mark_status(room_id,state=="offline")
                        print(f"[{room_id}] 后台检查", "未开播" if state=="offline" else "状态未知", flush=True)
                        continue
                if not chat.page:
                    await chat.start()
                    await chat.page.bring_to_front()
                if chat.page.is_closed():
                    return
                await verification.wait_for_user(chat.page)
                if chat.page.is_closed():
                    return
                chat.audio_url = None
                chat._ready = False
                chat.room_path = "/" + room_id
                url = "https://live.douyin.com/" + room_id
                try:
                    print(f"[{room_id}] 检查开播状态")
                    await chat.page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    status = None
                    for delay in (3, 5):
                        await asyncio.sleep(delay)
                        await verification.wait_for_user(chat.page)
                        if chat.page.is_closed():
                            return
                        if chat.page.url.split("?")[0].rstrip("/") != url:
                            break
                        body = await chat.page.locator("body").inner_text(timeout=4000)
                        if any(word in body for word in ("直播已结束", "暂未开播", "已下播")):
                            status = "4"
                            break
                        html = (await chat.page.content()).replace(chr(92), "")
                        match = re.search(r'"roomStore":\{"roomInfo":\{"room":\{[^{}]{0,512}?"status":([24]),', html)
                        if match:
                            status = match[1]
                            break
                        if chat.audio_url and await chat.page.evaluate("Array.from(document.querySelectorAll('video')).some(v=>!v.paused && v.readyState>=2)"):
                            status = "2"
                            break
                    mark_status(room_id,status=="4")
                    if status == "4" and room_id in active_since:
                        await notify_broadcast_ended(room_id)
                    if status != "2":
                        print(f"[{room_id}] 暂未开播" if status=="4" else f"[{room_id}] 未确认开播")
                        continue
                    active_since.setdefault(room_id, time.time())
                    chat.send_confirmed = (room_id in AUTO_REPLY_ROOMS and any(
                        c["name"]=="sessionid" for c in await chat._context.cookies(url)))
                    print(f"[{room_id}] 正在直播", "SPICA 点名与接话自动回复" if chat.send_confirmed else "仅预览")
                    if await verification.required(chat.page):
                        continue
                    await announce(room_id, chat)
                    if await verification.required(chat.page):
                        continue
                    if room_id not in engines and LLM_AVAILABLE:
                        engines[room_id] = create_engine_from_env()
                    if not chat.audio_url:
                        await asyncio.sleep(3)
                    chat.inbox = TelegramInbox(room_id, chat) if chat.send_confirmed else None
                    chat.reply_muted = False
                    gift_recorder = GiftStatsRecorder(room_id, chat)
                    chat.gift_listener = gift_recorder.on_event
                    chat_bridge = ChatGiftBridge(room_id, chat, llm_engine=engines.get(room_id)) if (chat.send_confirmed and room_id in AUTO_REPLY_ROOMS) else None
                    if chat_bridge and chat_bridge.enabled:
                        chat.chat_listener = chat_bridge.on_event
                        allow_desc = ", ".join(sorted(chat_bridge.allowed["display_ids"])) or "UID/SEC_UID"
                        log_chat_gift(room_id, f"公屏 @送礼监听已启用（允许抖音号: {allow_desc}，昵称={chat.self_nickname or '待读取'}）")
                    task = asyncio.create_task(_run_once(room_id,chat,engines.get(room_id)))
                    tasks = [task]
                    if chat.inbox:
                        tasks.append(asyncio.create_task(chat.inbox.run()))
                    if chat_bridge and chat_bridge.enabled:
                        tasks.append(asyncio.create_task(chat_bridge.run()))
                    ended_on_page = False
                    try:
                        while not task.done():
                            done,_ = await asyncio.wait({task},timeout=2)
                            if done or await verification.required(chat.page):
                                break
                            body = await chat.page.locator("body").inner_text(timeout=4000)
                            if "直播已结束" in body or "已下播" in body:
                                ended_on_page = True
                                break
                            if chat.page.url.split("?")[0].rstrip("/") != url:
                                break
                        if task.done():
                            await task
                    finally:
                        chat.send_confirmed = False
                        chat.reply_muted = False
                        chat.chat_listener = None
                        chat.gift_listener = None
                        if gift_recorder.session_count > 0:
                            print(gift_recorder.session_line(), flush=True)
                        for pending in tasks:
                            pending.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        if chat_bridge:
                            await chat_bridge.close()
                        chat.inbox = None
                        if ended_on_page:
                            await notify_broadcast_ended(room_id)
                except Exception as error:
                    if chat.page.is_closed():
                        return
                    print(f"[{room_id}] {type(error).__name__}，继续检查另一房间")
                finally:
                    chat.send_confirmed = False
            if chat.page:
                await verification.wait_for_user(chat.page)
                if chat.page.is_closed():
                    return
            first_round = False
            print(f"本轮结束，{delay_next} 秒后重新检查", flush=True)
            await asyncio.sleep(delay_next)
    finally:
        await chat.close()
        if standby:
            await standby.close()


async def _run_once(room_id: str, chat, llm_engine=None):
    """单次运行会话（含一次完整的 WebSocket 连接）"""
    # 1. 获取流
    info = {}
    if chat and chat.audio_url:
        info = {"url":chat.audio_url,"live":True,"anchor":await chat.page.title()}
        chat.audio_url = None
    if not info:
        info = await asyncio.to_thread(get_stream, room_id)
    if not info and chat and not chat.page.is_closed():
        if await verification.required(chat.page):
            return
        await chat.page.reload(wait_until="domcontentloaded")
        await asyncio.sleep(5)
        if chat.audio_url:
            info = {"url":chat.audio_url,"live":True,"anchor":await chat.page.title()}
            chat.audio_url = None
    if not info or not info.get("live"):
        print(f"[{room_id}] 未获取到流，30 秒后重试...")
        await asyncio.sleep(30)
        raise ConnectionError("未开播")
    print(f"\n[{room_id}] 已获取流，主播 {info['anchor']}")

    # 保留本次直播流中已按回车的对话，回复后在时间窗口内允许少量过渡碎句跳过后继续接话。
    conversation = []
    followup_until = 0.0
    followup_skips = 0

    def clear_followup():
        nonlocal conversation, followup_until, followup_skips
        conversation = []
        followup_until = 0.0
        followup_skips = 0

    def has_followup():
        return bool(conversation) and time.monotonic() < followup_until and followup_skips < FOLLOWUP_MAX_SKIPS

    def candidate(text):
        return wake_candidate(text) or ("followup" if has_followup() else None)

    async def push_dialogue(kind, heard_at, text, reply="", status="未回复"):
        from monitor.watch import notify
        if (os.getenv("DRY_RUN","true").lower() != "false" or room_id not in ROOMS
                or room_id not in AUTO_REPLY_ROOMS or not getattr(chat, "send_confirmed", False)):
            return
        url = "https://live.douyin.com/" + room_id
        if chat.page.url.split("?")[0].rstrip("/") != url or await verification.required(chat.page):
            return
        title = f"SPICA {'点名' if kind == 'exact' else '接话'} · {heard_at} · {room_id}"
        body = "QIQI：" + " ".join(text.split())[:1500] + f"\nSPICA（{status}）"
        if reply:
            body += "：" + reply
        asyncio.get_running_loop().run_in_executor(None, notify, "Telegram", title, body, url)

    async def handle(txt):
        nonlocal conversation, followup_until, followup_skips
        kind = candidate(txt)
        if not kind:
            return
        previous = conversation if (kind == "followup" or has_followup()) else []
        if voice_notify.is_request(txt):
            clear_followup()
            live = (room_id in ROOMS and room_id in AUTO_REPLY_ROOMS
                    and getattr(chat,"send_confirmed",False)
                    and chat.page.url.split("?")[0].rstrip("/")=="https://live.douyin.com/"+room_id
                    and not await verification.required(chat.page))
            await voice_notify.forward(room_id, txt, live=live)
            return
        if getattr(chat, "reply_muted", False):
            clear_followup()
            if kind == "exact":
                print(f"[{room_id}] 当前已闭嘴，跳过语音回复", flush=True)
            return
        heard_at = time.strftime("%H:%M:%S")
        # ── LLM 决策 / 关键词兜底 ──
        reply = None
        source = ""

        prompt = wake_prompt(txt)
        allow_only = gift_alert.active_gift_allowlist()
        if (os.getenv("AUTO_VOICE_GIFTS", "false").lower() == "true"
                and (not allow_only or any(name in gift_alert.normalize(prompt) for name in allow_only))
                and re.search(r"SPICA[\s,、。.!！]*(?:送我|给我送|送)(?:[一二两俩三四五六七八九十百千万]+|\d+)?[个颗件朵根瓶杯只张份]", prompt, re.I)):
            clear_followup()
            status = "索礼语句未完整匹配，未送礼、未回复"
            print(f"[{room_id}] {status}")
            await push_dialogue(kind, heard_at, txt, status=status)
            return
        if llm_engine and llm_engine.is_available:
            now = time.monotonic()
            print(f"[{room_id}][LLM 请求]", "SPICA 点名" if kind == "exact" else "判断是否接话")
            reply = await llm_engine.generate(prompt, allow_fallback=False, conversation=previous)
            if reply and (time.monotonic() - now >= MAX_REPLY_AGE or
                          re.search(r"跳过|https?://|www\.|[\r\n]|[0-9]{7,}|无法回答这个问题",reply,re.I)):
                print("跳过过期或不合适的候选")
                if kind == "exact":
                    clear_followup()
                    await push_dialogue(kind, heard_at, txt)
                else:
                    followup_skips += 1
                    if not has_followup():
                        clear_followup()
                return
            if reply:
                source = "LLM"

        if not reply and kind == "followup":
            followup_skips += 1
            if not has_followup():
                clear_followup()
            return
        # LLM 未生成 → 关键词兜底
        if not reply:
            matched_keywords = []
            matched_reply = None
            for keywords, rule_reply in REPLY_RULES:
                found = [kw for kw in keywords if kw in txt]
                if found:
                    matched_keywords = found
                    matched_reply = rule_reply
                    break
            if matched_keywords:
                reply = matched_reply
                source = f"关键词: {', '.join(matched_keywords)}"

        # ── 发送弹幕 ──
        status = "未回复"
        if reply:
            if getattr(chat, "reply_muted", False):
                clear_followup()
                print(f"[{room_id}] 当前已闭嘴，丢弃待发回复")
                return
            if not chat or not getattr(chat,"send_confirmed",False) or room_id not in AUTO_REPLY_ROOMS or source != "LLM" or os.getenv("DRY_RUN","true").lower() != "false":
                clear_followup()
                print(f"[{room_id}][仅预览] {reply}")
                log_transcript(room_id, "仅预览", "SPICA", reply)
            else:
                print(f"[生成候选，待提交] {reply}")
                try:
                    submitted = await chat.send_message(reply)
                    status = "已按回车" if submitted else "未提交"
                    log_transcript(room_id, status, "SPICA", reply)
                    detail = getattr(chat, "last_chat_status", "")
                    if detail:
                        status = f"已按回车，{detail}" if submitted else detail
                    if not submitted:
                        clear_followup()
                        print("本次未提交，不自动重发")
                    else:
                        conversation = (previous + [(prompt, reply)])[-llm_engine.context_size:]
                        followup_until = time.monotonic() + FOLLOWUP_WINDOW
                        followup_skips = 0
                except Exception as e:
                    clear_followup()
                    status = "提交异常"
                    log_transcript(room_id, status, "SPICA", reply)
                    print(f"  ⚠️ 弹幕发送异常: {e}")
        else:
            clear_followup()
        await push_dialogue(kind, heard_at, txt, reply if source == "LLM" else "", status)

    if LOCAL:
        import local_asr
        from gift_alert import notify
        catalog = getattr(chat, "gift_catalog", {})

        async def on_gift(key, mode, wait_voice=None):
            if room_id in ROOMS:
                live = (room_id in AUTO_REPLY_ROOMS and getattr(chat,"send_confirmed",False)
                        and os.getenv("DRY_RUN","true")=="false"
                        and chat.page.url.split("?")[0].rstrip("/")=="https://live.douyin.com/"+room_id
                        and not await verification.required(chat.page))
                await notify(room_id, key, mode, live=live, chat=chat, catalog=catalog, wait_voice=wait_voice)

        return await local_asr.stream(ffmpeg_audio(info["url"]), handle, candidate,
                                      label=f"[{room_id}]", on_gift=on_gift, gift_catalog=catalog,
                                      gift_exhibition=getattr(chat, 'gift_exhibition', {}),
                                      on_transcript=lambda model, text: log_transcript(room_id, model, "QIQI", text))
    # 2. 启动 ffmpeg
    ff = ffmpeg_audio(info["url"])
    await asyncio.sleep(1.5)
    if ff.poll() is not None:
        print("  ❌ ffmpeg 失败")
        ff.terminate()
        raise OSError("ffmpeg 启动失败")
    print("  ✅ 音频就绪")

    # 3. 连接火山引擎
    headers = {
        "X-Api-App-Key": VOLC_APP_ID,
        "X-Api-Access-Key": VOLC_ACCESS_TOKEN,
        "X-Api-Resource-Id": VOLC_RESOURCE_ID,
        "X-Api-Request-Id": str(uuid.uuid4()),
        "X-Api-Connect-Id": str(uuid.uuid4()),
    }
    ws = await asyncio.wait_for(
        websockets.connect(WS_URL, additional_headers=headers, max_size=2**24),
        timeout=15,
    )
    print("  ✅ 火山 ASR 已连接")

    # 4. 发送 Full Client Request
    await ws.send(full_client_request())

    # 5. 等待第一条结果
    print("  等待第一条响应...")
    first = await asyncio.wait_for(ws.recv(), timeout=10)
    r = parse_response(first)
    if r:
        lid = r.get("result", {}).get("additions", {}).get("log_id", "")
        msg = r.get("error", "")
        if msg:
            print(f"  ⚠️ 服务器错误: {msg[:200]}")
            ff.terminate()
            await ws.close()
            raise ConnectionError(f"ASR 服务器错误: {msg[:200]}")
        print(f"  ✅ 服务器就绪 (log_id={lid[:16]}...)")

    # 6. 后台读取器 + LLM 决策 + 弹幕发送
    last_text = ""

    async def reader():
        nonlocal last_text
        try:
            async for raw in ws:
                r = parse_response(raw)
                if not r:
                    continue
                if r.get("error"):
                    print(f"\n  ⚠️ {r['error'][:200]}")
                    continue
                txt = r.get("result", {}).get("text", "")
                if not txt:
                    utts = r.get("result", {}).get("utterances", [])
                    txt = utts[-1].get("text", "") if utts else ""
                if txt and txt != last_text:
                    last_text = txt
                    if voice_notify.is_request(txt):
                        if not any(u.get("definite") and u.get("text")==txt for u in r.get("result",{}).get("utterances",[])):
                            last_text = ""
                            continue
                    else:
                        print(f"\r  🎤 {txt}", end="", flush=True)

                    log_transcript(room_id, "火山 ASR", "QIQI", txt)
                    await handle(txt)
        except websockets.ConnectionClosed:
            pass

    rtask = asyncio.create_task(reader())

    # 7. 主循环：读取 ffmpeg stdout → 发送 WebSocket
    seq = AUDIO_START_SEQ - 1
    total = 0
    ts = time.time()
    print(f"\n🔊 开始 (Ctrl+C 停止)...\n")

    try:
        loop = asyncio.get_event_loop()
        while ff.poll() is None:
            chunk = await loop.run_in_executor(None, ff.stdout.read, CHUNK_SIZE)
            if not chunk:
                break
            seq += 1
            await ws.send(audio_frame(chunk, seq))
            total += len(chunk)
            await asyncio.sleep(CHUNK_MS / 1000.0)

        if ws.state == websockets.protocol.State.OPEN:
            await ws.send(audio_frame(b"", seq + 1, last=True))
    except websockets.ConnectionClosed:
        raise  # 让上层重连逻辑处理
    except KeyboardInterrupt:
        return
    finally:
        elapsed = time.time() - ts
        print(f"\n  时长: {elapsed:.0f}s  |  音频: {total/1024:.0f}KB  |  包: {seq}")
        rtask.cancel()
        try:
            await rtask
        except asyncio.CancelledError:
            pass
        await ws.close()
        ff.terminate()
        try:
            ff.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ff.kill()
        print("  已停止\n")


def main():
    if not LOCAL and (not VOLC_APP_ID or not VOLC_ACCESS_TOKEN):
        print("❌ 请在 .env 中设置 VOLC_APP_ID 和 VOLC_ACCESS_TOKEN")
        sys.exit(1)

    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
    except Exception:
        print("❌ 未找到 ffmpeg")
        sys.exit(1)

    room = sys.argv[1] if len(sys.argv) > 1 else os.getenv("DOUYIN_ROOM_URL", "")
    if not room:
        print("用法: python douyin_interact.py <直播间URL>")
        sys.exit(1)

    room_id = None if room == "--both" else extract_room_id(room)
    if LOCAL:
        import local_asr
        local_asr.prepare()
    asyncio.run(run_both() if room_id is None else run_both((room_id,)) if room_id in ROOMS else run(room_id))


if __name__ == "__main__":
    main()
