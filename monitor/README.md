# S23 开播监控

监控房间 https://live.douyin.com/10000000001 。每约 30 秒用独立匿名浏览器页面检查一次，不依赖 Windows 登录状态。不发送弹幕。优先读取当前房间公开页面内 roomStore 的直播状态，缺失时结合直播媒体和播放或直播中标记判断。检测到开播时推送开播通知，连续两次下播后通知结束。首次检测为下播时不推送。连续 10 次无法判断时尝试报警并重启。上次状态存入 /var/lib/douyin-watch/watch-state.json。

在 S23 上用 systemctl status douyin-watch 查看服务，用 journalctl -u douyin-watch -n 30 查看最近检测结果。停止用 systemctl stop douyin-watch，恢复用 systemctl start douyin-watch。修改 /opt/douyin-watch/.env 后执行 systemctl restart douyin-watch。不要公开 .env。通知密钥轮换后也需更新本机 monitor 目录的 .env。

S23 使用系统 Chromium。Telegram 单独经本机 sing-box HTTP 代理 127.0.0.1:50002 连接。Bark 和抖音不使用此代理。
新增 douyin-watch@10000000002.service，使用 WATCH_ROOM_ID 和独立 StateDirectory。原房间沿用 douyin-watch.service 和原状态文件，不要为同一房间重复启动模板。
S23 当前监控使用各自 systemd drop-in 覆盖代理到 127.0.0.1:50071，依赖 douyin-notify-proxy，DNS 仅在两个监控服务内单独设置。原系统代理未修改。
