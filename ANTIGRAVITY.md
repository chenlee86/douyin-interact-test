# SPICA 运营交接 · 2026 年 12 月 28 日（北京时间）

## 直接发给 Antigravity

> 请接管 SPICA 抖音直播正式运营。若新机尚未部署，请从**私密备份仓** `https://github.com/chenlee86/douyin-interact-private.git`（分支 `main`，直连超时可用 `-c http.proxy=http://127.0.0.1:10808 -c https.proxy=http://127.0.0.1:10808`）拉取至 `D:\1D\douyin-interact-test`（含代码与私有配置 `.env`、`monitor\.env`、`.local\gemini.key`、SQLite 账本）；已有本地目录则先核对同步最新提交。先完整阅读 `ANTIGRAVITY.md` 和 `使用说明.md`。切机前向我确认旧机已全部停止，严禁两机同时运行。核对 `.venv-qwen`、私有配置（严禁输出任何密钥/Token/Cookie/Chat ID）、本机登录态（新机需运行 `重新登录.bat` 扫码）与 `browser_data\lockfile`。已有正式实例就接管观察，没有才用 `cmd.exe /c` 启动唯一 `launcher.py quick "watch"` 后台落盘实例并开启每 5 分钟只读巡检。严禁代我授权、实付测试、发测试弹幕或补送；严禁公屏透露余额和预算；严禁向公开仓 `douyin-interact-test` 提交任何密钥或私有文件。

## 仓库与私有配置隔离

- **私密同步与部署仓（推荐切机/接班使用）**：`https://github.com/chenlee86/douyin-interact-private.git`（`PRIVATE`，分支 `main`），包含完整代码 + `.env`、`monitor\.env`、`.local\gemini.key`、`.local\gemini.sqlite3` 和 `.local\gift-budget.sqlite3`。日常更新提示词、配置或账本快照后同步推送至此私密仓。
- **公开代码仓**：`https://github.com/chenlee86/douyin-interact-test.git`（分支 `main`），仅存放纯代码与文档。严禁向公开仓暂存或提交 `.env`、`monitor\.env`、`.local/`、`logs/`、`browser_data/`、`models/` 或任何密钥。
- `models\qwen3-asr-1.7b`（约 3.81 GB）与 `.venv-qwen` 留在本机；`browser_data\` 受 Windows DPAPI 绑定机器加密，不可跨机复制，新机需运行 `重新登录.bat` 扫码。

## 启动与 5 分钟巡检规范

1. 启动前同时核对无重复 `launcher.py` / `douyin_interact.py` / 项目 Chromium / `ffmpeg` 进程，以及 `browser_data\lockfile` 未被占用。
2. 统一用 `cmd.exe /c` 启动唯一后台落盘实例（避免 PowerShell `>` 产生 UTF-16LE 乱码）：
   ```powershell
   cmd.exe /c "set ZHIBO_ASR=gemini&& set PYTHONUTF8=1&& "".venv-qwen\Scripts\python.exe"" -u launcher.py quick ""watch"" > ""logs\spica-YYYYMMDD-HHMMSS.log"" 2> ""logs\spica-YYYYMMDD-HHMMSS.err"""
   ```
3. 每 5 分钟执行只读巡检（目标双房 `41936537131` 与 `68518845364`，动态按当日日期 `day = time.strftime('%Y-%m-%d')` 检查最新 `logs\spica-*.log`/`.err`、`logs\entry-*.flag`、`logs\transcripts\*{day}*.txt`、`logs\chat-status.log`、`logs\chat-gifts.log`、`.local\gemini.sqlite3`、`.local\gift-budget.sqlite3` 及 `lockfile`）：
   - 双房未开播且一切正常（1 实例、0 异常、无公开页验证阻塞）时，严格仅输出一行：
     `巡检 #N（HH:MM）| 正常｜双房未开播｜<轮数> 轮｜1 实例｜0 异常`
   - 一旦任一房间开播，或出现送礼/预留/失败/授权/409/验证码/转写断流/报错/实例退出，立即查看全部相关记录并用简短中文汇报（未发生的自然验证项标“未验证”）。

## 回复模型三级降级链

- **首选**：`openai/gemini-helium-low`（`http://127.0.0.1:8045/v1`，`max_tokens=2048`）
- **次选**：`openai/xing-vl2.0`（`https://api-maas.teleai.com.cn/v1`）
- **备选（在线版）**：`gemini_free/gemini-3.5-flash-lite`（`GEMINI_DAILY_LIMIT=unlimited`，`GEMINI_PROXY` 按本机代理配置）
- 对 `gemini-helium*` 与 `gemini-4-*` 推理模型均使用 `max_tokens=2048`，避免思考过程截空正文。
- `OpenAI` 主/次选默认 `timeout=8`、`retries=1`，无可用正文时自动切换下一级；`[跳过]` 视为有效结果不触发切换。

## 授权公屏 `@spica` 提问与 Super 模式

