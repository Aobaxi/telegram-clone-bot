# telegram-clone-bot

用你自己的 Telegram 账号，把一个频道整个搬进另一个频道。帖子、相册、视频、文件、置顶、评论区都跟着走。

```bash
python simplebot/bot.py
```

然后在收藏夹里给 bot 发一个链接，就没别的事了：

```
https://t.me/some_channel   → 在你账号里建个副本，从第一条开始搬
https://t.me/some_channel/1234 → 只搬这一条，存进收藏频道
（直接转发一个视频/文件过来） → 也存进收藏频道
```

不用记命令，没有 `/clone`，也没有菜单。

## 先跑一遍

要 Python 3.10 以上、一个能看目标频道的 Telegram 账号（建议用小号），还有 https://my.telegram.org 里申请到的 `api_id` / `api_hash`。

```bash
pip install -r requirements.txt
cp config.example.json config.json     # 填 api_id / api_hash
python simplebot/bot.py --login        # 输手机号、验证码，有两步验证再输一道
python simplebot/bot.py
```

登录态存在 `sessions/ops.session`，后面不用再登。跑起来之后，在收藏夹里把链接发给这个 bot 账号就行——它会在你的账号下建一个私有频道当副本，然后一条条搬。

想先看一眼进度，另开一个终端：

```bash
python simplebot/check_autoupdate.py   # 源频道最新 id 比本地游标领先多少
curl http://127.0.0.1:8765/status      # bot 自己的状态
```

## 搬的时候它做了这些

按消息 id 从小到大搬，一条成功后把 `last_id` 落盘，所以断电、重启都从断点接着走，不会重复发。

相册会成组搬（`grouped_id`），不会拆散。表情贴纸（webm / tgs）和自定义 emoji 会被过滤掉，不当作普通媒体塞进去。

评论一起搬：给副本建一个讨论组，源帖下的评论按时间线搬过去。

源频道换了置顶，副本跟着换。开了 follow 模式的话，它还会定时去探源，有新帖自动接上。

碰上开了 `ChatForwardsRestricted` 的频道，自动改成先下载再上传。

FloodWait 是常态，它自己压节奏，也可以配一个备用发号轮流发。本机 Clash 换了端口（7890 → 7897）它也能自己找到。

## 配置

都是环境变量，不填就用默认值。

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `SIMPLE_SESSION` | session 文件名 | `ops` |
| `SIMPLE_STATE` | 状态文件名 | `simple_state.json` |
| `SIMPLE_LOG` | 日志文件名 | `simplebot.log` |
| `SIMPLE_TMP` | 临时目录 | `tmp` |
| `SIMPLE_ALT_SESSION(S)` | 备用发号 session，逗号分隔 | 空 |
| `MOVE_BOT_TOKEN` | 中转 bot 的 token，可选 | 空 |
| `CLONE_HOME` | 仓库根目录，`check_autoupdate.py` 用 | 自动推断 |

目录长这样：

```
config.example.json        # 复制成 config.json
requirements.txt
simplebot/
  bot.py                   # 主程序，常驻 userbot
  watch_simple.py          # 外部探活
  check_autoupdate.py      # 只读检查进度
  api_call.py              # 本机 API 的调用示例
  proxycfg.py              # 代理端口探测
```

跑起来后会多出 `sessions/`、`simplebot/simple_state.json`、`simplebot/simplebot.log`、`simplebot/tmp/`，这些别提交。

## 三个坑，踩过

`ops.session` 不能拷一份拿去另开连接，Telegram 会报 `AuthKeyDuplicatedError` 并把 key 永久吊销。要只读探活就另开一把独立 key，`check_autoupdate.py` 就是这么做的。

源频道的老帖如果文件已经被 Telegram 清理，只能跳过并记一笔 `pending_skip`，队列不会卡住，但那条内容是补不回来的。

防转发频道只能下载再上传，速度看你带宽和 Telegram 的限速，别指望跟转发一样快。

## 说明

个人备份和学习用。搬之前确认你有权访问和复制这些内容，也遵守 Telegram 的服务条款。封号、版权纠纷这类后果得自己担。

## License

MIT
