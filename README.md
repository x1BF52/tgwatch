# tgwatch

轻量级 Telegram 广播频道实时监听与转发工具（单进程 Python + Telethon + Debian systemd）。

聚焦**公告 / 羊毛 / 推送广播频道**：关键词、正则与排除词过滤，将可见文字原文（超长按 UTF-16 截断）通过通用 Webhook（原生兼容 `qqbot-push`）或可选 TG 收藏夹纯文本转发。

> **运行语义说明**：本工具为尽力实时监听（Best-Effort），启动前或断网离线期间的历史消息不会自动补拉；仅接收显式白名单内的频道与群组/超级群新消息，硬性拦截所有私聊与官方通知，不向 QQ 发送附件或自动展开隐藏外链。

## 特性

- **极致精简**：无数据库、无队列框架、无 Web 后台、无编译依赖（仅 `telethon` + `python-socks`，兼容 Python 3.10–3.14）。
- **硬性安全边界**：仅监听显式白名单频道与群组/超级群（不支持 `*`，100% 拦截私聊与官方验证码通知）；默认跳过无字纯媒体消息；默认只推可见正文，不自动展开隐藏 URL/按钮链接到 QQ。
- **关键词与正则过滤**：支持多条正则表达式、关键词（`any`/`all`）、排除词；同时配置关键词和正则时默认 `match_mode=all`（同时满足），可选开启隐藏链接参与匹配。
- **原生适配 `qqbot-push`**：UTF-16 精确截断（上限 4000，默认 3800）、内置 QQ 出口全局总速率限流（默认 6 条/分钟、突发 2 条）、检测 `/hook/` 与 `Bearer`/`X-Push-Token` 冲突、强制直连不走代理、禁重定向、记录 `X-Request-Id` 便于排障。
- **独立 Session 与稳健运行**：独立 `tgwatch.session` + `session.lock` + `0700/0600` 权限，与 `tgq` 隔离；断线退避重连、致命会话/配置错误以退出码 `78` 止损停机、支持 `SIGHUP` 热重载规则。

## 安装（Debian / systemd）

```bash
# 本地目录安装
bash install.sh --local

# 或从 GitHub 安装（支持 --gh-proxy）
bash install.sh --repo x1BF52/tgwatch
```

## 常用命令

```bash
tgwatch                                   # 进入中文交互菜单
tgwatch login                             # 登录 Telegram 个人号
tgwatch chats --refresh                   # 拉取已加入的广播频道列表
tgwatch add --name "羊毛监控" --chat @channel --keyword 香港 --regex '\$[1-9]/年' --exclude 广告
tgwatch test-rule all '香港年付 $5/年 限量特价' # 本地离线测试正则与推送截断效果（注意用单引号）
tgwatch notify test                       # 发送 Webhook 测试消息
tgwatch service install                   # 安装并启动 systemd 常驻服务
tgwatch service reload                    # SIGHUP 热重载规则（不断连）
tgwatch log -f                            # 查看实时日志
tgwatch doctor --online                   # 环境与在线连通性自检
```
