"""Speech recognition with local, online and dual modes."""
import asyncio
import os
from functools import cache
from pathlib import Path

MODEL = Path(__file__).resolve().parent / "models" / "qwen3-asr-1.7b"
REPO = "Qwen/Qwen3-ASR-1.7B-hf"


class QwenRecognizer:
    def __init__(self):
        if not (MODEL / "model.safetensors").is_file():
            raise RuntimeError("缺少 Qwen3-ASR-1.7B 权重，请运行安装依赖.bat")
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        import torch
        if not torch.cuda.is_available():
            raise RuntimeError("未检测到 CUDA，请检查显卡驱动和 PyTorch GPU 版本")
        from transformers import AutoModelForMultimodalLM, AutoProcessor
        print("正在加载 Qwen3-ASR-1.7B", torch.cuda.get_device_name(), flush=True)
        self.processor = AutoProcessor.from_pretrained(MODEL, local_files_only=True)
        self.model = AutoModelForMultimodalLM.from_pretrained(
            MODEL, device_map="cuda:0", dtype=torch.bfloat16,
            local_files_only=True, use_kernels=False, attn_implementation="sdpa"
        ).eval()
        print("Qwen3-ASR-1.7B 已就绪", self.model.device, self.model.dtype, flush=True)

    def transcribe(self, raw):
        import numpy as np
        import torch
        audio = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768
        if len(audio) < 6400 or np.max(np.abs(audio)) < .002:
            return ""
        with torch.inference_mode():
            data = self.processor.apply_transcription_request(
                audio=audio, language="Chinese", return_tensors="pt"
            ).to(self.model.device, self.model.dtype)
            output = self.model.generate(**data, do_sample=False, max_new_tokens=96)
            tokens = output[:, data["input_ids"].shape[1]:]
            text = self.processor.decode(tokens, return_format="transcription_only")
            return (text if isinstance(text,str) else text[0]).strip()


@cache
def gpu():
    return QwenRecognizer()


def recognize(raw):
    return gpu().transcribe(raw)


def phrases(pipe):
    """16 kHz mono s16le. Empty chunks mark silent boundaries for ASR handover."""
    import webrtcvad
    vad = webrtcvad.Vad(2)
    data = bytearray()
    speech = quiet = 0
    while True:
        block = pipe.read(16000)
        if not block:
            if speech >= 8:
                yield bytes(data)
            return
        data.extend(block)
        for i in range(0, len(block)-639, 640):
            if vad.is_speech(block[i:i+640],16000):
                speech += 1
                quiet = 0
            else:
                quiet += 1
        if len(data) >= 224000 or (len(data) >= 80000 and quiet >= 14):
            yield bytes(data) if speech >= 8 else b""
            data.clear()
            speech = quiet = 0

import threading
_inference_lock = threading.Lock()


def serial_recognize(raw):
    with _inference_lock:
        return recognize(raw)


def no_gpu():
    return os.getenv("ZHIBO_NO_GPU", "false").strip().lower() in ("1", "true", "yes")


def mode():
    default = "dual" if os.getenv("WORKERS_AI_ENABLED","true").lower()=="true" else "local"
    choice = os.getenv("ZHIBO_ASR", default).strip().lower()
    if choice not in ("gemini", "online", "local", "dual"):
        raise RuntimeError("ZHIBO_ASR 仅支持 gemini、online、local、dual")
    return choice


def prepare():
    choice = mode()
    if no_gpu():
        if choice in ("local", "dual"):
            raise RuntimeError("无 GPU 模式仅支持在线识别（ZHIBO_ASR=gemini 或 online），禁止加载本地 Qwen/CUDA")
        if choice == "gemini":
            print("无 GPU 纯云端模式：Gemini Live 主转写 + Workers AI 备选（不加载本地 Qwen/CUDA）")
            return
    if choice == "gemini":
        print("Gemini 实时语音转写，直播音频将发送至 Google，异常时改用本机 Qwen")
    elif choice == "online":
        print("Workers AI 在线转写，所有检测到的语音片段将发送到 Cloudflare")
        from workers_ai_check import connect
        try:
            connect()
        except Exception as exc:
            raise RuntimeError("Workers AI 连接失败，请检查 Wrangler 登录和网络，或使用 zhibo-local") from exc
    else:
        print("Qwen 本地识别 + Workers AI 点名复核" if choice == "dual" else "Qwen 仅本地识别")
        gpu()


