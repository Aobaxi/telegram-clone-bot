# Telegram 频道克隆机器人

![Language](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)
![CI](https://github.com/Aobaxi/telegram-clone-bot/actions/workflows/ci.yml/badge.svg)

用你自己的 Telegram 账号，把一个频道整个搬进另一个频道。帖子、相册、视频、文件、置顶、评论区都能一起带过去。中途断了能接着搬，重启不会重复发，源频道更新了也会自己跟上。

没有菜单，也没有 `/clone` 这种命令。给 bot 发个链接就完事：

```
发频道链接        → 在你账号里建个副本，开始整批搬
发帖子链接        → 存进收藏频道
转发图片/视频/文件 → 也存进收藏频道
```

## 能做的事

- **整批克隆**：按消息 id 从小到大逐条搬，相册（`grouped_id`）成组搬过去，不会散开。
- **断点续跑**：每条成功后把 `last_id` 落盘，断电、重启都从断点接着跑，不重发。
- **评论一起搬**：给副本建一个讨论组，把源帖下的评论按时间节点搬过去。
- **置顶同步**：源频道换了置顶，副本跟着换。
- **自动跟新**：`follow` 模式下定时探源，有新的就接着搬。
- **防 FloodWait**：自己压节奏，可以配备用发帖号轮流发，单个号也有速率上限。
- **防转发频道**：碰上开了 `ChatForwardsRestricted` 的，自动改成「下载再上传」。
- **贴纸过滤**：webm / tgs 贴纸、自定义 emoji 不会被当成普通媒体搬进去。
- **代理自动探测**：本机 Clash 换了端口（比如 7890 → 7897），它自己找得到。
- **本机 HTTP API**：`api_call.py` 可以从别的脚本里调这个 bot。

## 目录

```
.
├── config.example.json     # 复制成 config.json 填 api_id / api_hash
├── requirements.txt
└── simplebot/
    ├── bot.py              # 主程序（长驻 userbot）
    ├── watch_simple.py     # 外部探活、看状态
    ├── check_autoupdate.py # 只读检查：源最新 id 比本地 last_id 领先多少
    ├── api_call.py         # 本机 API 调用示例
    └── proxycfg.py         # 代理端口自动探测
```

跑起来之后会生成这些，别提交：

```
config.json
sessions/ops.session
simplebot/simple_state.json
simplebot/simplebot.log
simplebot/tmp/
```

## 跑起来

要 Python 3.10 以上，一个能看目标频道的 Telegram 账号（建议用小号），还有在 https://my.telegram.org 申请到的 `api_id` / `api_hash`。

```bash
pip install -r requirements.txt
cp config.example.json config.json    # 然后填你自己的 api_id / api_hash
python simplebot/bot.py --login       # 按提示输手机号、验证码、两步验证密码
python simplebot/bot.py               # 正式跑
```

登录态存在 `sessions/ops.session`。之后在你自己的 Telegram 收藏夹里，给 bot 账号发一个频道链接（`https://t.me/xxx` 或 `@xxx`），它就开始建副本、开始搬了。

## 配置

都是环境变量，不填用默认值。

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `SIMPLE_SESSION` | session 文件名 | `ops` |
| `SIMPLE_STATE` | 状态文件名 | `simple_state.json` |
| `SIMPLE_LOG` | 日志文件名 | `simplebot.log` |
| `SIMPLE_TMP` | 临时目录 | `tmp` |
| `SIMPLE_ALT_SESSION(S)` | 备用发帖号 session，逗号分隔 | 空 |
| `MOVE_BOT_TOKEN` | 中转 bot 的 token，可选 | 空 |
| `CLONE_HOME` | 仓库根目录，`check_autoupdate.py` 用 | 自动推断 |

## 本机 API

```bash
curl http://127.0.0.1:8765/status
```

端口和具体接口在 `bot.py` 的 `ApiHandler` 里。

## 踩过的坑

同一个 session 不能并发复制。把 `ops.session` 拷一份拿去另开连接会报 `AuthKeyDuplicatedError`，而且 key 会被永久吊销。要只读探活，另开一把独立的 key，`check_autoupdate.py` 就是这么做的。

防转发频道只能下载再上传，速度看你的带宽和 Telegram 那边的限速。

FloodWait 是常态，程序本身有退避和自压节奏，但别同时开多个实例。

源频道的老帖如果文件已经被 Telegram 清理，只能跳过并记一笔（`pending_skip`），不会把队列卡死。

只搬你有权访问的内容。公开频道也有版权。

## 免责

本项目只用于个人备份和学习。用之前请确认你对要搬的内容有访问和复制权限，也遵守 Telegram 的服务条款。因为滥用导致的封号、版权纠纷，后果得自己担。

## License

MIT