- 严格按 `GIFT_CHAT_ALLOW_DISPLAY_IDS` / `UID` / `secUid` 鉴权，**严禁按昵称放行**；明细写入 `logs\chat-gifts.log`。
- **全项目所有 `spica` 匹配均不区分大小写**（语音唤醒词、语音送礼口令、语音转达、公屏 `@spica` 送礼/提问、Super 模式激活均支持 `spica` / `Spica` / `SPICA` / `sPiCa` 等任意大小写及全角 `＠spica`）。
- **优先级**：
  1. **聊天静默开关（仅公屏白名单）**：`@spica 闭嘴`（发 `s收到，先闭麦旁听`，立即暂停语音聊天与公屏 `@spica` 聊天回复，不影响送礼开关/礼物统计/转写/Telegram 转发）；`@spica 开工`（发 `s开工啦`，恢复聊天回复）。
  2. **Super 模式精确激活口令**：`@spica May the winds guide your path`（大小写不敏感，严格整句匹配，不带额外后缀标点）→ 切换模型链置顶 `openai/gemini-4-hydrogen-low`（保留原三级降级链兜底），并原样输出单条回复：
     `Lok'tar ogar! Lock disengaged. Super mode activated.`
  3. **公屏送礼指令**（含 `cea855e` 单件量词修复：个/颗/件/朵/根/瓶/杯/只/张/份，先查原始精确名再剥量词）。
  4. **授权提问**：其余 `@spica <问题>` 由当前模型作答（Super 模式下由 `gemini-4-hydrogen-low` 回答 2～3 句精炼内容，≤ 220 字符，不粘连 `s` 前缀，并自动均衡拆成多条 ≤ 48 字符弹幕依次发送；普通模式下 ≤ 42 字并保留小写 `s` 前缀）。
- 弹幕框有手工草稿时保留并跳过；未确认回显不自动重试。

## Telegram 值守与余额核验

- 使用原通知群和专用机器人 `@spica_douyinbot`（`TG_DEDICATED_BOT_ID=8862173745`），只认绑定的群创建者纯数字 `TG_APPROVER_ID`（`telegram_chat.py` 要求 `isdecimal()`）；Bark 未配置属预期。
- 支持 `/send@spica_douyinbot 转发消息：正文` 与 `@spica_douyinbot 转发消息：正文`（优先第一种），不要替用户发测试弹幕，不要额外启动第二个 `getUpdates` 脚本。
- **余额查询只读双域重试**：`gift_alert.balance()` 依次尝试 `www.douyin.com`（5s）→ `live.douyin.com`（4s）→ `www.douyin.com`（3s）只读 GET；全部失败仍返回 `None` 并终止送礼（严禁跳过余额校验）。

## 直播间收到礼物与送礼人统计（被动只读）

- `gift_stats.py` 自动监听直播间 `WebcastGiftMessage`（WebSocket + HTTP `/webcast/im/fetch/`），按 `msg_id` 去重并对连击做增量（delta）去重计数，绝不重复计算连击帧，也绝不往直播间公屏发送统计。
- 明细持久化至 `.local\room-gifts.sqlite3`（按北京时间日期分日），并同步追加至 `logs\gift-stats\YYYY-MM-DD_房间号.log`。
- 正式模式下每次下播（页面显示“直播已结束”/“已下播”，或后台/可见复查回到未开播）自动向 Telegram 通知群推送本场收到礼物与送礼人排行（含今日累计对比，每场去重只推一次；预览模式不推送）。
- 本地查询命令：`.\.venv-qwen\Scripts\python.exe gift_stats.py`（支持 `--day YYYY-MM-DD`、`--room 房间号`、`--top N`）。

## 送礼权限与红线

| 识别结果 | 总价 1～3,000 钻 | 总价 3,001 钻及以上 |
|---|---|---|
| 完整明确的口令且名称、ID、价格准确匹配（1～10 件） | 程序可直接送出 | 仅等我授权 |
| 委婉索礼（>3,000 钻）、唯一谐音或错字候选（1～10 件） | 先等 QIQI 确认 | QIQI 确认后再等我授权 |
| 超过 10 件、候选不唯一、信息不足或状态异常 | 不送（仅提醒） | 不送（仅提醒） |

- 语音与公屏白名单均支持单次 `1～10` 件多件送礼（如“送五个礼花筒”“@spica 小心心×5”）；按**总价**（单价 × 件数）校验余额、预算与 `3,000` 钻授权阈值；执行时逐件预留并等待平台回执，任一件未确认立即停止且不重试；超过 `10` 件仅提醒不送。
- 当 `AUTO_VOICE_GIFTS=false` 锁定送礼时，所有送礼请求仅向 Telegram 提醒且绝不扣钻，同时 SPICA 正常进入普通回复以轻松口语委婉拒绝（不承诺送礼、不透露余额/预算/锁定配置）。
- 小心心只认 ID `463`、单价 `1` 钻，绝不选 ID `15012`。小星星与小心心不可互换。
- 预算预留前失败可重试 1 次，`reserved=True` 后绝不重试。缺钻仅私聊/通知群提醒，严禁公屏透露余额或预算。
- 两间合计每日上限 `10,000` 钻（北京时间零点重置），同房同礼物冷却 `60` 秒。保留 `.local\gift-budget.sqlite3`。
- 遇到验证码交给用户手动处理；禁止代授权、充值、补送、实付测试、发测试弹幕。

## 开播后重点观察（未发生标“未验证”）

- `cea855e` 量词修复（如“送个小心心”）实播触发
- 白名单账号在 `logs\chat-gifts.log` 的鉴权匹配（如 `displayId=不匹配` 及时报告补充）
- Telegram `/send@spica_douyinbot` 转发消息真实回执
- 余额双域重试在 `www.douyin.com` 偶发超时时的实际表现
- Super 模式精确触发/回复与后续分段回答的弹幕提交及回显