async def stream(ff, handle, candidate, label="", *, on_gift=None, on_transcript=None, gift_catalog=None, gift_exhibition=None):
    from functools import partial
    import gift_alert
    match = partial(gift_alert.match, catalog=gift_catalog, hall=gift_exhibition)
    from voice_notify import is_request
    def report(model, text):
        shown = "[语音转达，正文已隐藏]" if is_request(text) else text
        print(label, f"[{model}]", shown, flush=True)
        if on_transcript:
            on_transcript(model, shown)
    choice = mode()
    started_in_gemini = choice == "gemini"
    review_pcm = None
    if choice in ("online", "dual"):
        from workers_ai_check import review_pcm
    queue = asyncio.Queue(2)
    loop = asyncio.get_running_loop()
    waiting = False
    online_failures = 0

    def _get_review_pcm():
        nonlocal review_pcm
        if review_pcm is None:
            from workers_ai_check import review_pcm as _rp
            review_pcm = _rp
        return review_pcm

    async def _select_gemini_fallback():
        if no_gpu():
            if os.getenv("WORKERS_AI_ENABLED", "true").lower() == "true":
                try:
                    from workers_ai_check import connect as _cf_connect
                    await asyncio.wait_for(asyncio.to_thread(_cf_connect), timeout=10)
                except Exception as exc:
                    print(label, "无 GPU 模式：Workers AI 暂不可用，继续在线重试等待 Gemini 恢复", type(exc).__name__, flush=True)
            print(label, "无 GPU 模式：切换为在线 Workers AI 备选，后台等待 Gemini 恢复", flush=True)
            return "online"
        if os.getenv("WORKERS_AI_ENABLED", "true").lower() == "true":
            try:
                from workers_ai_check import connect as _cf_connect
                await asyncio.wait_for(asyncio.to_thread(_cf_connect), timeout=10)
                print(label, "切换为在线 Workers AI 备选，后台等待 Gemini 恢复", flush=True)
                return "online"
            except Exception as exc:
                print(label, "在线 Workers AI 不可用，改用本地 Qwen", type(exc).__name__, flush=True)
        print(label, "切换为本地 Qwen，后台等待 Gemini 恢复", flush=True)
        return "local"

    async def wait_voice():
        nonlocal waiting
        opened = loop.time()
        waiting = True
        try:
            async with asyncio.timeout(30):
                while True:
                    started, raw, text, _, source = await queue.get()
                    if started < opened:
                        continue
                    local = gift_alert.voice_answer(text)
                    if local is False or match(text):
                        return False
                    if source == "online" or (source == "dual" and local is True):
                        cloud = await asyncio.to_thread(_get_review_pcm(), raw, gift_exhibition=gift_exhibition)
                        report("Workers AI", cloud)
                        local = gift_alert.voice_answer(cloud)
                    if local is not None:
                        return local
        except Exception as exc:
            print(label, "未获主播确认", type(exc).__name__)
            return False
        finally:
            waiting = False

    async def consume():
        nonlocal choice, online_failures
        next_request = 0
        while True:
            started, raw, text, kind, source = await queue.get()
            if loop.time()-started > 12:
                continue
            first_gift = match(text)
            cloud = ""
            if source == "online":
                if loop.time() < next_request:
                    continue
                try:
                    text = await asyncio.to_thread(_get_review_pcm(), raw, gift_exhibition=gift_exhibition)
                    online_failures = 0
                except Exception as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    online_failures += 1
                    if started_in_gemini and not no_gpu() and (status in (401, 403, 429) or online_failures >= 3):
                        print(label, "在线 Workers AI 不可用/限流，降级为本地 Qwen 兜底", status or type(exc).__name__, flush=True)
                        choice = "local"
                        next_request = 0
                        continue
                    delay = 60 if status in (401,403,429) else 5
                    print(label, "在线转写失败", status or type(exc).__name__, delay, "秒后重试")
                    next_request = loop.time()+delay
                    continue
                if not text:
                    continue
                report("Workers AI", text)
            elif source == "dual" and kind != "followup" and loop.time() >= next_request:
                next_request = loop.time()+15
                try:
                    cloud = await asyncio.wait_for(asyncio.to_thread(_get_review_pcm(), raw, gift_exhibition=gift_exhibition),15)
                    report("Workers AI 复核", cloud)
                    if not cloud or candidate(cloud) != "exact":
                        print(label,"云端未确认点名，跳过")
                        continue
                    if kind == "possible":
                        text = cloud
                except Exception as exc:
                    print(label,"云端复核失败，仅使用明确的本地点名",type(exc).__name__)
                    next_request = loop.time()+60
            if is_request(text) or is_request(cloud):
                if is_request(text) and candidate(text)=="exact" and loop.time()-started<=20:
                    await handle(text)
                continue
            gifts_locked = os.getenv("AUTO_VOICE_GIFTS", "false").lower() != "true"
            allow_only = gift_alert.active_gift_allowlist()
            cloud_gift = match(cloud)
            gift = first_gift or match(text) or cloud_gift
            if gift:
                if source == "dual" and first_gift != cloud_gift:
                    print(label, "礼物口令未获双模型一致确认，跳过")
                elif on_gift and loop.time()-started <= 20:
                    if isinstance(gift, gift_alert.Gift):
                        if source == "dual" and isinstance(cloud_gift, (*gift_alert.SUGGESTED_TYPES, gift_alert.IndirectGift)):
                            gift = cloud_gift
                        await on_gift(gift, source, wait_voice)
                    else:
                        await on_gift(gift, source)
                gift_declined = gifts_locked or gift_alert.is_gift_restricted(gift)
                if not (gift_declined and candidate(text) and loop.time()-started <= 20):
                    continue
            elif "送我" in text and "礼物" in text and not gifts_locked and (not allow_only or any(name in gift_alert.normalize(text) for name in allow_only)):
                print(label, "礼物口令未精确匹配，不送礼、不回复")
                continue
            if candidate(text) and loop.time()-started <= 20:
                await handle(text)
    task = asyncio.create_task(consume())
    pending_stem = ""
    pending_until = 0.0

    def enqueue(text, raw, source):
        nonlocal pending_stem, pending_until
        now = loop.time()
        if waiting:
            pending_stem = ""
            pending_until = 0.0
            if queue.full():
                queue.get_nowait()
            queue.put_nowait((now, raw, text, candidate(text), source))
            return
        if source != "dual" and pending_stem:
            if now <= pending_until:
                stitched = pending_stem + text
                pending_stem = ""
                pending_until = 0.0
                if isinstance(match(stitched), gift_alert.Gift):
                    print(label, f"[拼句礼物口令] {stitched}", flush=True)
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait((now, raw, stitched, "exact", source))
                    return
            else:
                pending_stem = ""
                pending_until = 0.0
        if source != "dual" and os.getenv("AUTO_VOICE_GIFTS", "false").lower() == "true":
            stem = gift_alert.gift_stem(text)
            if stem and not match(text):
                pending_stem = stem
                pending_until = now + gift_alert.GIFT_STEM_WINDOW
                print(label, f"[等待补全礼物名 {int(gift_alert.GIFT_STEM_WINDOW)}s] {stem}", flush=True)
                return
        kind = candidate(text)
        if kind:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait((now, raw, text, kind, source))

    def emit(text):
        if task.done():
            task.result()
        report("Gemini Live", text)
        enqueue(text, None, "gemini")

    retry = None
    try:
        if choice == "gemini":
            from gemini_live import transcribe, reconnect
            if await transcribe(ff.stdout, emit):
                raise ConnectionError("音频流中断")
            choice = await _select_gemini_fallback()
            ready, resume = asyncio.Event(), asyncio.Event()
            retry = asyncio.create_task(reconnect(ff.stdout, emit, ready, resume))
        chunks = phrases(ff.stdout)
        while True:
            if retry and (ready.is_set() or retry.done()):
                resume.set()
                if await retry:
                    raise ConnectionError("音频流中断")
                ready.clear()
                resume.clear()
                choice = await _select_gemini_fallback()
                retry = asyncio.create_task(reconnect(ff.stdout, emit, ready, resume))
            raw = await asyncio.to_thread(next, chunks, None)
            if raw is None:
                raise ConnectionError("音频流中断")
            if not raw:
                continue
            if task.done():
                await task
            if choice == "online":
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait((loop.time(),raw,"",None,choice))
                continue
            text = await asyncio.to_thread(serial_recognize,raw)
            if text:
                report("Qwen", text)
                enqueue(text, raw, choice)
    finally:
        tasks = [task, retry] if retry else [task]
        for pending in tasks:
            pending.cancel()
        ff.kill()
        ff.wait()
        await asyncio.gather(*tasks, return_exceptions=True)
