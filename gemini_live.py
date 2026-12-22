"""Streaming Chinese ASR. Only the verified Gemini key may open a session."""
import asyncio
import base64
import json
import os
import time

import websockets
from gift_alert import GIFT_WORDS
from gemini_free import GeminiFreeProvider, MODEL, ledger, today

URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
SETUP = {"setup": {
    "model": "models/gemini-transcribe-live-1",
    "generationConfig": {"responseModalities": ["TEXT"]},
    "inputAudioTranscription": {"languageCodes": ["cmn-Hans-CN"], "customVocabulary": ["SPICA", "斯派克", "小心心", *GIFT_WORDS]},
}}
ROTATE = 540
MAX_SESSIONS = 60
RETRY_DELAY = 30


class LiveError(Exception):
    pass


async def receive(ws, emit):
    async for frame in ws:
        msg = json.loads(frame)
        if "error" in msg:
            err = msg["error"]
            if err.get("code") in (401,402,403,429) or err.get("status") == "RESOURCE_EXHAUSTED":
                ledger("live:"+today(), "block", MAX_SESSIONS)
            raise LiveError()
        text = msg.get("serverContent",{}).get("inputTranscription",{}).get("text","").strip()
        if text:
            emit(text)
        if "goAway" in msg:
            return
    raise LiveError()


async def session(pipe, emit, key, on_ready=None):
    async with websockets.connect(URL, additional_headers={"x-goog-api-key": key},
                                  proxy=os.getenv("GEMINI_PROXY") or True,
                                  open_timeout=30, close_timeout=2) as ws:
        await ws.send(json.dumps(SETUP))
        ack = json.loads(await asyncio.wait_for(ws.recv(), 8))
        if "setupComplete" not in ack:
            if ack.get("error",{}).get("code") in (401,402,403,429):
                ledger("live:"+today(), "block", MAX_SESSIONS)
            raise LiveError()
        if on_ready:
            await on_ready()
        print("Gemini 实时转写已连接", flush=True)
        reader = asyncio.create_task(receive(ws,emit))
        deadline = time.monotonic()+ROTATE
        raw = None
        try:
            while time.monotonic() < deadline:
                if reader.done():
                    await reader
                    return True
                raw = await asyncio.to_thread(pipe.read, 3200)
                if not raw:
                    break
                audio = {"mimeType":"audio/pcm;rate=16000",
                         "data":base64.b64encode(raw).decode("ascii")}
                await asyncio.wait_for(ws.send(json.dumps({"realtimeInput":{"audio":audio}})), 4)
            await ws.send(json.dumps({"realtimeInput":{"audioStreamEnd":True}}))
            await asyncio.wait({reader}, timeout=1)
            if reader.done():
                await reader
            return raw is None or bool(raw)
        finally:
            reader.cancel()
            await asyncio.gather(reader,return_exceptions=True)


async def transcribe(pipe, emit, on_ready=None):
    """Return True on EOF, False to continue reading the same pipe locally."""
    try:
        auth = GeminiFreeProvider(MODEL)
        while True:
            slot = ledger("live:"+today(), "reserve", MAX_SESSIONS)
            if not slot:
                print("Gemini 实时转写达到连接上限")
                return False
            if not await session(pipe,emit,auth._key(),on_ready):
                return True
            on_ready = None
            print("Gemini 实时转写换新连接")
    except Exception as exc:
        status = getattr(getattr(exc,"response",None),"status_code",None)
        code = getattr(getattr(exc,"rcvd",None),"code",None)
        if status in (401,402,403,429) or code in (1008,1013):
            try:
                ledger("live:"+today(), "block", MAX_SESSIONS)
            except Exception:
                pass
        print("Gemini 实时转写异常", status or code or type(exc).__name__, flush=True)
        return False


async def reconnect(pipe, emit, ready, resume):
    """Keep Qwen reading until setupComplete, then wait for the phrase boundary."""
    async def handover():
        ready.set()
        await resume.wait()
        print("实时转写已从本地 Qwen 自动切回 Gemini", flush=True)

    delay = RETRY_DELAY
    while True:
        await asyncio.sleep(delay)
        eof = await transcribe(pipe, emit, on_ready=handover)
        if eof or ready.is_set():
            return eof
        delay = min(delay * 2, 300)
