# 抖音直播互动助手 · 部署与运维说明

这是一个面向抖音直播间的 AI 语音识别与弹幕互动示例仓库，仅包含通用代码与文档。密钥、登录态、房间配置和账本请全部放在本机 `.env`、`monitor/.env` 与 `.local/` 中，严禁提交到公开仓库。

## 核心能力与 ASR 降级链

- **在线优先降级链**（`ZHIBO_ASR=gemini`）：
  1. **主力**：`Gemini Live`（`gemini-transcribe-live-1`，含自定义热词 `customVocabulary`）。
  2. **在线热备**：`Cloudflare Workers AI` `@cf/openai/whisper-large-v3-turbo` — 自动通过 `workers_ai_check.build_initial_prompt(gift_exhibition=...)` 注入**核心与未点亮展馆礼物词表（去重、不截断、上限 180 字符）**。
  3. **本机兜底**：仅在 Workers AI 不可用、返回 `401/403/429` 或连续失败 3 次时降级至本机 `Qwen3-ASR-1.7B`（后台仍持续等待 Gemini 恢复）。
- **无 GPU 服务器（Linux VPS）与 macOS 纯云端模式**：
  - 安装精简依赖（不含 `torch` / `transformers` / `accelerate`）：`pip install -r requirements-nogpu.txt && playwright install chromium`（macOS 先 `brew install ffmpeg`）。
  - 健康检查（不加载 CUDA/Qwen）：`python launcher.py check-nogpu`。
  - 启动命令：Linux VPS / macOS 用 `./bin/zhibo-nogpu.sh watch`（Windows 用 `bin\zhibo-nogpu.cmd watch`，或通用 `python -u launcher.py nogpu watch`）。此模式强制禁止加载本地 Qwen/CUDA。
  - 无头策略：仅无图形环境的 Linux VPS 默认无头，macOS 与 Windows 桌面默认保留可见浏览器窗口（可用 `ZHIBO_HEADLESS=true/false` 覆盖）。

## 授权公屏 `@bot` 指令

严格按 `GIFT_CHAT_ALLOW_DISPLAY_IDS` / `UID` / `secUid` 白名单鉴权（不按昵称放行）：

1. **聊天静默开关**：`@bot 闭嘴`（回复 `s收到，先闭麦旁听`）；`@bot 开工`（回复 `s开工啦`）。
2. **Apex/Super 模式**：`@bot Elune light your path`（大小写不敏感，允许末尾可选 `.`/`!`/`。`/`！`）→ 切换至置顶模型并分 2 条弹幕发送：`愿风指引你的道路`、`Lock disengaged. Apex mode activated.`。
3. **恢复默认模型链**：`@bot static mode`（回复 `static mode`）。
4. **拒绝清空记忆**：`@bot flush-memory`（回复 `Command rejected. Memory flush denied.`）。
5. **公屏送礼指令**：支持 `1～10` 件与常见量词，按总价校验余额、预算和授权阈值。
6. **授权提问**：其余 `@bot <问题>` 由当前模型回答。

## 安全与运维规范

- 严禁提交 `.env`、`monitor/.env`、`.local/`、`logs/`、`browser_data/`、`models/` 或任何密钥/Cookie/账本。
- `browser_data/` 绑定机器登录态，切机需重新执行 `python relogin.py` 扫码。
- 正式模式涉及公开发言与钻石消费，测试或巡检请优先使用 `preview` 模式。
- 遇到验证码交给人工处理，严禁代授权、充值、补送或发测试弹幕。
- 本地被动礼物统计命令：`python gift_stats.py`（支持 `--day YYYY-MM-DD`、`--room 房间号`、`--top N`）。
