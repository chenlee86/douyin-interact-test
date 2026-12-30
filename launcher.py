import os, sys, subprocess, asyncio, re
from pathlib import Path

def check():
    print("Python",sys.version, "虚拟环境",sys.prefix != sys.base_prefix)
    if sys.prefix == sys.base_prefix: raise RuntimeError("请安装虚拟环境")
    print("FFmpeg",subprocess.check_output(["ffmpeg","-version"]).splitlines()[0].decode())
    subprocess.run([sys.executable,"-m","pip","check"],check=True)
    import douyin_chat, douyin_interact, llm_engine, websockets, httpx, local_asr, inspect
    assert "additional_headers" in inspect.signature(websockets.connect).parameters
    print("依赖正常，WebSocket",websockets.__version__)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chromium")
        print("浏览器正常",browser.version)
        browser.close()
    from dotenv import dotenv_values
    if not Path(".env").exists(): raise RuntimeError("缺少 .env")
    cfg = dotenv_values(".env")
    keys = ["LLM_MODEL","LLM_PROVIDER","DRY_RUN","ASR_BACKEND"]
    if cfg.get("LLM_PROVIDER") == "gemini_free":
        from gemini_free import GeminiFreeProvider, ledger, today
        provider = GeminiFreeProvider(cfg["LLM_MODEL"])
        used, blocked = ledger(today(), "status", provider.limit)
        limit = "本地不限次" if provider.limit is None else f"上限 {provider.limit} 次"
        stopped = bool(blocked) or (provider.limit is not None and used >= provider.limit)
        print(f"Gemini 当日回复请求 {used} 次（{limit}），已停用 {stopped}")
    elif cfg.get("LLM_PROVIDER") == "openai":
        keys.extend(["LLM_BASE_URL","LLM_API_KEY"])
    if douyin_interact.LOCAL:
        if local_asr.no_gpu():
            local_asr.prepare()
            print("识别模式 无 GPU 纯云端 (Gemini Live + Workers AI)")
            if os.getenv("WORKERS_AI_ENABLED", "true").lower() != "false":
                try:
                    import workers_ai_check
                    workers_ai_check.connect()
                    print("Workers AI 备选已就绪")
                except Exception as exc:
                    print("Workers AI 备选暂未就绪（可先忽略或运行 wrangler login）:", type(exc).__name__)
        else:
            print("识别设备",local_asr.gpu().model.device)
    else:
        keys.extend(["VOLC_APP_ID","VOLC_ACCESS_TOKEN","VOLC_RESOURCE_ID"])
    missing = [k for k in keys if not cfg.get(k)]
    if missing: raise RuntimeError("缺少配置 "+", ".join(missing))
    print("配置齐全，直播间可在启动时输入。")

def start():
    os.environ["DRY_RUN"]="true"
    mode_cmd = sys.argv[1]
    if mode_cmd in ("nogpu", "cloud"):
        os.environ["ASR_BACKEND"] = "cuda"
        os.environ["ZHIBO_NO_GPU"] = "true"
        os.environ.setdefault("ZHIBO_ASR", "gemini")
        os.environ.setdefault("WORKERS_AI_ENABLED", "true")
    elif mode_cmd == "quick":
        os.environ["ASR_BACKEND"] = "cuda"
        os.environ.setdefault("ZHIBO_ASR","gemini")
    import douyin_interact as app
    if os.getenv("AUTO_VOICE_GIFTS") == "true":
        print("正式模式已开启语音实付：1～3000 钻明确口令精确匹配免确认，委婉索礼、谐音或纠错需主播确认，≥3001 钻需本机或 Telegram 同意。两房每天共 40000 钻。preview 禁止赠送。")
    quick = mode_cmd in ("quick", "nogpu", "cloud")
    if mode_cmd in ("nogpu", "cloud"):
        arg = sys.argv[2].strip() if len(sys.argv) > 2 else "watch"
    elif quick:
        arg = sys.argv[2].strip() if len(sys.argv) > 2 else ""
    else:
        arg = input("回车轮询两间、自动回复并按配置送礼，1 或 2 单选，preview 仅预览：").strip()
    silent = arg.lower() == "watch"
    if silent:
        arg = ""
    app.SHOW_ON_START = not silent
    app.AUTO_REPLY_ROOMS = frozenset()
    quick = arg.lower() != "preview"
    if not quick:
        quick = False
        arg = ""
    if not arg:
        if quick:
            app.AUTO_REPLY_ROOMS = frozenset(app.ROOMS)
            os.environ["DRY_RUN"]="false"
        print("后台检查两个房间，确认开播后才打开互动窗口。Ctrl+C 停止。" if silent
              else "打开浏览器检查两个房间，之后转入后台监控。Ctrl+C 停止。")
        sys.argv=[sys.argv[0],"--both"]
        app.main()
        return
    room = {"1":app.ROOMS[0],"2":app.ROOMS[1]}.get(arg,arg)
    match = re.fullmatch(r"(?:https?://live\.douyin\.com/)?([0-9]+)/?(?:[?#].*)?",room)
    if not match: raise RuntimeError("请输入 live.douyin.com 数字直播间链接")
    if quick and match[1] in app.ROOMS:
        app.AUTO_REPLY_ROOMS = frozenset([match[1]])
        os.environ["DRY_RUN"]="false"
        print("公开自动回复已开启，限本房间进房问候、SPICA 点名和后续接话。Ctrl+C 停止。")
    else:
        print("仅预览，不发送。按 Ctrl+C 停止。")
    sys.argv=[sys.argv[0],match[1]]
    app.main()

try:
    if sys.argv[1]=="check": check()
    elif sys.argv[1]=="check-nogpu":
        os.environ["ZHIBO_NO_GPU"] = "true"
        os.environ.setdefault("ZHIBO_ASR", "gemini")
        check()
    elif sys.argv[1] in ("start","quick","nogpu","cloud"): start()
    else:
        from huggingface_hub import snapshot_download
        from local_asr import MODEL, REPO
        snapshot_download(REPO, local_dir=MODEL, allow_patterns=["*.json","*.jinja","model.safetensors"])
except KeyboardInterrupt:
    print("已停止")
except Exception as e:
    print("执行失败",type(e).__name__,str(e) if isinstance(e,RuntimeError) else "请检查网络、FFmpeg 和依赖安装")
    sys.exit(1)
