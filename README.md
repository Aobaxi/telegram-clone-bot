# Telegram 频道克隆搬运 Bot

![Language](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)
![CI](https://github.com/Aobaxi/telegram-clone-bot/actions/workflows/ci.yml/badge.svg)
![Status](https://img.shields.io/badge/status-active-brightgreen)

用你自己的 Telegram 账号，把一个公开频道**整批搬**到你自己的频道里：帖子、相册、视频、文件、置顶、评论区（讨论组）都能一起搬，断点续跑、重启不重复、自动跟新。

没有菜单，没有 `/clone` 命令。**发一个链接就出结果**。

```
发频道链接        → 在你的账号里建一个副本，整批搬（断点续跑）
发帖子链接        → 收进收藏频道
转发图片/视频/文件 → 收进收藏频道
```

## 能做什么

- **整批克隆**：按消息 id 升序逐条搬，支持相册（grouped_id）成组搬运。
- **断点续跑**：每条成功后落盘 `last_id`，断电/重启从断点继续，不重复发。
- **评论区一起搬**：自动为副本建立讨论组，把源帖的评论按时间节点搬过去。
- **置顶同步**：源频道置顶变了，副本跟着换。
- **自动跟新**：`follow` 模式下定时探源，有新帖自动接上。
- **防 FloodWait**：自压节奏、多号轮发（可选备用发帖号），单号限速。
- **防转发频道**：开了 `ChatForwardsRestricted` 的频道，自动切换为「下载再上传」。
- **表情包过滤**：webm / tgs 贴纸、自定义 emoji 不会当成普通媒体搬进去。
- **代理自动探测**：本机 Clash 等代理端口变了（7890 → 7897）也能自己找到。
- **本机 HTTP API**：`api_call.py` 可以从任何脚本调这个 bot。

## 目录结构

```
.
├── config.example.json     # 复制成 config.json 填 api_id / api_hash
├── requirements.txt
└── simplebot/
    ├── bot.py              # 主程序（长驻 userbot）
    ├── watch_simple.py     # 外部探活 / 看状态
    ├── check_autoupdate.py # 只读检查：源最新 id 与本地 last_id 差多少
    ├── api_call.py         # 本机 API 调用示例
    └── proxycfg.py         # 代理端口自动探测
```

运行时会生成（**不要提交**）：

```
config.json          # api_id / api_hash
sessions/ops.session # 登录态
simplebot/simple_state.json  # 频道状态、游标
simplebot/simplebot.log
simplebot/tmp/
```

## 快速开始

### 1. 准备

- Python 3.10+
- 一个 Telegram 账号（建议小号，能看目标频道即可）
- 在 https://my.telegram.org 申请 `api_id` / `api_hash`

```bash
pip install -r requirements.txt
cp config.example.json config.json
# 编辑 config.json，填入你自己的 api_id / api_hash
```

### 2. 首次登录

```bash
python simplebot/bot.py --login
```

按提示输入手机号、验证码、两步验证密码。登录态存到 `sessions/ops.session`。

### 3. 跑起来

```bash
python simplebot/bot.py
```

然后在自己的 Telegram「收藏夹」里给 bot 账号发一个频道链接（`https://t.me/xxx` 或 `@xxx`），它会在你的账号里建副本并开始搬。

## 常用配置（环境变量）

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `SIMPLE_SESSION` | session 文件名 | `ops` |
| `SIMPLE_STATE` | 状态文件名 | `simple_state.json` |
| `SIMPLE_LOG` | 日志文件名 | `simplebot.log` |
| `SIMPLE_TMP` | 临时目录 | `tmp` |
| `SIMPLE_ALT_SESSION(S)` | 备用发帖号 session（逗号分隔） | 空 |
| `MOVE_BOT_TOKEN` | 中转 bot token（可选） | 空 |
| `CLONE_HOME` | 仓库根目录（check_autoupdate 用） | 自动推断 |

## 本机 API

```bash
curl http://127.0.0.1:8765/status
```

端口和接口见 `bot.py` 里的 `ApiHandler`。

## 注意事项（都是踩过的坑）

1. **同一个 session 不能并发复制**。复制 `ops.session` 去另开连接 = `AuthKeyDuplicatedError`，会把 key 永久吊销。只读探活请用另一把独立 key（`check_autoupdate.py` 就是）。
2. **防转发频道**只能下载再上传，速度取决于带宽和 Telegram 限速。
3. **FloodWait** 是常态。程序已做退避和自压节奏，但不要同时跑多个实例。
4. **媒体过期**：源频道的老帖如果文件已被 Telegram 清理，只能跳过并记账（`pending_skip`），不会卡住队列。
5. 只搬运**你有权访问**的内容。公开频道也有版权，请自行确认用途。

## 免责声明

本项目仅用于个人备份与学习。使用前请确认你拥有目标内容的访问与复制权限，并遵守 Telegram 的服务条款。因滥用导致的账号封禁、版权纠纷等后果由使用者自负。

## License

MIT
