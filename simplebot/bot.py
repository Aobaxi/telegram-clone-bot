#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram 频道克隆搬运 —— 零命令。

  发频道链接        → 在你的账号里建一个副本，整批搬（断点续跑）
  发帖子链接        → 收进「🐋 收藏」
  转发图片/视频/文件 → 收进「🐋 收藏」

没有菜单，没有 /clone，没有关键词。发东西就出结果。
"""
import argparse
import asyncio
import json
import os
import random
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    DeleteChannelRequest,
    EditAdminRequest,
    EditPhotoRequest,
    ExportMessageLinkRequest,
    GetFullChannelRequest,
    JoinChannelRequest,
    SetDiscussionGroupRequest,
)
from telethon.tl.functions.contacts import SearchRequest as ContactsSearch
from telethon.tl.functions.contacts import UnblockRequest as ContactsUnblock
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import (
    ExportChatInviteRequest,
    GetDiscussionMessageRequest,
    GetRepliesRequest,
    ImportChatInviteRequest,
    SearchRequest,
    UpdatePinnedMessageRequest,
)
from telethon.tl.types import (
    Channel,
    ChatAdminRights,
    ChatPhotoEmpty,
    DocumentAttributeCustomEmoji,
    DocumentAttributeSticker,
    InputMessagesFilterPinned,
    InputChannel,
    InputChatUploadedPhoto,
    InputFolderPeer,
    InputPeerUser,
    MessageMediaWebPage,
)

ARCHIVE_FOLDER = 1   # Telegram 的「归档」文件夹固定是 id=1

# 表情包/贴纸的判定：webm 视频贴纸、tgs 动态贴纸，以及带 sticker / 自定义 emoji 属性的文档。
# 2026-11-10：源频道里混进来 1474 个 webm「文档」，其实全是表情包，media_only 要能挡住。
STICKER_MIMES = ("video/webm", "application/x-tgsticker", "application/x-tgs")


def is_stickerish(m):
    d = getattr(m, "document", None)
    if not d:
        return False
    mt = (getattr(d, "mime_type", "") or "").lower()
    if mt in STICKER_MIMES:
        return True
    for a in (getattr(d, "attributes", None) or []):
        if isinstance(a, (DocumentAttributeSticker, DocumentAttributeCustomEmoji)):
            return True
    return False

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
SESSION = ROOT / "sessions" / os.getenv("SIMPLE_SESSION", "ops")
CONFIG = ROOT / "config.json"
TOKEN_FILE = ROOT / "move_token.txt"
STATE_PATH = BASE / os.getenv("SIMPLE_STATE", "simple_state.json")
LOG_PATH = BASE / os.getenv("SIMPLE_LOG", "simplebot.log")
TMP_DIR = BASE / os.getenv("SIMPLE_TMP", "tmp")

# pythonw / no-console: keep print() alive by pointing stdout at the log file.
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
if sys.stdout is None:
    sys.stdout = open(str(LOG_PATH), "a", encoding="utf-8", buffering=1)
if sys.stderr is None:
    sys.stderr = sys.stdout

TOKEN = (os.getenv("MOVE_BOT_TOKEN") or (TOKEN_FILE.read_text(encoding="utf-8").strip()
                                        if TOKEN_FILE.exists() else ""))
API = "https://api.telegram.org/bot" + TOKEN + "/"


def _pick_proxy_port() -> int:
    """自动挑本机代理端口：Clash Verge 升级/改设置后 7890 会变 7897，写死就会连不上。"""
    env = os.getenv("SIMPLE_PROXY_PORT")
    if env and env.isdigit():
        return int(env)
    import socket
    for port in (7897, 7890, 7891, 10808, 1080, 2080):
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return port
    return 7897


PROXY_PORT = _pick_proxy_port()
PROXIES = {"http": f"http://127.0.0.1:{PROXY_PORT}", "https": f"http://127.0.0.1:{PROXY_PORT}"}
BOT_USERNAME = os.getenv("SIMPLE_BOT_USERNAME", "xiaohei_move_bot")
ADMIN = int(os.getenv("SIMPLE_ADMIN", "5672187364"))
COLLECTION_TITLE = "🐋 收藏"
# 收藏同步删除的映射：收藏里的消息 id -> 源频道/源消息 id
SAVE_MAP = BASE / "save_map.json"
CLONE_SUFFIX = "(克隆)"
DISCUSSION_SUFFIX = " · 讨论"
# 评论区统一命名：评论提取组 · 源名（不要再叫「xxx · 讨论」，这是 既定规则）
COMMENT_GROUP_PREFIX = "评论提取组"
MAP_DIR = BASE / os.getenv("SIMPLE_MAPS", "maps")
MAX_MB = 1900
UNIT_SLEEP = 2.0
# 本机下载单个媒体最多等多久（秒）。超时就放弃这一帖，绝不无限期卡住整条线。
DL_TIMEOUT = float(os.getenv("SIMPLE_DL_TIMEOUT", "300"))
# 中转没成、只能本机下载时的兜底：这么大的文件下载/上传都太慢，先跳过记档，
# 等中转恢复再单独补（2026-11-09 19:5x：一组 3GB 的大文件把整条克隆线堵了半小时）。
BIG_SKIP_MB = float(os.getenv("SIMPLE_BIG_SKIP_MB", "120"))
# 2026-11-27 主人定：禁止本机下载重传，一律走中转 bot（服务器→服务器直拷）。
# 中转没成时整帖跳过并记档，等中转恢复再补；不再落地任何字节。
NO_DOWNLOAD = os.getenv("SIMPLE_NO_DOWNLOAD", "1") == "1"
# 2026-11-27 22:18 主人补的口径：频道走中转（服务端直拷，不落地），
# 但「群组」这类 bot 进不去、中转也提不出媒体的源，只能账号下载再上传。
# 所以下载重传不是全面放开，只对群组（megagroup）开口子；SIMPLE_GROUP_DL=0 可整体关掉。
GROUP_DL = os.getenv("SIMPLE_GROUP_DL", "1") == "1"


def dl_allowed(source_ent):
    """这条源能不能本机下载重传：频道不行，群组可以。"""
    if not NO_DOWNLOAD:
        return True
    if not GROUP_DL:
        return False
    return bool(getattr(source_ent, "megagroup", False)
                and not getattr(source_ent, "broadcast", False))


class HardFail(Exception):
    """这一帖怎么都过不去，别重试，直接算跳过。"""


# ── 多连接分段下载（2026-11-27 主人提醒：AyuGram 不限速，就是靠并发连接）──
DL_WORKERS = int(os.getenv("SIMPLE_DL_WORKERS", "8"))
DL_PART_MB = float(os.getenv("SIMPLE_DL_PART_MB", "8"))
DL_MIN_PA_MB = float(os.getenv("SIMPLE_DL_PA_MIN_MB", "16"))
DL_TIMEOUT_PA = float(os.getenv("SIMPLE_DL_PA_TIMEOUT", "1800"))
# 2026-11-27 实测：Telegram 把我们这条会话的 getFile 卡在 ~0.3MB/s，8/16 连接
# 拉满也只有 0.3MB/s（限的是账号不是连接），所以并行默认关，靠放宽超时慢慢拉。
DL_PARALLEL = os.getenv("SIMPLE_DL_PARALLEL", "0") == "1"


async def dl_parallel(cli, msg, workers=None, part_bytes=None, out_dir=None):
    """把文件切成 N 段并发拉（每段一个 iter_download），写进同一个文件。

    Telegram 单连接会被限速；AyuGram 这类客户端就是多连接并行把速度拉满的。
    """
    f = getattr(msg, "file", None)
    size = int(getattr(f, "size", 0) or 0)
    media = getattr(msg, "media", None)
    if not size or media is None:
        raise ValueError("没有可分段下载的媒体")
    # iter_download 要 Document/Photo 本体才认 offset，传 MessageMedia* 会被当成整份重下
    loc = getattr(media, "document", None) or getattr(media, "photo", None) or media
    workers = max(1, int(workers or DL_WORKERS))
    part = max(256 * 1024, int(part_bytes or (DL_PART_MB * 1024 * 1024)))
    out_dir = Path(out_dir or TMP_DIR)
    out_dir.mkdir(exist_ok=True)
    ext = getattr(f, "ext", "") or ".bin"
    tmp = out_dir / ("pa_%s_%d%s" % (getattr(msg, "id", 0), int(time.time() * 1000) % 10**9, ext))
    with open(tmp, "wb") as fh:
        fh.truncate(size)
    spans = [(i * part, min(size, (i + 1) * part))
             for i in range((size + part - 1) // part)]
    sem = asyncio.Semaphore(workers)
    prog = [0]

    async def _one(start, end):
        async with sem:
            got = start
            for attempt in range(4):
                try:
                    with open(tmp, "r+b") as fh:
                        fh.seek(got)
                        async for chunk in cli.iter_download(
                                loc, offset=got, limit=end - got, request_size=512 * 1024):
                            fh.write(chunk)
                            got += len(chunk)
                            prog[0] += len(chunk)
                    return
                except Exception as e:
                    if attempt >= 3:
                        raise
                    log("分段重试 %s-%s（%d/4）：%r" % (start, end, attempt + 1, e))
                    await asyncio.sleep(1.5 * (attempt + 1))

    async def _monitor():
        last = 0
        while True:
            await asyncio.sleep(10)
            now = prog[0]
            log("分段进度 %d/%d 字节（%.2f MB/s）"
                % (now, size, ((now - last) / 1048576.0) / 10.0))
            last = now

    mon = asyncio.ensure_future(_monitor())
    t0 = time.time()
    try:
        await asyncio.gather(*[_one(s, e) for s, e in spans])
    finally:
        mon.cancel()
    got = tmp.stat().st_size
    if got != size:
        raise IOError("分段下载不完整：%d/%d" % (got, size))
    log("分段下载完成：%d 字节，%d 段，%.1f 秒（%.1f MB/s）"
        % (size, len(spans), time.time() - t0,
           (size / 1048576.0) / max(0.1, time.time() - t0)))
    return str(tmp)


async def dl_guard(msg):
    """带超时的下载：大文件走多连接分段，卡住就抛 asyncio.TimeoutError。"""
    size = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
    try:
        if DL_PARALLEL and size >= DL_MIN_PA_MB * 1024 * 1024:
            return await asyncio.wait_for(dl_parallel(_client, msg), timeout=DL_TIMEOUT_PA)
        return await asyncio.wait_for(
            _client.download_media(msg, file=str(TMP_DIR) + os.sep), timeout=DL_TIMEOUT_PA)
    except asyncio.TimeoutError:
        _to = DL_TIMEOUT_PA
        log("下载超时（%ds），这一帖放弃：%s" % (_to, getattr(msg, "id", "?")))
        # 清掉可能留下的 0 字节残片
        try:
            for f in os.listdir(TMP_DIR):
                fp = os.path.join(TMP_DIR, f)
                if os.path.isfile(fp) and os.path.getsize(fp) == 0:
                    os.remove(fp)
        except Exception:
            pass
        raise
# ── 自压节奏（既定约束：尽量不要吃 FloodWait）─────────────
# 思路：宁可匀速贴着上限走，也别「猛冲到被罚 7 分钟」。撞一次就降速，
# 干净跑够 5 分钟再一点点加回去。目标值用 SIMPLE_PACE 调（帖/分）。
PACE_PER_MIN = float(os.getenv("SIMPLE_PACE", "12"))
PACE_MIN = 3.0
PACE = {"cap": PACE_PER_MIN, "sent": [], "until": 0.0, "flood": 0.0, "last": 0.0}


def _pace_trim(now, pace=None):
    pace = pace or PACE
    q = pace["sent"]
    while q and now - q[0] > 60:
        q.pop(0)


async def pace_wait(pace=None):
    """发一帖之前先过闸：一分钟内超了就等，被罚中就睡到期。"""
    pace = pace or PACE
    while True:
        now = time.time()
        if now < pace["until"]:
            await asyncio.sleep(min(pace["until"] - now, 60))
            continue
        _pace_trim(now, pace)
        cap = max(PACE_MIN, pace["cap"])
        gap = 60.0 / cap
        last = pace["last"]
        if last and now - last < gap:
            await asyncio.sleep(gap - (now - last) + random.uniform(0.05, 0.35))
            continue
        if len(pace["sent"]) < cap:
            pace["sent"].append(now)
            pace["last"] = now
            if random.random() < 0.4:      # 抖动，别让节拍太机械
                await asyncio.sleep(random.uniform(0.1, 0.9))
            return
        await asyncio.sleep(max(0.5, 60 - (now - pace["sent"][0])))


def pace_flood(seconds, pace=None):
    """撞 FloodWait：这个号停到解封，并把它的速度打下来（乘性降）。"""
    pace = pace or PACE
    now = time.time()
    pace["until"] = max(pace["until"], now + float(seconds) + random.uniform(3, 12))
    pace["flood"] = now
    old = pace["cap"]
    pace["cap"] = max(PACE_MIN, old * 0.6)
    log("降速：%d → %d 帖/分（FloodWait %ss）" % (old, pace["cap"], seconds))


def pace_recover(pace=None):
    """安分够久就慢慢提速（加性增），最高回到目标值。"""
    pace = pace or PACE
    if time.time() - pace["flood"] > 300:
        pace["cap"] = min(PACE_PER_MIN, pace["cap"] + 0.5)


# ── 多号轮发（早期方案）────────────────────────────────
# 顺序靠「一条发完、确认回来、再发下一条」保证；提速靠「每个号配额分开算」。
# 启用方式：SIMPLE_ALT_SESSION=poster2 → sessions/poster2.session 当第二个发帖号。
POSTERS = []
_POST_POS = {"i": 0}
_LAST_PACE = {"p": PACE}
_SEND_CNT = {}


def _new_pace(cap):
    return {"cap": cap, "sent": [], "until": 0.0, "flood": 0.0, "last": 0.0}


POSTER_FILE = BASE / os.getenv("SIMPLE_POSTERS", "posters.json")


def _poster_names():
    """备号清单：posters.json 的 sessions + 环境变量 SIMPLE_ALT_SESSIONS（逗号分隔，兼容老的单个）。"""
    names = []
    try:
        if POSTER_FILE.exists():
            d = json.loads(POSTER_FILE.read_text(encoding="utf-8-sig"))
            for x in (d.get("sessions") or []):
                x = str(x).strip()
                if x and x not in names:
                    names.append(x)
    except Exception as e:
        log("读 posters.json 失败：%r" % e)
    raw = (os.getenv("SIMPLE_ALT_SESSIONS") or os.getenv("SIMPLE_ALT_SESSION") or "").strip()
    for x in raw.replace(";", ",").split(","):
        x = x.strip()
        if x and x not in names:
            names.append(x)
    return names


async def init_posters():
    """主号 + 若干备号（最多 5 个号）。备号起不来只记日志，不影响主流程。
    同一个账号只收一次（不同 session 文件可能指向同一个号）。"""
    global POSTERS
    POSTERS = [{"name": "主号", "cli": _client, "pace": PACE}]
    seen = {getattr(_client, "_self_id", None)}
    try:
        me0 = await _client.get_me()
        seen.add(me0.id)
    except Exception:
        pass
    names = _poster_names()
    if not names:
        return
    try:
        _cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        _proxy = {"proxy_type": "http", "addr": "127.0.0.1", "port": PROXY_PORT, "rdns": True}
        for alt in names:
            cli = None
            try:
                cli = TelegramClient(str(SESSION.parent / alt), _cfg["api_id"], _cfg["api_hash"],
                                     proxy=_proxy, connection_retries=5, timeout=30)
                await cli.connect()
                if not await cli.is_user_authorized():
                    log("备号 %s 未授权，跳过" % alt)
                    await cli.disconnect()
                    continue
                me2 = await cli.get_me()
                if me2.id in seen:
                    log("备号 %s 和已启用的号重复（id=%s），跳过" % (alt, me2.id))
                    await cli.disconnect()
                    continue
                seen.add(me2.id)
                POSTERS.append({"name": "备%s(%s)" % (len(POSTERS), me2.id),
                                "cli": cli,
                                "pace": _new_pace(float(os.getenv("SIMPLE_ALT_PACE", PACE_PER_MIN)))})
            except Exception as e:
                log("备号 %s 起不来：%r" % (alt, e))
                try:
                    if cli:
                        await cli.disconnect()
                except Exception:
                    pass
        log("多号轮发已启用：%s" % " / ".join(p["name"] for p in POSTERS))
    except Exception as e:
        log("多号轮发启用失败：%r" % e)


def _poster_ready(p, now):
    """这个号现在能不能发：不在罚停期，且这一分钟的配额还没用满。"""
    if now < p["pace"]["until"]:
        return False
    _pace_trim(now, p["pace"])
    return len(p["pace"]["sent"]) < max(PACE_MIN, p["pace"]["cap"])


def _pick_poster():
    """挑一个现在就能发的号（轮转，让每个号的额度都摊开用）。
    全部在冷却 / 配额满 → 返回 None，调用方稍等再试，不干等到某个号解封。"""
    n = len(POSTERS) or 1
    now = time.time()
    for k in range(n):
        i = (_POST_POS["i"] + k) % n
        p = POSTERS[i]
        if _poster_ready(p, now):
            _POST_POS["i"] = (i + 1) % n
            return p
    return None


async def _send_via_pool(fn):
    """轮流换号执行 fn(cli)。严格串行：上一条发完才轮下一条，所以顺序不会乱。
    撞 FloodWait 只罚这个号，立刻换下一个；只有所有号都在冷却时才短暂等待。"""
    last = None
    fired = 0
    budget_end = time.time() + 3600
    while time.time() < budget_end:
        p = _pick_poster()
        if p is None:
            await asyncio.sleep(1.0 + random.uniform(0, 0.5))
            continue
        try:
            await pace_wait(p["pace"])
            out = await fn(p["cli"])
            _LAST_PACE["p"] = p["pace"]
            pace_recover(p["pace"])
            _SEND_CNT[p["name"]] = _SEND_CNT.get(p["name"], 0) + 1
            _tot = sum(_SEND_CNT.values())
            if _tot == 1:
                log("轮发池生效：%d 个号，第一发走 %s" % (len(POSTERS), p["name"]))
            if _tot % 20 == 0:
                log("轮发统计（共 %d 发）：%s" % (
                    _tot, " / ".join("%s %d" % (k, v) for k, v in _SEND_CNT.items())))
            return out
        except FloodWaitError as e:
            last = e
            fired += 1
            pace_flood(e.seconds, p["pace"])
            nxt = _pick_poster()
            log("%s 吃 FloodWait %ss → %s"
                % (p["name"], e.seconds, ("换 %s 接着发" % nxt["name"]) if nxt else "所有号都在冷却，等最早解封"))
    raise last or FloodWaitError(seconds=1)


_ENT_CACHE = {}


async def _ent_for(cli, tid):
    """同一个频道，各账号的 access_hash 不同 → 每个号自己解析一次并缓存。"""
    k = (id(cli), int(tid))
    if k in _ENT_CACHE:
        return _ENT_CACHE[k]
    from telethon.tl.types import PeerChannel
    tid = int(tid)
    ent = None
    # 频道 id 用裸 int 传给 Telethon，它会当 PeerUser 去找，永远报
    # "Could not find the input entity for PeerUser(..."（2026-11-09 23:3x 克隆某频道时踩的）。
    try:
        ent = await cli.get_entity(PeerChannel(tid))
    except Exception:
        ent = None
    if ent is None:
        try:
            await cli.get_dialogs(limit=None)
            ent = await cli.get_entity(PeerChannel(tid))
        except Exception:
            ent = await cli.get_entity(tid)
    _ENT_CACHE[k] = ent
    return ent


def _tid_of(target):
    """target 可能是 Channel / InputChannel / InputPeerChannel，取它的频道 id。"""
    for a in ("id", "channel_id"):
        v = getattr(target, a, None)
        if v:
            return int(v)
    return int(target)


async def post_file(target, files, caption=None, reply_to=None):
    tid = _tid_of(target)

    async def _do(cli):
        ent = await _ent_for(cli, tid)
        return await cli.send_file(ent, files, caption=caption, reply_to=reply_to)

    return await _send_via_pool(_do)


async def post_text(target, text, reply_to=None):
    tid = _tid_of(target)

    async def _do(cli):
        ent = await _ent_for(cli, tid)
        return await cli.send_message(ent, text, link_preview=False, reply_to=reply_to)

    return await _send_via_pool(_do)


_LINK_CACHE = {}


async def _relay_link(media, username, src_ent):
    if username:
        return "https://t.me/%s/%d" % (username, media[0].id)
    if src_ent is None:
        return None
    ck = media[0].id
    if ck in _LINK_CACHE:
        return _LINK_CACHE[ck]
    try:
        r = await _client(ExportMessageLinkRequest(channel=src_ent, id=media[0].id,
                                                   grouped=False, thread=False))
        link = (getattr(r, "link", "") or "").split("?")[0]
    except Exception as e:
        log("取消息链接失败：%r" % e)
        return None
    if link:
        _LINK_CACHE[ck] = link
    return link or None


async def _relay_once(cli, tid, media, caps, link, key, reply_to=None):
    """让这一个号走它自己的中转 bot 对话，取回整组再发进目标。

    caps 是跟 media 一一对应的文案列表：源相册里文案挂在哪一条，副本就挂回哪一条。
    以前整组只传一个字符串，Telegram 会把它落到组里第一条上——相册的顺序看着就乱了。
    """
    k = (key, id(cli))
    if _RELAY_FAIL.get(k, 0) >= 3:
        return None
    # 2026-11-27：中转 bot 也会被 Telegram 限流（msg_fwbot 吃到 38804 秒）。
    # 单条帖依次试所有中转 bot；相册只有 msg_fwbot 能整组发回（另一个只认单条）。
    names = _relay_names(len(media) > 1)
    for _name in names:
        try:
            ent = await _relay_ent(_name, cli)
            await _relay_start(ent, cli)
            matched = await relay_unit(ent, "", media, link=link, cli=cli)
            missing = [m.id for m in media if m.id not in matched]
            if missing:
                log("中转 %s 没成（缺 %s）：%s" % (_name, missing, key))
                continue
            files = [matched[m.id].media for m in media]
            tgt = await _ent_for(cli, tid)
            cap = [c[:1024] for c in caps] if len(files) > 1 else (caps[0][:1024] or None)
            sent = await cli.send_file(tgt, files if len(files) > 1 else files[0],
                                       caption=cap, reply_to=reply_to)
            _RELAY_FAIL[k] = 0
            return sent if isinstance(sent, list) else [sent]
        except FloodWaitError:
            raise
        except Exception as e:
            log("中转 %s 出错：%r" % (_name, e))
    _RELAY_FAIL[k] = _RELAY_FAIL.get(k, 0) + 1
    return None


async def relay_pool_send(tid, media, caps, username, src_ent=None, reply_to=None):
    """多号轮流走中转：每个号有自己的 msg_fwbot 对话，链接共用同一份。"""
    link = await _relay_link(media, username, src_ent)
    if not link:
        return None
    key = username or ("id%s" % getattr(src_ent, "id", "?"))
    return await _send_via_pool(lambda cli: _relay_once(cli, tid, media, caps, link, key,
                                                        reply_to=reply_to))
LOCK_PORT = int(os.getenv("SIMPLE_LOCK_PORT", "47394"))

INTRO = (
    "🐋 Telegram 频道克隆搬运\n\n"
    "发频道链接 → 克隆一份到你的账号\n"
    "发帖子链接 / 转发内容 → 收进「🐋 收藏」\n\n"
    "不用命令。"
)

_state_lock = asyncio.Lock()
_job_q = asyncio.PriorityQueue()   # (优先级, 序号, job)：小的先跑，用户任务插在自动续跑前面
_job_seq = 0
_clone_lock = asyncio.Lock()       # 全局单通道：同一时刻只跑一个克隆，避免并发 FloodWait
_done = asyncio.Event()
_client = None
_loop = None
_ready = False
_started_at = time.time()
_last_poll_ok = 0.0
_last_heartbeat_reconnect = 0.0
API_PORT = int(os.getenv("SIMPLE_PORT", "47395"))
API_SECRET = "whale-local-7f3a9c"


# ------------------------------------------------------------------ 基础
def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        # pythonw / 父进程退掉后 stdout 会失效（OSError 22），日志已经有文件兜底
        pass


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(data):
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_PATH)


def tg_input(rec):
    return InputChannel(int(rec["id"]), int(rec["access_hash"]))


def bot_api(method, http_timeout=60, retries=0, **params):
    data = {}
    for k, v in params.items():
        data[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
    # 2026-12-01：校园网到 api.telegram.org 的 TLS 会偶发 UNEXPECTED_EOF（当天 92 次），
    # 每次失败要退避到 60s，控制端就整段失联。只对幂等读接口重试，发消息类不重试（避免重复发）。
    # Connection: close 让每次都是新连接，绕开被中间设备掐死的 keep-alive 池。
    last_err = None
    for attempt in range(retries + 1):
        try:
            r = requests.post(API + method, data=data, proxies=PROXIES,
                              headers={"Connection": "close"}, timeout=http_timeout)
            return r.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
    log("bot api %s err %r" % (method, last_err))
    return {"ok": False}


def bot_send(chat, text):
    r = bot_api("sendMessage", chat_id=chat, text=text)
    return (r.get("result") or {}).get("message_id")


def bot_edit(chat, mid, text):
    try:
        bot_api("editMessageText", chat_id=chat, message_id=mid, text=text)
    except Exception:
        pass


def skip_backlog():
    r = bot_api("getUpdates", offset=-1, timeout=0,
                allowed_updates=json.dumps(["message"]))
    if r.get("ok") and r.get("result"):
        return r["result"][-1]["update_id"] + 1
    return 0


def get_updates_raw(offset):
    """Return the raw Telegram response so poll_loop can tell failure from empty."""
    return bot_api("getUpdates", http_timeout=70, retries=2, offset=offset, timeout=30,
                   allowed_updates=json.dumps(["message"]))


def get_updates(offset):
    # Kept for the existing debug helper: list result, [] on failure.
    return get_updates_raw(offset).get("result") or []


class Status:
    def __init__(self, chat, mid):
        self.chat = chat
        self.mid = mid
        self.last = 0.0
        self.text = ""

    async def say(self, text, force=False):
        now = time.time()
        if not force and now - self.last < 1.2:
            return
        if text == self.text:
            return
        self.last = now
        self.text = text
        try:
            await asyncio.to_thread(bot_edit, self.chat, self.mid, text)
        except Exception:
            pass


class SilentStatus:
    """给本机 API 用：不往 Telegram 发过程消息，只留最终一句。"""
    def __init__(self):
        self.text = ""

    async def say(self, text, force=False):
        self.text = text


async def _api_clone(link):
    """入队即回，不在 HTTP 里干等（整批克隆要跑很久）。"""
    await put_job(1, ("api_clone", link))
    return "🚀 已开始搬运，进度会发到你的 Telegram 私聊（不用等）"


async def _api_save(link):
    st = SilentStatus()
    await save_post(link, st)
    return st.text or "✅ 完成"


SAMPLES_DIR = Path(r"D:\dsh-runtime\radar_samples")


async def _api_samples(body):
    """只读：列 Saved Messages 里的视频（id/时长/大小），不下载。"""
    n = int(body.get("n") or 40)
    offset = int(body.get("offset") or 0)
    maxdur = int(body.get("maxdur") or 600)
    maxmb = int(body.get("maxmb") or 160)
    out = []
    seen = 0
    async for m in _client.iter_messages("me"):
        is_vid = bool(m.video) or bool(
            m.document and (m.document.mime_type or "").startswith("video"))
        if not is_vid:
            continue
        seen += 1
        if seen <= offset:
            continue
        dur = int(getattr(m.video, "duration", 0) or 0)
        size = int(getattr(m.file, "size", 0) or 0)
        if dur and (dur < 1 or dur > maxdur):
            continue
        if size and size > maxmb * 1024 * 1024:
            continue
        out.append({
            "id": m.id,
            "date": m.date.isoformat() if m.date else None,
            "duration": dur,
            "size": size,
            "caption": (m.message or "")[:120],
        })
        if len(out) >= n:
            break
        if seen > offset + n * 8:
            break
    return json.dumps({"ok": True, "scanned": seen, "items": out},
                      ensure_ascii=False)


async def _api_sample_dl(body):
    """只读：下载一条视频到 SAMPLES_DIR，返回本地路径。"""
    mid = int(body["id"])
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    target = SAMPLES_DIR / ("%s.mp4" % mid)
    if not target.exists():
        got = await _client.get_messages("me", ids=mid)
        m = got[0] if isinstance(got, list) else got
        if not m:
            raise ValueError("消息不存在 %s" % mid)
        await m.download_media(file=str(target))
    return json.dumps({"ok": True, "path": str(target),
                       "size": target.stat().st_size}, ensure_ascii=False)


async def _resolve_peer(peer):
    """按 id / username 解析频道实体（纯 id 需在账号的对话框里）。"""
    s = str(peer or "").strip().lstrip("@")
    if s.lstrip("-").isdigit():
        cid = abs(int(s))
        async for d in _client.iter_dialogs():
            ent = d.entity
            if ent is not None and getattr(ent, "id", None) == cid:
                return ent
        raise ValueError("频道不在对话框里：%s" % peer)
    return await _client.get_entity(s)


async def _api_channel_posts(body):
    """只读：列某频道最新视频（id/时长/大小/文案）。"""
    ent = await _resolve_peer(body.get("peer"))
    n = int(body.get("n") or 30)
    min_id = int(body.get("min_id") or 0)
    maxdur = int(body.get("maxdur") or 600)
    maxmb = int(body.get("maxmb") or 160)
    out = []
    async for m in _client.iter_messages(ent, limit=max(n * 8, 80)):
        if min_id and m.id <= min_id:
            break
        is_vid = bool(m.video) or bool(
            m.document and (m.document.mime_type or "").startswith("video"))
        if not is_vid:
            continue
        dur = int(getattr(m.video, "duration", 0) or 0)
        size = int(getattr(m.file, "size", 0) or 0)
        if dur and (dur < 1 or dur > maxdur):
            continue
        if size and size > maxmb * 1024 * 1024:
            continue
        out.append({
            "id": m.id,
            "date": m.date.isoformat() if m.date else None,
            "duration": dur,
            "size": size,
            "caption": (m.message or "")[:160],
            "grouped_id": m.grouped_id,
        })
        if len(out) >= n:
            break
    return json.dumps({"ok": True, "cid": getattr(ent, "id", None),
                       "title": getattr(ent, "title", ""), "items": out},
                      ensure_ascii=False)


async def _api_channel_dl(body):
    """只读：下载频道里的一条视频到 SAMPLES_DIR。"""
    ent = await _resolve_peer(body.get("peer"))
    mid = int(body["id"])
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    target = SAMPLES_DIR / ("ch%s_%s.mp4" % (getattr(ent, "id", 0), mid))
    if not target.exists():
        got = await _client.get_messages(ent, ids=mid)
        m = got[0] if isinstance(got, list) else got
        if not m:
            raise ValueError("消息不存在 %s" % mid)
        await m.download_media(file=str(target))
    return json.dumps({"ok": True, "path": str(target),
                       "size": target.stat().st_size}, ensure_ascii=False)


async def _api_album_scan(body):
    """只读：全量检查相册完整性（源相册成员在副本里是否都在）。key 为空则扫所有有 maps 的频道。"""
    from telethon.tl.types import InputMediaPhoto, InputPhoto, InputMediaDocument, InputDocument  # noqa
    st = load_state()
    chans = st.get("channels") or {}
    key = str(body.get("key") or "").strip()
    keys = [key] if key else [k for k in chans if (MAP_DIR / (k + ".json")).exists()]
    limit = int(body.get("limit") or 40000)
    results = []
    for k in keys:
        rec = chans.get(k) or {}
        mpfile = MAP_DIR / (k + ".json")
        if not rec.get("src") or not mpfile.exists():
            continue
        try:
            mp = json.loads(mpfile.read_text(encoding="utf-8")).get("posts") or {}
        except Exception as e:
            results.append({"key": k, "error": "maps 读取失败 %r" % (e,)})
            continue
        inv = {}
        for s, t in mp.items():
            try:
                inv[int(s)] = int(t)
            except Exception:
                pass
        try:
            src = await _resolve_peer(rec.get("src"))
            tgt = await _resolve_peer(rec.get("id"))
        except Exception as e:
            results.append({"key": k, "error": "实体解析失败 %r" % (e,)})
            continue
        groups, order = {}, []
        async for m in _client.iter_messages(src, limit=limit):
            g = getattr(m, "grouped_id", None)
            if not g:
                continue
            if g not in groups:
                groups[g] = []
                order.append(g)
            groups[g].append(m)
        # 正确口径：把源相册和副本相册按时间顺序逐个对齐比对大小（不依赖 maps）
        async def _albums_of(ent, lim):
            out = []
            cur_g = None
            cur_first = None
            cur_n = 0
            async for m in _client.iter_messages(ent, limit=lim, reverse=True):
                g = getattr(m, "grouped_id", None)
                if not g:
                    continue
                if g != cur_g:
                    if cur_g is not None:
                        out.append((cur_first, cur_n))
                    cur_g, cur_first, cur_n = g, int(m.id), 1
                else:
                    cur_n += 1
            if cur_g is not None:
                out.append((cur_first, cur_n))
            return out

        src_albs = await _albums_of(src, limit)
        tgt_albs = await _albums_of(tgt, limit)
        incomplete = []
        n = min(len(src_albs), len(tgt_albs))
        for i in range(n):
            sid, ssize = src_albs[i]
            tid, tsize = tgt_albs[i]
            if tsize < ssize:
                incomplete.append({"src": sid, "tgt": tid,
                                   "why": "缺成员 源%d/副本%d" % (ssize, tsize)})
        missing = len(src_albs) - len(tgt_albs)
        results.append({"key": k, "src_albums": len(src_albs),
                        "tgt_albums": len(tgt_albs),
                        "whole_missing": missing if missing > 0 else 0,
                        "incomplete": len(incomplete), "items": incomplete[:80]})
        log("API /album_scan %s：源相册 %d，副本相册 %d，成员不全 %d，整组缺 %d"
            % (k, len(src_albs), len(tgt_albs), len(incomplete),
               missing if missing > 0 else 0))
    return json.dumps({"ok": True, "channels": results}, ensure_ascii=False)


async def _albums_of_ent(ent, lim):
    """按时间顺序列出 (首条id, grouped_id, 成员数)。"""
    out = []
    cur_g = None
    cur_first = None
    cur_n = 0
    async for m in _client.iter_messages(ent, limit=lim, reverse=True):
        g = getattr(m, "grouped_id", None)
        if not g:
            continue
        if g != cur_g:
            if cur_g is not None:
                out.append((cur_first, int(cur_g), cur_n))
            cur_g, cur_first, cur_n = g, int(m.id), 1
        else:
            cur_n += 1
    if cur_g is not None:
        out.append((cur_first, int(cur_g), cur_n))
    return out


def _media_sig(msg):
    """同一组媒体的指纹：用 photo/document 的服务器 id，乱序也一样。"""
    m = getattr(msg, "media", None)
    if m is None:
        return None
    ph = getattr(m, "photo", None)
    doc = getattr(m, "document", None)
    if ph is not None:
        return ("ph", int(getattr(ph, "id", 0)))
    if doc is not None:
        return ("doc", int(getattr(doc, "id", 0)))
    return None


async def _albums_with_sig(ent, lim):
    """和 _albums_of_ent 一样，但多带一个首条媒体指纹（中转直拷会沿用同一份 file id，
    所以源和副本的指纹能对上；本机下载重传过的旧副本对不上，这条就不再瞎猜）。"""
    out = []
    cur_g = None
    cur_first = None
    cur_n = 0
    cur_sig = None
    async for m in _client.iter_messages(ent, limit=lim, reverse=True):
        g = getattr(m, "grouped_id", None)
        if not g:
            continue
        if g != cur_g:
            if cur_g is not None:
                out.append((cur_first, int(cur_g), cur_n, cur_sig))
            cur_g, cur_first, cur_n = g, int(m.id), 1
            cur_sig = _media_sig(m)
        else:
            cur_n += 1
            if cur_sig is None:
                cur_sig = _media_sig(m)
    if cur_g is not None:
        out.append((cur_first, int(cur_g), cur_n, cur_sig))
    return out


async def _album_index(ent, lim):
    """把影册扫成索引：[(首条id, grouped_id, 成员数, 首条指纹, 成员指纹集合)] + {指纹: grouped_id}
    + 单条媒体（不属于任何相册）的内容特征集合。

    相册成员在 Telegram 里是连续 id，一次 iter 就能把成员指纹都收齐。
    单条媒体单独收一份，是因为「只有 1 条的相册」补过来必然是单条消息，
    不进相册索引，不收就会每轮回补一遍（2026-11-27 实测 yakultlab 324 被补了两次）。
    """
    albs = []
    sig2g = {}
    solo = set()
    cur = None
    async for m in _client.iter_messages(ent, limit=lim, reverse=True):
        g = getattr(m, "grouped_id", None)
        if not g:
            if getattr(m, "media", None):
                solo.add(_album_member_sig(m))
            continue
        sig = _media_sig(m)
        if cur is None or int(g) != cur[1]:
            if cur is not None:
                albs.append(cur)
            cur = [int(m.id), int(g), 0, sig, set()]
        cur[2] += 1
        if sig is not None:
            cur[4].add(sig)
            sig2g.setdefault(sig, int(g))
    if cur is not None:
        albs.append(cur)
    return [tuple(a) for a in albs], sig2g, solo


def _album_member_sig(m):
    """成员的内容特征：不看 file id，看「类型+字节数+尺寸/mime」。

    中转直拷会沿用同一份 file id，本机下载重传会换 id 但字节数和尺寸不变——
    消重就是靠这个把「同一组的两份」认出来。
    """
    doc = getattr(m, "document", None)
    if doc is not None:
        return ("doc", int(getattr(doc, "size", 0) or 0),
                str(getattr(doc, "mime_type", "") or "")[:40])
    ph = getattr(m, "photo", None)
    if ph is not None:
        best = None
        for s in (getattr(ph, "sizes", None) or []):
            try:
                sz = int(getattr(s, "size", 0) or 0)
            except Exception:
                sz = 0
            if best is None or sz > best[0]:
                best = (sz, int(getattr(s, "w", 0) or 0), int(getattr(s, "h", 0) or 0))
        return ("ph",) + (best or (0, 0, 0))
    return ("x", 0, "")


async def _album_groups_meta(ent, lim):
    """[(首条id, grouped_id, 成员数, [成员特征], 文案, [成员消息id])]，按时间正序。"""
    out = []
    cur = None
    async for m in _client.iter_messages(ent, limit=lim, reverse=True):
        g = getattr(m, "grouped_id", None)
        if not g:
            continue
        if cur is None or int(g) != cur[1]:
            if cur is not None:
                out.append(cur)
            cur = [int(m.id), int(g), 0, [], "", []]
        cur[2] += 1
        cur[3].append(_album_member_sig(m))
        cur[5].append(int(m.id))
        if not cur[4] and (m.text or "").strip():
            cur[4] = re.sub(r"\s+", " ", m.text.strip())[:160]
    if cur is not None:
        out.append(cur)
    return [tuple(x) for x in out]


async def _api_album_preview(body):
    """只读：对照源/副本相册（首条 id、成员数、指纹），看两边到底能不能对上。"""
    st = load_state()
    rec = (st.get("channels") or {}).get(str(body.get("key") or "")) or {}
    if not rec.get("src") or not rec.get("id"):
        return json.dumps({"ok": False, "error": "没有这个频道"}, ensure_ascii=False)
    n = int(body.get("n") or 6)
    lim = int(body.get("lim") or 40000)
    src = await _resolve_peer(rec.get("src"))
    tgt = await _resolve_peer(rec.get("id"))
    sa, sa_sig, _sa_solo = await _album_index(src, lim)
    ta, ta_sig, _ta_solo = await _album_index(tgt, lim)
    ta_g = {a[1]: a for a in ta}

    def pack(albs):
        out = []
        for f, g, c, s, sigs in albs[:n] + albs[-n:]:
            out.append({"first": f, "g": g, "n": c, "sig": str(s),
                        "in_tgt": str(s) in ta_sig})
        return out

    # 对不上的那几组：有几个成员能在副本里找到（0 = 真没搬，接近全中 = 只是首条不一样）
    miss = []
    for f, g, c, s, sigs in sa:
        if s is not None and s in ta_sig:
            continue
        hits = len([x for x in sigs if x in ta_sig])
        miss.append({"first": f, "n": c, "member_hits": hits})
        if len(miss) >= 12:
            break

    matched_partial = []
    for f, g, c, s, sigs in sa:
        if s is None or s not in ta_sig:
            continue
        hit = ta_g[ta_sig[s]]
        if hit[2] < c:
            matched_partial.append({"first": f, "n": c,
                                    "tgt_first": hit[0], "tgt_n": hit[2]})
        if len(matched_partial) >= 12:
            break

    return json.dumps({"ok": True, "key": body.get("key"),
                       "src_total": len(sa), "tgt_total": len(ta),
                       "unlocated": miss, "partial": matched_partial,
                       "src": pack(sa), "tgt": pack(ta)},
                      ensure_ascii=False)


# 相册台账（2026-11-27 定的准则第一条：一条内容一份账）。
# 只记「没弄好」的组 + 每个频道上次的汇总，别把上万组全写进去。
# 下次补相册先读这张表，照着 open 清单补，不用再从头扫全频道。
LEDGER_PATH = BASE / "album_ledger.json"


def _ledger_load():
    try:
        return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ledger_save(d):
    try:
        tmp = LEDGER_PATH.with_name("album_ledger.json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(str(tmp), str(LEDGER_PATH))
    except Exception as e:
        log("相册台账写入失败：%r" % e)


def _ledger_put(key, rec):
    d = _ledger_load()
    d[key] = rec
    _ledger_save(d)


def _ledger_open(key, limit=500):
    rec = _ledger_load().get(key) or {}
    return (rec.get("open") or [])[:limit]


async def _album_repair_one(key, rec, lim=40000, do_fill=True, do_dedupe=True,
                            max_fill=200, max_del=2000, dry=False):
    """一个频道：先补缺成员的相册（整组重发到末尾，条数对上后删掉旧的残缺那组），
    最后再去重。

    2026-11-27 主人定：「删掉残缺的」——不能又补一份完整的留在频道里，两份并存。
    配对不再按列表下标（副本里的相册数可能比源多，下标会错位、删错组），
    改用「首条媒体指纹」精确配对：中转直拷沿用同一份 file id，指纹能对上；
    本机下载重传过的旧副本对不上，就记进 unlocated、绝不乱动。
    """
    src = await _resolve_peer(rec.get("src"))
    tgt = await _resolve_peer(rec.get("id"))
    stat = {"key": key, "deleted": 0, "filled": 0, "failed": 0,
            "not_found": 0, "dedupe_groups": 0, "replaced": 0, "replaced_msgs": 0,
            "unlocated": 0, "whole_missing": 0}
    open_items = []   # 这次没弄好的组：写进台账，下次照着这条清单补

    def _mark(sid, ssize, state, reason=""):
        open_items.append({"gid": sid, "n": ssize, "state": state,
                           "reason": (reason or "")[:120], "at": int(time.time())})

    if do_fill:
        src_albs, _, _src_solo = await _album_index(src, lim)
        tgt_albs, tgt_sig, tgt_solo = await _album_index(tgt, lim)
        tgt_g = {a[1]: a for a in tgt_albs}
        replace_todo = []   # 副本里那组缺成员：补完整 + 删掉旧的残缺组
        add_todo = []       # 副本里根本找不到这组：直接整组补到末尾
        skip_solo = 0       # 只有 1 条的「相册」：副本里已有同内容单条，不用再补
        for f, g, c, s, sigs in src_albs:
            if c == 1:
                # 1 条的相册补过去必然是单条消息，按内容特征去副本的单条里找
                try:
                    m1 = await _client.get_messages(src, ids=f)
                except Exception:
                    m1 = None
                cs = _album_member_sig(m1) if m1 is not None else None
                if cs is not None and cs in tgt_solo:
                    skip_solo += 1
                    continue
            tg = tgt_sig.get(s) if s is not None else None
            if tg is None:
                hits = len([x for x in sigs if x in tgt_sig])
                add_todo.append((f, c, hits))
                continue
            hit = tgt_g[tg]
            if hit[2] < c:
                replace_todo.append((f, c, hit[0], hit[1], hit[2]))
        stat["partial"] = len(replace_todo)
        stat["missing"] = len(add_todo)
        stat["unlocated"] = len(add_todo)
        stat["whole_missing"] = len(add_todo)
        stat["skip_solo"] = skip_solo
        log("相册对照 %s：源 %d 组 / 副本 %d 组 / 缺成员 %d 组 / 整组缺 %d 组 / 单条已存 %d"
            % (key, len(src_albs), len(tgt_albs), len(replace_todo), len(add_todo), skip_solo))
        if dry:
            stat["dry_replace"] = [
                {"src_first": a, "src_n": b, "tgt_first": c, "tgt_n": e}
                for a, b, c, _g, e in replace_todo[:10]]
            stat["dry_add"] = [
                {"src_first": a, "src_n": b, "member_hits": h}
                for a, b, h in add_todo[:10]]
            log("相册试算 %s（只看不动）：缺成员 %d 组 %s / 整组缺 %d 组 %s"
                % (key, len(replace_todo),
                   json.dumps(stat["dry_replace"], ensure_ascii=False),
                   len(add_todo), json.dumps(stat["dry_add"], ensure_ascii=False)))
            return stat

        async def _fetch(sid, ssize):
            """取源相册的成员。

            2026-11-29 修：成员 id 不一定连续（补进来的组会穿插），原来按
            range(sid, sid+ssize) 硬取 → 取回来的混进别的组、条数不够，
            被判成 source_gone —— 源频道 的 36349/36353 就是这么「消失」的。
            现在先取首条拿 grouped_id，再在窗口里按 grouped_id 过滤。
            """
            first = await _client.get_messages(src, ids=sid)
            if first is None:
                return []
            gid = getattr(first, "grouped_id", None)
            if not gid:
                return [first]
            want = max(ssize + 8, 12)
            got = await _client.get_messages(src, ids=list(range(sid, sid + want)))
            if not isinstance(got, list):
                got = [got]
            same = [m for m in got
                    if m is not None and int(getattr(m, "grouped_id", 0) or 0) == int(gid)]
            return sorted(same, key=lambda x: x.id) if same else [first]

        async def _find_dup(msgs, ssize):
            """补之前先问一句：副本里是不是已经有一模一样的一组？

            2026-11-29 教训：那组 6 视频在副本里重复了 5 批 —— 因为「判缺」的口径
            和「补」的口径对不上，每轮都补一遍。补前按「文案 + 成员总字节」再核一次。
            """
            cap = ""
            for m in msgs:
                t = (m.text or "").strip()
                if t:
                    cap = re.sub(r"\s+", " ", t)[:40]
                    break
            if not cap:
                return None
            try:
                hits = await _client.get_messages(tgt, limit=8, search=cap)
            except Exception:
                return None
            want = int(sum((getattr(getattr(m, "file", None), "size", 0) or 0) for m in msgs))
            for h in (hits or []):
                g = getattr(h, "grouped_id", None)
                if not g:
                    continue
                if int(g) == int(msgs[0].grouped_id or 0):
                    continue                       # 就是源这一组自己
                try:
                    grp = await _client.get_messages(
                        tgt, ids=list(range(int(h.id), int(h.id) + ssize)))
                except Exception:
                    continue
                grp = [x for x in (grp if isinstance(grp, list) else [grp])
                       if x is not None and int(getattr(x, "grouped_id", 0) or 0) == int(g)]
                if len(grp) < ssize:
                    continue
                got = int(sum((getattr(getattr(x, "file", None), "size", 0) or 0) for x in grp))
                # 2026-11-29：副本里「同一组但少了几条」也算找到（返回成员数，让调用方
                # 决定是跳过还是整组替换）。原来只认字节数总量，1% 容差会把
                # 「大视频还在、顺序照片丢了」的残缺组误判成完整副本 → 永远不补。
                if len(grp) < ssize:
                    return (int(h.id), len(grp))
                if want and abs(got - want) <= max(4096, int(want * 0.01)):
                    return (int(h.id), len(grp))
            return None

        budget = max_fill
        ri = 0
        for ri, (sid, ssize, tid, tgroup, tsize) in enumerate(replace_todo):
            if budget <= 0:
                break
            budget -= 1
            try:
                msgs = await _fetch(sid, ssize)
                if len(msgs) < ssize:
                    stat["not_found"] += 1
                    _mark(sid, ssize, "replace", "source_gone:%d/%d" % (len(msgs), ssize))
                    continue
                sent = await copy_unit(tgt, msgs, source_ent=src)
                if not sent or len(sent) < ssize:
                    stat["failed"] += 1
                    _mark(sid, ssize, "replace", "fill_short:%d/%d" % (len(sent or []), ssize))
                    log("相册补搬 %s 源 %d 没补齐（发出去 %d/%d），旧的先留着"
                        % (key, sid, len(sent or []), ssize))
                    continue
                stat["filled"] += 1
                log("相册补搬 %s：源 %d（%d 条）" % (key, sid, len(sent)))
                old = await _client.get_messages(tgt, ids=list(range(tid, tid + tsize)))
                if not isinstance(old, list):
                    old = [old]
                olds = [m for m in old if m is not None
                        and getattr(m, "grouped_id", None) == tgroup]
                if olds:
                    try:
                        await _client.delete_messages(tgt, [m.id for m in olds])
                        stat["replaced"] += 1
                        stat["replaced_msgs"] += len(olds)
                        log("相册替换 %s：删掉旧的残缺组 %d 条（源 %d）"
                            % (key, len(olds), sid))
                    except FloodWaitError:
                        raise
                    except Exception as e:
                        log("相册替换 %s 删旧组失败：%r" % (key, e))
            except FloodWaitError:
                raise
            except Exception as e:
                stat["failed"] += 1
                _mark(sid, ssize, "replace", "error:%r" % e)
                log("相册补搬 %s 源 %d 失败：%r" % (key, sid, e))
            await asyncio.sleep(SLEEP_BETWEEN if "SLEEP_BETWEEN" in globals() else 1.0)
        else:
            ri = len(replace_todo)
        if budget <= 0:
            for sid, ssize, _t, _g, _s in replace_todo[ri:]:
                _mark(sid, ssize, "replace", "budget")

        ai = 0
        blind = 0        # 连续「源有媒体但中转一条都取不回来」的次数
        for ai, (sid, ssize, hits) in enumerate(add_todo):
            if budget <= 0:
                break
            if blind >= 3:
                # 2026-11-27：某个源频道 这种 受限源频道，bot 看不到媒体（回「没有媒体」），
                # 连挂 3 组就整条频道判定为中转盲区，剩下的记档跳过，别一组组白跑。
                for s2, n2, _h2 in add_todo[ai:]:
                    _mark(s2, n2, "add", "relay_blind")
                log("相册整组补 %s：连续 3 组源有媒体、中转取不回 → 判为中转盲区，剩 %d 组记档跳过"
                    % (key, len(add_todo) - ai))
                break
            budget -= 1
            try:
                msgs = await _fetch(sid, ssize)
                if len(msgs) < ssize:
                    stat["not_found"] += 1
                    _mark(sid, ssize, "add", "source_gone:%d/%d" % (len(msgs), ssize))
                    continue
                if not any(getattr(m, "media", None) for m in msgs):
                    stat["not_found"] += 1
                    _mark(sid, ssize, "add", "source_empty")
                    continue
                dup = await _find_dup(msgs, ssize)
                if dup and dup[1] >= ssize:
                    stat["dup_skip"] = stat.get("dup_skip", 0) + 1
                    _mark(sid, ssize, "add", "dup_exists:%d" % dup[0])
                    log("相册整组补 %s：源 %d 副本里已有同内容一组（%d），跳过不重复补"
                        % (key, sid, dup[0]))
                    continue
                if dup:
                    # 副本里有同内容但少了几条（首张顺序照片丢了之类）：
                    # 补一份完整的，核对通过再删旧的残缺组 —— 不留两份。
                    log("相册整组补 %s：源 %d 副本里那组残缺（%d/%d 条，%d），补完整后删旧的"
                        % (key, sid, dup[1], ssize, dup[0]))
                    sent = await copy_unit(tgt, msgs, source_ent=src)
                    if sent and len(sent) >= ssize:
                        try:
                            olds = [int(x.id) for x in await _client.get_messages(
                                tgt, ids=list(range(dup[0], dup[0] + dup[1] + 6)))
                                if x is not None]
                            olds = [i for i in olds if i < min(sent)]
                            if olds:
                                await _client.delete_messages(tgt, olds)
                                stat["replaced"] = stat.get("replaced", 0) + 1
                                stat["replaced_msgs"] = stat.get("replaced_msgs", 0) + len(olds)
                                log("相册整组补 %s：删掉旧的残缺组 %d 条（源 %d）"
                                    % (key, len(olds), sid))
                        except FloodWaitError:
                            raise
                        except Exception as e:
                            log("相册整组补 %s 删旧组失败：%r" % (key, e))
                        _mark(sid, ssize, "add", "replaced_partial")
                    else:
                        stat["failed"] += 1
                        _mark(sid, ssize, "add", "fill_short:%d/%d" % (len(sent or []), ssize))
                        log("相册整组补 %s 源 %d 没补齐（%d/%d）"
                            % (key, sid, len(sent or []), ssize))
                    continue
                sent = await copy_unit(tgt, msgs, source_ent=src)
                if not sent or len(sent) < ssize:
                    stat["failed"] += 1
                    blind = blind + 1 if not sent else 0
                    _mark(sid, ssize, "add", "fill_short:%d/%d" % (len(sent or []), ssize))
                    log("相册整组补 %s 源 %d 没补齐（%d/%d）"
                        % (key, sid, len(sent or []), ssize))
                    continue
                blind = 0
                stat["added"] = stat.get("added", 0) + 1
                try:
                    backfill_note(key, sid, len(sent))   # 记「这组是补进来的旧帖」
                except Exception:
                    pass
                log("相册整组补 %s：源 %d（%d 条，原组里已有 %d 条）"
                    % (key, sid, len(sent), hits))
                # 补进来的组要留底：它落在副本末尾，会把「副本最新」这个假象顶到
                # 补搬那一刻（11-27 补 79 组，把源频道 的真实最新埋掉了）。
                try:
                    backfill_note(key, sid, len(sent or []))
                except Exception:
                    pass
            except FloodWaitError:
                raise
            except Exception as e:
                stat["failed"] += 1
                _mark(sid, ssize, "add", "error:%r" % e)
                log("相册整组补 %s 源 %d 失败：%r" % (key, sid, e))
            await asyncio.sleep(SLEEP_BETWEEN if "SLEEP_BETWEEN" in globals() else 1.0)
        else:
            ai = len(add_todo)
        if budget <= 0:
            for sid, ssize, _h in add_todo[ai:]:
                _mark(sid, ssize, "add", "budget")
        stat["open"] = len(open_items)

    if do_dedupe:
        # 2026-11-29：原来用服务器 file id 认重，重新上传过的同一份内容 id 变了 →
        # 认不出来（pps 那个 6 视频相册在副本里有 9 批，只删掉 9 条）。
        # 现在按「整组成员的内容特征」认：两组的成员集合完全一样才算重复，
        # 认出来留最早那组、后面整组删掉（不拆残），不碰单条帖。
        groups = {}       # (gid) -> {"ids": [], "sigs": [], "first_id": int}
        singles = {}
        dup_ids = []
        async for m in _client.iter_messages(tgt, limit=lim, reverse=True):
            g = int(getattr(m, "grouped_id", 0) or 0)
            sig = _album_member_sig(m)
            if g:
                e = groups.setdefault(g, {"ids": [], "sigs": [], "first_id": int(m.id)})
                e["ids"].append(int(m.id))
                e["sigs"].append(sig)
            elif sig is not None and sig[0] != "x":
                singles.setdefault(sig, int(m.id))
        seen = {}
        for g, e in sorted(groups.items(), key=lambda kv: kv[1]["first_id"]):
            k = (len(e["ids"]), tuple(sorted(str(s) for s in e["sigs"])))
            if k in seen:
                dup_ids.extend(e["ids"])
                if len(dup_ids) >= max_del:
                    dup_ids = dup_ids[:max_del]
                    break
            else:
                seen[k] = e["first_id"]
        if dup_ids:
            stat["dedupe_groups"] = len(dup_ids)
            for i in range(0, len(dup_ids), 100):
                chunk = dup_ids[i:i + 100]
                try:
                    await _client.delete_messages(tgt, chunk)
                    stat["deleted"] += len(chunk)
                    log("相册去重 %s：删掉 %d 条重复" % (key, len(chunk)))
                except FloodWaitError:
                    raise
                except Exception as e:
                    log("相册去重 %s 失败：%r" % (key, e))
                await asyncio.sleep(0.8)
    if do_fill:
        # 台账：只留汇总 + 没弄好的组，下次照着 open 清单补，不用重扫全频道
        try:
            _ledger_put(key, {
                "key": key, "at": int(time.time()),
                "src_groups": len(src_albs), "tgt_groups": len(tgt_albs),
                "partial": stat.get("partial", 0), "missing": stat.get("missing", 0),
                "replaced": stat.get("replaced", 0), "added": stat.get("added", 0),
                "filled": stat.get("filled", 0), "failed": stat.get("failed", 0),
                "not_found": stat.get("not_found", 0),
                "open": open_items[:800],
            })
        except Exception as e:
            log("相册台账记录失败 %s：%r" % (key, e))
    return stat


async def _api_album_repair(body):
    """补缺成员的相册 + 清重复。body: key（空=所有）、fill、dedupe、max_fill、max_del。"""
    st = load_state()
    chans = st.get("channels") or {}
    key = str(body.get("key") or "").strip()
    keys = [key] if key else [k for k in chans if (MAP_DIR / (k + ".json")).exists()]
    do_fill = bool(body.get("fill", True))
    do_dedupe = bool(body.get("dedupe", False))
    max_fill = int(body.get("max_fill") or 200)
    max_del = int(body.get("max_del") or 2000)
    out = []
    for k in keys:
        rec = chans.get(k) or {}
        if not rec.get("src") or not rec.get("id"):
            continue
        if not (MAP_DIR / (k + ".json")).exists():
            continue
        try:
            out.append(await _album_repair_one(
                k, rec, do_fill=do_fill, do_dedupe=do_dedupe,
                max_fill=max_fill, max_del=max_del, dry=bool(body.get("dry"))))
        except FloodWaitError as e:
            out.append({"key": k, "error": "FloodWait %ss" % getattr(e, "seconds", 0)})
        except Exception as e:
            out.append({"key": k, "error": repr(e)})
            log("相册修复 %s 出错：%r" % (k, e))
    return json.dumps({"ok": True, "channels": out}, ensure_ascii=False)


async def _album_content_dedupe(key, rec, lim=40000, apply=False, max_del=2000, min_cap=8):
    """按「内容」消重——不靠 file id。

    本机下载重传过的副本，文件指纹全变了，指纹配对认不出，于是同一组会在频道里
    留两份（旧的残缺 + 新的完整）。这里换一套判据：同一段文案（≥min_cap 字）下，
    比对成员特征（类型/字节数/尺寸）：
      · 两份特征完全相同 → 留最早那组，删后面的
      · 一份是另一份的子集（少几条）→ 删小的，留全的
    文案为空或太短的组一律不碰（没有身份就别动手）。
    """
    tgt = await _resolve_peer(rec.get("id"))
    groups = await _album_groups_meta(tgt, lim)
    buckets = {}
    for first, gid, n, sigs, cap, ids in groups:
        if len(cap) < min_cap:
            continue
        buckets.setdefault(cap, []).append([first, int(gid), int(n), list(sigs), cap, list(ids)])

    plan = []          # [{"first","n","reason","keep"}]
    for cap, arr in buckets.items():
        if len(arr) < 2:
            continue
        arr.sort(key=lambda x: x[0])              # 时间正序，早的留下
        killed = set()
        keep_n = {}
        for a in arr:                              # 第一轮：完全同内容
            sig = (a[2], tuple(sorted(_sig_key(s) for s in a[3])))
            if sig in keep_n:
                killed.add(a[0])
                plan.append({"first": a[0], "n": a[2], "reason": "exact_dup", "keep": keep_n[sig]})
            else:
                keep_n[sig] = a[0]
        for a in arr:                              # 第二轮：小的被大的包含
            if a[0] in killed:
                continue
            ca = Counter(_sig_key(s) for s in a[3])
            for b in arr:
                if b[0] == a[0] or b[0] in killed or b[2] <= a[2]:
                    continue
                cb = Counter(_sig_key(s) for s in b[3])
                if all(ca[k] <= cb[k] for k in ca):
                    killed.add(a[0])
                    plan.append({"first": a[0], "n": a[2], "reason": "partial_subset", "keep": b[0]})
                    break

    stat = {"key": key, "groups": len(groups), "buckets": len(buckets),
            "dup_groups": len(plan), "dup_msgs": sum(p["n"] for p in plan),
            "deleted": 0, "apply": bool(apply)}
    if not apply:
        stat["plan"] = plan[:200]
        log("相册消重(试算) %s：%d 组 / 重复 %d 组 %d 条"
            % (key, stat["groups"], stat["dup_groups"], stat["dup_msgs"]))
        return stat

    byg = {g[0]: g[5] for g in groups}
    victims = []
    for p in plan:
        victims.extend(byg.get(p["first"]) or [])
    victims = sorted(set(int(v) for v in victims))
    stat["dup_groups"] = len(plan)
    if len(victims) > max_del:
        stat["truncated_to"] = max_del
        victims = victims[:max_del]
    for i in range(0, len(victims), 100):
        chunk = victims[i:i + 100]
        try:
            await _client.delete_messages(tgt, chunk)
            stat["deleted"] += len(chunk)
            log("相册消重 %s：删掉 %d 条（重复相册）" % (key, len(chunk)))
        except FloodWaitError:
            raise
        except Exception as e:
            log("相册消重 %s 删失败：%r" % (key, e))
        await asyncio.sleep(0.8)
    stat["plan"] = plan[:200]
    _ledger_put(key + "#dedupe", {"key": key + "#dedupe", "at": int(time.time()),
                                  "groups": len(groups), "dup_groups": len(plan),
                                  "deleted": stat["deleted"], "plan": plan[:800]})
    return stat


def _sig_key(sig):
    """把成员特征做成可哈希、可比对的键。"""
    try:
        return "%s|%s|%s" % (sig[0], sig[1], sig[2])
    except Exception:
        return str(sig)


async def _api_album_dedupe(body):
    """按内容消重。body: key（空=所有）、apply（false=只试算）、max_del、lim。"""
    st = load_state()
    chans = st.get("channels") or {}
    key = str(body.get("key") or "").strip()
    keys = [key] if key else [k for k in chans if (MAP_DIR / (k + ".json")).exists()]
    apply = bool(body.get("apply", False))
    max_del = int(body.get("max_del") or 2000)
    lim = int(body.get("lim") or 40000)
    out = []
    for k in keys:
        rec = chans.get(k) or {}
        if not rec.get("id") or not (MAP_DIR / (k + ".json")).exists():
            continue
        try:
            out.append(await _album_content_dedupe(
                k, rec, lim=lim, apply=apply, max_del=max_del))
        except FloodWaitError as e:
            out.append({"key": k, "error": "FloodWait %ss" % getattr(e, "seconds", 0)})
        except Exception as e:
            out.append({"key": k, "error": repr(e)})
            log("相册消重 %s 出错：%r" % (k, e))
    return json.dumps({"ok": True, "channels": out}, ensure_ascii=False)


async def _api_forward_saved(body):
    """把频道里的若干条消息转发进 Saved Messages（他的真收藏）。"""
    ent = await _resolve_peer(body.get("peer"))
    ids = [int(x) for x in (body.get("ids") or [])]
    if not ids:
        raise ValueError("缺 ids")
    msgs = await _client.get_messages(ent, ids=ids)
    msgs = [m for m in (msgs if isinstance(msgs, list) else [msgs]) if m]
    if not msgs:
        raise ValueError("消息不存在")
    res = await _client.forward_messages("me", msgs)
    return json.dumps({"ok": True, "forwarded": len(msgs),
                       "ids": [getattr(r, "id", None) for r in res]},
                      ensure_ascii=False)


async def _api_selftest():
    """端到端自检：临时频道 + 讨论组 + 带 ?t= 的评论 → 克隆 → 校验 → 删干净。"""
    import base64
    import io

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    out = {"ok": False}
    src = grp = None
    key = None
    try:
        created = await _client(CreateChannelRequest(
            title="鲸鱼自检源", about="临时自检，会自动删除", megagroup=False))
        src = await _client.get_entity(created.chats[0])
        created = await _client(CreateChannelRequest(
            title="鲸鱼自检源 讨论", about="临时自检，会自动删除", megagroup=True))
        grp = await _client.get_entity(created.chats[0])
        await _client(SetDiscussionGroupRequest(
            broadcast=InputChannel(src.id, src.access_hash),
            group=InputChannel(grp.id, grp.access_hash)))
        out["link_group"] = True

        post = await _client.send_message(src, "自检帖")
        await asyncio.sleep(2)
        await _client.edit_message(
            src, post.id, "自检帖 t.me/c/%s/%s?t=30" % (src.id, post.id))
        await _client.send_message(
            src, "评论一：跳到 00:30 → t.me/c/%s/%s?t=30" % (src.id, post.id),
            comment_to=post)
        await _client.send_file(src, io.BytesIO(png), comment_to=post)
        out["src_post"] = post.id

        st = SilentStatus()
        await clone_channel("https://t.me/c/%d" % src.id, st)
        out["clone_text"] = st.text

        key = str(src.id)
        rec = (load_state().get("channels") or {}).get(key) or {}
        target = await _client.get_entity(tg_input(rec))
        full = await _client(GetFullChannelRequest(target))
        out["clone_id"] = target.id
        out["clone_group"] = getattr(full.full_chat, "linked_chat_id", None)

        tgt_id = load_map(key).get(str(post.id))
        out["mapped_post"] = tgt_id
        if tgt_id:
            tgt_msg = await _client.get_messages(target, ids=tgt_id)
            out["post_text"] = (tgt_msg.message or "")[:200] if tgt_msg else None
            comments = [m async for m in _client.iter_messages(target, reply_to=tgt_id)]
            out["comments"] = [(c.id, (c.message or ""), bool(c.media)) for c in comments]
        out["ok"] = bool(tgt_id and out.get("comments"))
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
        log("自检失败 %r\n%s" % (e, traceback.format_exc()))
    finally:
        for ent in (src, grp):
            if ent is not None:
                _defer_delete(ent)
        if key:
            try:
                st = load_state()
                rec = (st.get("channels") or {}).pop(key, None)
                save_state(st)
                if rec:
                    _defer_delete(tg_input(rec))
                map_path(key).unlink()
            except Exception as e:
                log("自检清理副本失败 %r" % e)
    return json.dumps(out, ensure_ascii=False)


_bg_tasks = set()


def _defer_delete(ent, label=""):
    """删频道/群：撞 FloodWait 就在后台等完再删，不挡搬运。"""
    if ent is None:
        return

    async def run():
        for _ in range(8):
            try:
                await _client(DeleteChannelRequest(channel=ent))
                log("已删除「%s」" % (label or getattr(ent, "title", ""),))
                return
            except FloodWaitError as e:
                wait = int(e.seconds) + 5
                log("删除「%s」限流 %ss，等完再删" % (label or getattr(ent, "title", ""), wait))
                await asyncio.sleep(wait)
            except Exception as e:
                log("删除「%s」失败：%r" % (label or getattr(ent, "title", ""), e))
                return

    t = asyncio.create_task(run())
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


async def _api_reset(link):
    """删掉某个频道的副本（连同记录/映射），用于重搬。删不动就后台等限流过去再删。"""
    source, _ = await resolve_link(link)
    key = src_key(source)
    st = load_state()
    rec = (st.get("channels") or {}).get(key)
    if not rec:
        return "ℹ️ 没有这个频道的副本记录"
    title = rec.get("title") or key
    st = load_state()
    (st.get("channels") or {}).pop(key, None)
    save_state(st)
    try:
        map_path(key).unlink()
    except Exception:
        pass
    _defer_delete(tg_input(rec), title)
    log("重置副本 %s（%s）：已从记录里移除，后台删除" % (title, rec.get("id")))
    return "🗑 已重置「%s」" % title


async def _api_cleanup():
    """把自检留下的临时频道/群清掉（撞限流就后台等）。"""
    n = 0
    async for d in _client.iter_dialogs():
        name = getattr(d, "name", "") or ""
        if name.startswith("鲸鱼自检源"):
            _defer_delete(d.entity, name)
            n += 1
    return "🧹 已排队删除 %d 个自检频道/群" % n


def health_payload():
    now = time.time()
    return {
        "ok": True,
        "bot": BOT_USERNAME,
        "ready": bool(_ready),
        "pid": os.getpid(),
        "uptime": round(now - _started_at, 1),
        "last_poll_age": (round(now - _last_poll_ok, 1)
                          if _ready and _last_poll_ok else None),
    }


async def _api_relay_ping(body):
    """探测中转 bot 是否还在限流：发一句话/链接，把最新回复和最近几条历史原样带回来。"""
    out = []
    names = body.get("bots") or RELAY_BOTS
    text = (body.get("text") or "在吗").strip()
    loop = asyncio.get_event_loop()
    for name in names:
        rec = {"bot": name}
        try:
            ent = await _relay_ent(name)
            try:
                last = (await _client.get_messages(ent, limit=1))[0].id
            except Exception:
                last = 0
            await _client.send_message(ent, text, link_preview=False)
            hit = ""
            t0 = loop.time()
            while loop.time() - t0 < 40:
                await asyncio.sleep(2)
                msgs = await _client.get_messages(ent, limit=8)
                for m in msgs:
                    if m.id > last and not m.out:
                        hit = (m.text or ("[media] " + str(getattr(m, "media", ""))))[:400]
                        break
                if hit:
                    break
            rec["reply"] = hit or "(40s 内没有回复)"
            hist = []
            for m in await _client.get_messages(ent, limit=6):
                hist.append({
                    "id": m.id,
                    "out": bool(m.out),
                    "at": m.date.strftime("%m-%d %H:%M:%S") if m.date else "",
                    "text": (m.text or "")[:180],
                    "media": (type(m.media).__name__ if m.media else ""),
                })
            rec["history"] = hist
        except Exception as e:
            rec["error"] = repr(e)[:300]
        out.append(rec)
    log("API /relay_ping %s" % json.dumps(out, ensure_ascii=False)[:800])
    return json.dumps({"ok": True, "results": out}, ensure_ascii=False)


async def _api_mkbot(body):
    """用备号去 @BotFather 建一个专属 bot，返回 token。

    自建中转用：自己的 bot 走 Bot API copy_message（服务端复制、零下载），
    不跟 @msg_fwbot 抢额度。body: poster（>=1）、name、username
    """
    idx = int(body.get("poster") or 1)
    if idx == 0 and not body.get("main"):
        raise ValueError("主号建 bot 要显式 main=true")
    if idx < 0 or idx >= len(POSTERS):
        raise ValueError("poster 超范围（0..%d）" % (len(POSTERS) - 1))
    cli = POSTERS[idx]["cli"]
    who = POSTERS[idx]["name"]
    name = str(body.get("name") or "Whale Relay").strip()
    uname = str(body.get("username") or "").strip().lstrip("@")
    if not uname.lower().endswith("bot"):
        raise ValueError("username 必须以 bot 结尾")
    rec = {"poster": who, "name": name, "username": uname}
    try:
        father = await cli.get_entity("BotFather")
    except Exception as e:
        rec["error"] = "找不到 BotFather：%r" % e
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)

    async def say(txt, wait=1.6, n=2):
        try:
            await cli.send_message(father, txt)
        except FloodWaitError as e:
            raise ValueError("FloodWait %ss" % getattr(e, "seconds", 0))
        await asyncio.sleep(wait)
        try:
            ms = await cli.get_messages(father, limit=n)
        except Exception:
            return []
        return [(m.text or "") for m in ms]

    try:
        await say("/cancel", 1.2)
        await say("/newbot", 1.8, 2)
        await say(name, 1.6, 2)
        msgs = await say(uname, 2.6, 3)
    except Exception as e:
        rec["error"] = repr(e)[:300]
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    txt = "\n".join(msgs)
    rec["reply"] = txt[-900:]
    mm = re.search(r"(\d{6,12}:[A-Za-z0-9_-]{30,})", txt)
    if mm:
        rec["token"] = mm.group(1)
        rec["ok"] = True
    else:
        rec["ok"] = False
    log("API /mkbot %s" % json.dumps({k: v for k, v in rec.items() if k != "token"},
                                     ensure_ascii=False)[:600])
    return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)


async def _api_relay_start(body):
    """让主号去跟我们自己的中转 bot 打个招呼（/start），之后它才能回消息。

    body: bot（用户名）
    """
    bot = str(body.get("bot") or "").strip().lstrip("@")
    if not bot:
        raise ValueError("缺 bot")
    ent = await _client.get_entity(bot)
    unblocked = False
    try:
        await _client(ContactsUnblock(id=ent))
        unblocked = True
    except Exception as e:
        log("解封 %s 失败（可能本来就没封）：%r" % (bot, e))
    last = 0
    try:
        ms = await _client.get_messages(ent, limit=1)
        last = ms[0].id if ms else 0
    except Exception:
        pass
    await _client.send_message(ent, "/start")
    await asyncio.sleep(4)
    replies = []
    try:
        for m in await _client.get_messages(ent, limit=6):
            if m.id > last and not m.out:
                replies.append((m.text or "")[:300])
    except Exception:
        pass
    log("API /relay_start %s → %s" % (bot, replies[:2]))
    return json.dumps({"ok": True, "bot": bot, "unblocked": unblocked,
                       "replies": replies}, ensure_ascii=False)


async def _api_relay_try(body):
    """端到端试一个中转通道：解析源帖 → 发给中转 bot → 等媒体回来（不发进任何频道）。

    body: bot（用户名）、link（t.me/...）
    """
    bot = str(body.get("bot") or "").strip().lstrip("@")
    link = str(body.get("link") or "").strip()
    if not bot or not link:
        raise ValueError("缺 bot / link")
    ent, mid = await _resolve_link(_client, link)
    uname = getattr(ent, "username", "") or ""
    first = await _client.get_messages(ent, ids=mid)
    if first is None:
        raise ValueError("取不到消息 %s" % mid)
    items = [first]
    if getattr(first, "grouped_id", None):
        items = []
        async for m in _client.iter_messages(ent, min_id=mid - 10, max_id=mid + 10):
            if getattr(m, "grouped_id", None) == first.grouped_id:
                items.append(m)
        items.sort(key=lambda m: m.id)
    rec = {"bot": bot, "link": link, "source": getattr(ent, "title", ""),
           "want": [{"id": m.id, "kind": type(m.media).__name__ if m.media else None,
                     "size": getattr(m.file, "size", None)} for m in items]}
    t0 = asyncio.get_event_loop().time()
    try:
        bot_ent = await _relay_ent(bot)
        await _relay_start(bot_ent)
        matched = await relay_unit(bot_ent, uname, items, link=link)
    except Exception as e:
        rec["error"] = repr(e)[:400]
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    rec["secs"] = round(asyncio.get_event_loop().time() - t0, 1)
    rec["got"] = [{"src": k, "kind": type(v.media).__name__ if v.media else None,
                   "size": getattr(v.file, "size", None)} for k, v in matched.items()]
    rec["missing"] = [m.id for m in items if m.id not in matched]
    rec["ok"] = not rec["missing"]
    log("API /relay_try %s：%s" % (bot, json.dumps(rec, ensure_ascii=False)[:600]))
    return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)


async def _api_probe_bot(body):
    """用小号（备号）给候选转发 bot 发一条链接，看它回不回媒体。

    绝不使用主号：主号是克隆线唯一的发帖连接，探测 spam 风险不能落在它头上。
    body: bot（用户名）、text（链接）、poster（1..N，默认 1）、wait（秒，默认 25）
    """
    names = [p["name"] for p in POSTERS]
    idx = int(body.get("poster") or 1)
    if idx <= 0:
        raise ValueError("小号才允许探测（poster>=1），主号不参与")
    if idx >= len(POSTERS):
        raise ValueError("poster 超范围：现有 %s" % names)
    cli = POSTERS[idx]["cli"]
    who = POSTERS[idx]["name"]
    bot = str(body.get("bot") or "").strip().lstrip("@")
    text = str(body.get("text") or "").strip()
    wait = min(int(body.get("wait") or 25), 120)
    if not bot or not text:
        raise ValueError("缺 bot / text")
    rec = {"bot": bot, "poster": who}
    try:
        ent = await cli.get_entity(bot)
    except Exception as e:
        rec["error"] = "找不到这个 bot：%r" % e
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    rec["id"] = int(getattr(ent, "id", 0))
    rec["name"] = getattr(ent, "first_name", "") or getattr(ent, "title", "")
    try:
        last = (await cli.get_messages(ent, limit=1))[0].id
    except Exception:
        last = 0
    try:
        if body.get("start"):
            await cli.send_message(ent, "/start")
            await asyncio.sleep(4)
            try:
                ms = await cli.get_messages(ent, limit=1)
                last = max(last, ms[0].id if ms else 0)
            except Exception:
                pass
        await cli.send_message(ent, text, link_preview=False)
    except FloodWaitError as e:
        rec["error"] = "FloodWait %ss" % getattr(e, "seconds", 0)
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    except Exception as e:
        rec["error"] = "发不出去：%r" % e
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    loop = asyncio.get_event_loop()
    t0 = loop.time()
    replies = []
    files = 0
    big = 0
    try:
        sm_last = (await cli.get_messages("me", limit=1))[0].id
    except Exception:
        sm_last = 0
    while loop.time() - t0 < wait:
        await asyncio.sleep(2)
        try:
            msgs = await cli.get_messages(ent, limit=20)
        except Exception:
            continue
        for m in msgs:
            if m.id <= last or m.out:
                continue
            if any(r["id"] == m.id for r in replies):
                continue
            size = 0
            doc = getattr(m, "document", None)
            if doc is not None:
                size = int(getattr(doc, "size", 0) or 0)
            if m.media:
                files += 1
                if size >= 100 * 1024:
                    big += 1
            replies.append({
                "id": m.id,
                "media": (type(m.media).__name__ if m.media else ""),
                "size": size,
                "text": (m.text or "")[:300],
            })
        replies.sort(key=lambda x: x["id"])
    rec["replies"] = replies[:10]
    rec["files"] = files
    rec["big_files"] = big
    # 有些 bot 不把文件发回对话，而是存进 Saved Messages（「收藏夹」）——这里一起看
    saved = []
    try:
        for m in await cli.get_messages("me", limit=30):
            if m.id <= sm_last or not m.media:
                continue
            size = 0
            doc = getattr(m, "document", None)
            if doc is not None:
                size = int(getattr(doc, "size", 0) or 0)
            saved.append({"id": m.id, "media": type(m.media).__name__,
                          "size": size, "caption": (m.text or "")[:120]})
    except Exception as e:
        rec["saved_error"] = repr(e)[:120]
    rec["saved"] = saved[:10]
    rec["saved_big"] = len([x for x in saved if x["size"] >= 100 * 1024 or
                            (x["media"] == "MessageMediaPhoto")])
    rec["has_media"] = files > 0 or len(saved) > 0
    rec["ok"] = big > 0 or rec["saved_big"] > 0
    log("探测转发 bot %s（%s）：%s 文件 %d 大文件 %d %s" % (
        bot, who, "可用" if rec["ok"] else "不行", files, big,
        ((replies[0]["text"][:100]) if replies else "(无回复)")))
    return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)


async def _api_find_bots(body):
    """用小号在 Telegram 里按关键词搜 bot（contacts.Search），找候选转发 bot。"""
    idx = int(body.get("poster") or 1)
    if idx <= 0 or idx >= len(POSTERS):
        raise ValueError("只能用小号搜（poster 1..%d）" % (len(POSTERS) - 1))
    cli = POSTERS[idx]["cli"]
    kws = body.get("keywords") or ["save restricted", "restricted content",
                                   "保存 受限", "频道 转发 下载", "content saver"]
    lim = int(body.get("limit") or 40)
    found = {}
    for kw in kws:
        try:
            res = await cli(ContactsSearch(q=str(kw), limit=lim))
        except FloodWaitError as e:
            found["__flood__"] = getattr(e, "seconds", 0)
            break
        except Exception as e:
            found.setdefault("__errors__", []).append("%s: %r" % (kw, e))
            continue
        for u in (res.users or []):
            if not getattr(u, "bot", False):
                continue
            un = (getattr(u, "username", "") or "")
            if not un:
                continue
            found.setdefault(un, {"username": un, "name": getattr(u, "first_name", ""),
                                  "id": int(u.id), "via": kw})
    return json.dumps({"ok": True, "poster": POSTERS[idx]["name"], "bots": found},
                      ensure_ascii=False)


async def _api_join_channels(body):
    """小号加入 bot 要求的前置频道（只用于试探免费的转发 bot）。body: poster, channels[]"""
    idx = int(body.get("poster") or 4)
    if idx <= 0 or idx >= len(POSTERS):
        raise ValueError("只能用小号（poster 1..%d）" % (len(POSTERS) - 1))
    cli = POSTERS[idx]["cli"]
    out = []
    for n in (body.get("channels") or []):
        n = str(n).strip().lstrip("@").replace("https://t.me/", "")
        rec = {"channel": n}
        try:
            ent = await cli.get_entity(n)
            try:
                await cli(JoinChannelRequest(ent))
                rec["joined"] = True
            except Exception as e:
                if "already" in repr(e).lower() or "USER_ALREADY_PARTICIPANT" in repr(e):
                    rec["joined"] = True
                    rec["note"] = "早就在里面"
                else:
                    rec["error"] = repr(e)[:200]
        except Exception as e:
            rec["error"] = "找不到频道：%r" % (e,)
        out.append(rec)
        await asyncio.sleep(2)
    log("小号加频道 %s：%s" % (POSTERS[idx]["name"], json.dumps(out, ensure_ascii=False)))
    return json.dumps({"ok": True, "poster": POSTERS[idx]["name"], "results": out},
                      ensure_ascii=False)


async def _api_bot_history(body):
    """看某个 bot 与某个小号的对话记录（只读），用来确认文件到底有没有送到。"""
    idx = int(body.get("poster") or 1)
    if idx <= 0 or idx >= len(POSTERS):
        raise ValueError("只能用小号（poster 1..%d）" % (len(POSTERS) - 1))
    cli = POSTERS[idx]["cli"]
    bot = str(body.get("bot") or "").strip().lstrip("@")
    lim = min(int(body.get("limit") or 20), 100)
    ent = await cli.get_entity(bot)
    msgs = await cli.get_messages(ent, limit=lim)
    out = []
    for m in msgs:
        doc = getattr(m, "document", None)
        out.append({
            "id": m.id,
            "out": bool(m.out),
            "at": m.date.strftime("%Y-%m-%d %H:%M:%S") if m.date else "",
            "media": type(m.media).__name__ if m.media else "",
            "size": int(getattr(doc, "size", 0) or 0) if doc is not None else 0,
            "text": (m.text or "")[:200],
        })
    return json.dumps({"ok": True, "poster": POSTERS[idx]["name"], "bot": bot, "messages": out},
                      ensure_ascii=False)


async def _resolve_link(cli, link):
    """把 t.me 链接解析成 (entity, message_id)。支持 t.me/name/123 与 t.me/c/123/456。"""
    m = re.search(r"t\.me/(?:c/)?([^/\s]+)/(\d+)", link)
    if not m:
        raise ValueError("认不出这个链接：%s" % link)
    who, mid = m.group(1), int(m.group(2))
    if "t.me/c/" in link:
        peer = int("-100" + who)
        ent = await cli.get_entity(peer)
    else:
        ent = await cli.get_entity(who)
    return ent, mid


async def _api_msg_info(body):
    """只读：给链接，回这条帖的媒体清单（相册会把整组成员一起列出来）。

    用来出「还有哪些大文件没搬」的人工清单：id / 大小 / 文件名 / 文案。
    body: link（t.me/xxx/123 或 t.me/c/...）, lim（相册成员向后找多少条，默认 10）
    """
    link = str(body.get("link") or "").strip()
    back = int(body.get("lim") or 10)
    ent, mid = await _resolve_link(_client, link)
    msg = await _client.get_messages(ent, ids=mid)
    if not msg:
        return json.dumps({"ok": False, "error": "这条帖不存在", "link": link}, ensure_ascii=False)
    gid = getattr(msg, "grouped_id", None)
    members = [msg]
    if gid:
        try:
            async for m in _client.iter_messages(ent, min_id=mid - 1, max_id=mid + back + 1):
                if getattr(m, "grouped_id", None) == gid:
                    members.append(m)
        except Exception as exc:  # 群组里翻不到的就算了，主帖信息照样给
            log("msg_info 找同组成员失败：%r" % (exc,))
    uniq = {}
    for m in members:
        uniq[m.id] = m
    members = [uniq[k] for k in sorted(uniq)]
    out = []
    for m in members:
        f = getattr(m, "file", None)
        fw = getattr(m, "fwd_from", None)
        fwi = None
        if fw:
            fwi = {"name": getattr(fw, "from_name", "") or "",
                   "channel_id": getattr(fw, "from_id", None) and getattr(getattr(fw, "from_id", None), "channel_id", None),
                   "post": getattr(fw, "channel_post", None),
                   "date": getattr(fw, "date", None) and fw.date.isoformat()}
        out.append({"id": m.id,
                    "date": m.date.isoformat() if getattr(m, "date", None) else None,
                    "fwd": fwi,
                    "via_bot": getattr(m, "via_bot_id", None),
                    "size": int(getattr(f, "size", 0) or 0),
                    "name": getattr(f, "name", None) or "",
                    "type": (getattr(f, "mime_type", "") or ""),
                    "kind": (getattr(m, "video", None) and "video")
                            or (getattr(m, "photo", None) and "photo")
                            or (getattr(m, "document", None) and "doc") or "text"})
    cap = (getattr(msg, "message", "") or "").strip()
    total = sum(x["size"] for x in out)
    return json.dumps({"ok": True, "link": link, "channel": getattr(ent, "title", ""),
                       "grouped_id": gid, "n": len(out),
                       "total_mb": round(total / 1048576.0, 1),
                       "caption": cap[:400], "members": out}, ensure_ascii=False)


async def _api_copy_test(body):
    """实验：让小号把源帖的媒体直接拷到自己的收藏（服务端复用 file id），验证绕开中转是否可行。

    不下载、不重传：send_file 直接用源消息的 media 对象，相当于「服务端复制」。
    body: poster(1..N), link（t.me/xxx/123 或 t.me/c/...）, join(是否先加入源频道)
    """
    idx = int(body.get("poster") or 1)
    if idx <= 0 or idx >= len(POSTERS):
        raise ValueError("只能用小号（poster 1..%d）" % (len(POSTERS) - 1))
    cli = POSTERS[idx]["cli"]
    who = POSTERS[idx]["name"]
    link = str(body.get("link") or "").strip()
    rec = {"poster": who, "link": link}
    try:
        ent, mid = await _resolve_link(cli, link)
        rec["channel"] = getattr(ent, "title", "") or getattr(ent, "username", "")
        rec["msg_id"] = mid
    except Exception as e:
        rec["error"] = "解析链接失败：%r" % (e,)
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    if body.get("join"):
        try:
            await cli(JoinChannelRequest(ent))
            rec["joined"] = True
        except Exception as e:
            rec["join_error"] = repr(e)[:150]
        await asyncio.sleep(3)
    try:
        msg = await cli.get_messages(ent, ids=mid)
    except Exception as e:
        rec["error"] = "取消息失败：%r" % (e,)
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    if not msg:
        rec["error"] = "消息不存在（或被限制）"
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    rec["media"] = type(msg.media).__name__ if msg.media else ""
    rec["grouped"] = bool(getattr(msg, "grouped_id", None))
    if not msg.media:
        rec["error"] = "这条没有媒体"
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    try:
        sent = await cli.send_file("me", file=msg.media,
                                   caption=(msg.text or "")[:900])
        rec["copied"] = True
        rec["new_id"] = sent.id
        rec["new_media"] = type(sent.media).__name__ if sent.media else ""
        doc = getattr(sent, "document", None)
        rec["new_size"] = int(getattr(doc, "size", 0) or 0) if doc is not None else 0
    except Exception as e:
        rec["copied"] = False
        rec["error"] = "拷贝失败：%r" % (e,)
    log("小号直拷测试 %s %s：%s" % (who, link, json.dumps(rec, ensure_ascii=False)[:300]))
    return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)


async def _api_dl_test(body):
    """实验：小号能不能把受限频道的媒体「下载」下来（getFile），下到临时目录再看大小。

    只下最小的那条，下完就删，不落地到频道。body: poster, link
    """
    idx = int(body.get("poster") or 1)
    if idx <= 0 or idx >= len(POSTERS):
        raise ValueError("只能用小号（poster 1..%d）" % (len(POSTERS) - 1))
    cli = POSTERS[idx]["cli"]
    link = str(body.get("link") or "").strip()
    rec = {"poster": POSTERS[idx]["name"], "link": link}
    try:
        ent, mid = await _resolve_link(cli, link)
    except Exception as e:
        rec["error"] = "解析链接失败：%r" % (e,)
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    rec["channel"] = getattr(ent, "title", "") or ""
    try:
        msg = await cli.get_messages(ent, ids=mid)
    except Exception as e:
        rec["error"] = "取消息失败：%r" % (e,)
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    if not msg or not msg.media:
        rec["error"] = "没有媒体"
        return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)
    rec["media"] = type(msg.media).__name__
    tmpdir = BASE / "_dltest"
    tmpdir.mkdir(exist_ok=True)
    rec["size_want"] = int(getattr(getattr(msg, "file", None), "size", 0) or 0)
    t0 = time.time()
    try:
        if body.get("parallel"):
            path = await asyncio.wait_for(
                dl_parallel(cli, msg, workers=int(body.get("workers") or 0) or None,
                            out_dir=tmpdir), timeout=DL_TIMEOUT_PA)
        else:
            path = await cli.download_media(msg, file=str(tmpdir))
        if path:
            p = Path(path)
            rec["downloaded"] = True
            rec["size"] = p.stat().st_size
            rec["name"] = p.name
            rec["secs"] = round(time.time() - t0, 1)
            rec["mbps"] = round((p.stat().st_size / 1048576.0) / max(0.1, time.time() - t0), 2)
            try:
                p.unlink()
            except Exception:
                pass
        else:
            rec["downloaded"] = False
            rec["error"] = "download_media 返回空"
    except Exception as e:
        rec["downloaded"] = False
        rec["error"] = "下载失败：%r" % (e,)
    log("小号下载测试 %s：%s" % (link, json.dumps(rec, ensure_ascii=False)[:300]))
    return json.dumps({"ok": True, "result": rec}, ensure_ascii=False)


class ApiHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/health":
            self._send(200, health_payload())
        elif self.path == "/album_ledger":
            self._send(200, {"ok": True, "ledger": _ledger_load()})
        elif self.path == "/relay_cooldown":
            d = _cd_load()
            out = {}
            for n, v in d.items():
                left = relay_cooldown_left(n)
                out[n] = {"left_secs": left, "left_min": round(left / 60, 1),
                          "until": (v or {}).get("until"), "reason": (v or {}).get("reason")}
            self._send(200, {"ok": True, "bots": out})
        elif self.path == "/posters":
            self._send(200, {"ok": True, "posters": [p["name"] for p in POSTERS]})
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.headers.get("X-Move-Token") != API_SECRET:
            log("API 拒绝 %s（127.0.0.1:%s）：token 无效" % (self.path, API_PORT))
            self._send(403, {"ok": False, "error": "forbidden"})
            return
        if not _ready:
            log("API 暂不可用 %s（127.0.0.1:%s）：启动中" % (self.path, API_PORT))
            self._send(503, {"ok": False, "error": "启动中，请稍后重试"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if self.path == "/selftest":
                log("API /selftest 开始")
                fut = asyncio.run_coroutine_threadsafe(_api_selftest(), _loop)
                text = fut.result(timeout=300)
                self._send(200, {"ok": True, "text": text})
                log("API /selftest 完成")
                return
            if self.path == "/cleanup":
                log("API /cleanup 开始")
                fut = asyncio.run_coroutine_threadsafe(_api_cleanup(), _loop)
                text = fut.result(timeout=120)
                self._send(200, {"ok": True, "text": text})
                log("API /cleanup 完成")
                return
            if self.path == "/samples":
                fut = asyncio.run_coroutine_threadsafe(_api_samples(body), _loop)
                self._send(200, json.loads(fut.result(timeout=120)))
                return
            if self.path == "/sample_dl":
                fut = asyncio.run_coroutine_threadsafe(_api_sample_dl(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/channel_posts":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_channel_posts(body), _loop)
                self._send(200, json.loads(fut.result(timeout=120)))
                return
            if self.path == "/channel_dl":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_channel_dl(body), _loop)
                self._send(200, json.loads(fut.result(timeout=600)))
                return
            if self.path == "/album_scan":
                fut = asyncio.run_coroutine_threadsafe(_api_album_scan(body), _loop)
                self._send(200, json.loads(fut.result(timeout=1800)))
                return
            if self.path == "/album_repair":
                fut = asyncio.run_coroutine_threadsafe(_api_album_repair(body), _loop)
                self._send(200, json.loads(fut.result(timeout=7200)))
                return
            if self.path == "/album_preview":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_album_preview(body), _loop)
                self._send(200, json.loads(fut.result(timeout=1200)))
                return
            if self.path == "/album_dedupe":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_album_dedupe(body), _loop)
                self._send(200, json.loads(fut.result(timeout=14400)))
                return
            if self.path == "/probe_bot":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_probe_bot(body), _loop)
                self._send(200, json.loads(fut.result(timeout=200)))
                return
            if self.path == "/mkbot":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_mkbot(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/relay_start":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_relay_start(body), _loop)
                self._send(200, json.loads(fut.result(timeout=120)))
                return
            if self.path == "/msg_info":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_msg_info(body), _loop)
                self._send(200, json.loads(fut.result(timeout=120)))
                return
            if self.path == "/find_size":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_find_size(body), _loop)
                self._send(200, json.loads(fut.result(timeout=600)))
                return
            if self.path == "/del_msgs":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_del_msgs(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/diff_report":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_diff_report(body), _loop)
                self._send(200, json.loads(fut.result(timeout=900)))
                return
            if self.path == "/daily_report":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_daily_report(body), _loop)
                self._send(200, json.loads(fut.result(timeout=900)))
                return
            if self.path == "/relay_try":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_relay_try(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/find_bots":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_find_bots(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/join_channels":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_join_channels(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/bot_history":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_bot_history(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/copy_test":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_copy_test(body), _loop)
                self._send(200, json.loads(fut.result(timeout=300)))
                return
            if self.path == "/dl_test":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_dl_test(body), _loop)
                self._send(200, json.loads(fut.result(timeout=600)))
                return
            if self.path == "/relay_ping":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_relay_ping(body), _loop)
                self._send(200, json.loads(fut.result(timeout=200)))
                return
            if self.path == "/forward_saved":
                fut = asyncio.run_coroutine_threadsafe(
                    _api_forward_saved(body), _loop)
                self._send(200, json.loads(fut.result(timeout=120)))
                return
            link = (body.get("link") or "").strip()
            if not link:
                raise ValueError("缺 link")
            if self.path == "/clone":
                coro = _api_clone(link)
            elif self.path == "/save":
                coro = _api_save(link)
            elif self.path == "/reset":
                coro = _api_reset(link)
            else:
                self._send(404, {"ok": False, "error": "not found"})
                return
            log("API %s 开始" % self.path)
            fut = asyncio.run_coroutine_threadsafe(coro, _loop)
            text = fut.result(timeout=120)
            self._send(200, {"ok": True, "text": text})
            log("API %s 完成" % self.path)
        except Exception as e:
            log("API %s 失败（127.0.0.1:%s）：%r" % (self.path, API_PORT, e))
            self._send(500, {"ok": False, "error": str(e)[:800]})


def start_api():
    global _loop
    _loop = asyncio.get_running_loop()
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", API_PORT), ApiHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log("本机 API 127.0.0.1:%s" % API_PORT)
    except OSError as e:
        log("本机 API 127.0.0.1:%s 启动失败：%r" % (API_PORT, e))


# ------------------------------------------------------------------ 链接
LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(\S+)", re.I)


def parse_link(text):
    """返回 (kind, value, mid)。kind=name/private/invite。"""
    t = (text or "").strip()
    m = LINK_RE.search(t)
    if not m:
        if re.fullmatch(r"@[A-Za-z0-9_]{3,}", t):
            return "name", t[1:], None
        return None
    path = m.group(1).split("?")[0].strip("/")
    if path.startswith("+"):
        return "invite", path[1:], None
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == "s":
        parts = parts[1:]
    if not parts:
        return None
    if parts[0] == "c" and len(parts) >= 2:
        mid = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
        return "private", int(parts[1]), mid
    mid = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
    return "name", parts[0], mid


async def resolve_link(text):
    parsed = parse_link(text)
    if not parsed:
        raise ValueError("不是 Telegram 链接")
    kind, value, mid = parsed
    if kind == "invite":
        upd = await _client(ImportChatInviteRequest(value))
        if not getattr(upd, "chats", None):
            raise ValueError("邀请链接解析失败")
        return upd.chats[0], None
    if kind == "private":
        ent = await _client.get_entity(int("-100%d" % value))
    else:
        ent = await _client.get_entity(value)
    return ent, mid


def src_key(ent):
    return str(getattr(ent, "username", None) or getattr(ent, "id", "unknown")).lower()


def entity_title(ent):
    return getattr(ent, "title", None) or getattr(ent, "username", None) or str(getattr(ent, "id", ""))


def record_skip(ent, msg, reason):
    try:
        uname = getattr(ent, "username", None) or str(getattr(ent, "id", ""))
        size = (msg.file.size if getattr(msg, "file", None) else 0) or 0
        cap = ((msg.text or msg.message or "") if msg else "").replace("\n", " ").replace("\t", " ")[:100]
        with open(BASE / "skipped.tsv", "a", encoding="utf-8") as f:
            f.write("%s\t%.2f MB\t%s\t%s\t%s\n" % (
                "https://t.me/%s/%s" % (uname, getattr(msg, "id", "")),
                size / 1048576.0, reason, datetime.now().strftime("%Y-%m-%d %H:%M"), cap))
    except Exception:
        pass


# ------------------------------------------------------------ 自检与补漏（2026-11-29）
# 教训来源：源频道 漏搬 —— 游标停在 36355 却一条没搬，因为「跳过也前移游标」。
# 这里的规矩：跳过 → 记进未补清单；每轮自检用「内容指纹」核源尾部，缺了就补，
# 不再拿游标当「已经搬好」的证据。
PENDING_PATH = BASE / "_pending_skip.json"
BACKFILL_PATH = BASE / "backfilled.json"


def _json_load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _json_save(path, data):
    p = Path(path)
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def pending_add(key, sid, reason, size=0):
    d = _json_load(PENDING_PATH, {})
    items = d.setdefault(key, [])
    for it in items:
        if int(it.get("src_id") or 0) == int(sid):
            it["tries"] = int(it.get("tries") or 0) + 1
            it["reason"] = reason
            it["at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            break
    else:
        items.append({"src_id": int(sid), "reason": reason,
                      "size": int(size or 0), "tries": 1,
                      "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    d[key] = items[-400:]
    _json_save(PENDING_PATH, d)


def pending_clear(key, sid):
    d = _json_load(PENDING_PATH, {})
    items = [it for it in (d.get(key) or []) if int(it.get("src_id") or 0) != int(sid)]
    if items:
        d[key] = items
    else:
        d.pop(key, None)
    _json_save(PENDING_PATH, d)


def pending_count(key=None):
    d = _json_load(PENDING_PATH, {})
    if key is not None:
        return len(d.get(key) or [])
    return sum(len(v or []) for v in d.values())


def backfill_note(key, src_first, n=0):
    d = _json_load(BACKFILL_PATH, {})
    items = d.setdefault(key, [])
    items.append({"src_first": int(src_first), "n": int(n),
                  "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    d[key] = items[-800:]
    _json_save(BACKFILL_PATH, d)


async def verify_tail(key, rec, n=8, tail=250, do_fix=False):
    """核「源最新 n 个单位」在副本里有没有 —— 只认记账本（idmap），不认外形。

    2026-11-29 20:42 教训：照片被「复制」后字节/尺寸会变，拿 size 当身份会误判成缺，
    然后每轮往副本尾部补重复帖。现在改成：源消息 id 在 map（源 id → 副本 id）里 = 已搬；
    不在 = 缺。补进去的组也立刻写回 map，下一轮就不会再补。
    """
    src_ref = rec.get("src")
    tgt_ref = rec.get("id")
    if not src_ref or not tgt_ref:
        return {"key": key, "error": "no src/tgt"}
    try:
        src = await _resolve_peer(src_ref)
        tgt = await _resolve_peer(tgt_ref)
    except Exception as e:
        return {"key": key, "error": "resolve:%r" % (e,)}
    try:
        idmap = load_map(key)
    except Exception:
        idmap = {}
    units = []
    cur_k = None
    async for m in _client.iter_messages(src, limit=max(n * 4, 20)):
        if getattr(m, "action", None) is not None:
            continue
        k = ("g", int(m.grouped_id)) if m.grouped_id else ("s", int(m.id))
        if k != cur_k:
            units.append({"k": k, "msgs": [m]})
            cur_k = k
            if len(units) >= n:
                break
        else:
            units[-1]["msgs"].append(m)
    # 只看「首条」是否记过账：相册组只要第一条在 map 里就算搬过（组是一次发的）
    # 2026-11-30：账本是 11-29 才加的，老帖不在里面 → 先去副本里找一遍补账，别误报成「缺」
    missing = []
    recovered = []
    for u in units:
        sid = str(u["msgs"][0].id)
        if sid in idmap:
            continue
        try:
            found = await _find_same_id(tgt, u["msgs"][0])
        except Exception:
            found = 0
        if found:
            idmap[sid] = int(found)
            recovered.append(int(sid))
            continue
        missing.append(u)
    if recovered:
        try:
            save_map(key, idmap, int(tgt.id))
        except Exception:
            pass
        log("自检补账 %s：%d 条老帖在副本里找到了（不重复补）" % (key, len(recovered)))
    fixed, failed = [], []
    if do_fix:
        for u in missing:
            msgs = u["msgs"]
            try:
                sent = await copy_unit(tgt, msgs, src, rewrite=None)
                if sent:
                    for s_m, t_m in zip(msgs, sent):
                        if t_m is not None:
                            idmap[str(s_m.id)] = int(t_m.id)
                    try:
                        save_map(key, idmap, int(tgt.id))
                    except Exception:
                        pass
                    fixed.append(int(msgs[0].id))
                    log("自检补漏 %s：源 %s（%d 条）" % (key, msgs[0].id, len(msgs)))
                    pending_clear(key, msgs[0].id)
                else:
                    failed.append(int(msgs[0].id))
                    pending_add(key, msgs[0].id, "verify_copy_empty")
            except Exception as e:
                failed.append(int(msgs[0].id))
                pending_add(key, msgs[0].id, "verify_error:%r" % (e,))
                log("自检补漏失败 %s 源 %s：%r" % (key, msgs[0].id, e))
    return {"key": key, "checked": len(units), "mapped": len(idmap),
            "missing": [int(u["msgs"][0].id) for u in missing],
            "fixed": fixed, "failed": failed}

async def _find_same_id(tgt, m):
    """在副本里按「文案 + 字节数」找这条，找到返回副本消息 id，找不到返回 0。

    用途：老帖没进账本（idmap 是 2026-11-29 才加的），自检会把它误报成「缺」。
    先在副本里找一遍，找到了就补记进账本，不重复补。
    照片被复制后会重新编码、字节数会变，所以再加一条兜底：文案够长且只命中一条时就认。
    """
    cap = re.sub(r"\s+", " ", (m.text or "").strip())[:40]
    if not cap:
        return 0
    try:
        hits = await _client.get_messages(tgt, limit=8, search=cap)
    except Exception:
        return 0
    want = int(getattr(getattr(m, "file", None), "size", 0) or 0)
    text_hits = []
    for h in (hits or []):
        got = int(getattr(getattr(h, "file", None), "size", 0) or 0)
        if want and abs(got - want) <= max(2048, int(want * 0.01)):
            return int(h.id)
        if cap and len(cap) >= 12 and cap in (h.text or ""):
            text_hits.append(int(h.id))
    if len(text_hits) == 1:
        return text_hits[0]
    return 0


async def _exists_same(tgt, m):
    """副本里有没有这条（按文案搜 + 字节数核）——防止重试把已有的又补一遍。"""
    return bool(await _find_same_id(tgt, m))


async def retry_pending(key, rec, limit=15, do_fix=False):
    """把「漏搬清单」里的帖再试一遍：按 id 取源消息，不依赖尾部窗口。"""
    src_ref, tgt_ref = rec.get("src"), rec.get("id")
    if not src_ref or not tgt_ref:
        return {"key": key, "todo": 0}
    d = _json_load(PENDING_PATH, {})
    items = list(d.get(key) or [])[:limit]
    if not items:
        return {"key": key, "todo": 0}
    src = await _resolve_peer(src_ref)
    tgt = await _resolve_peer(tgt_ref)
    idmap = load_map(key)
    fixed, failed, waiting = [], [], 0
    for it in items:
        sid = int(it.get("src_id") or 0)
        if not sid:
            continue
        if str(sid) in idmap:
            pending_clear(key, sid)
            continue
        if not do_fix:
            waiting += 1
            continue
        try:
            m = await _client.get_messages(src, ids=sid)
            if m is None:
                pending_clear(key, sid)          # 源帖已经删了，别再挂
                continue
            if await _exists_same(tgt, m):
                pending_clear(key, sid)
                idmap[str(sid)] = 0
                continue
            msgs = [m]
            if getattr(m, "grouped_id", None):
                back = await _client.get_messages(
                    src, ids=list(range(max(1, sid - 9), sid + 1)))
                grp = [x for x in (back if isinstance(back, list) else [back])
                       if x is not None
                       and int(getattr(x, "grouped_id", 0) or 0) == int(m.grouped_id)]
                if grp:
                    msgs = sorted(grp, key=lambda x: x.id)
            sent = await copy_unit(tgt, msgs, src, rewrite=None)
            if sent:
                for s_m, t_m in zip(msgs, sent):
                    if t_m is not None:
                        idmap[str(s_m.id)] = int(t_m.id)
                try:
                    save_map(key, idmap, int(tgt.id))
                except Exception:
                    pass
                pending_clear(key, sid)
                fixed.append(sid)
                log("补漏重试 %s：源 %s（%d 条）" % (key, sid, len(msgs)))
            else:
                pending_add(key, sid, "retry_empty")
                failed.append(sid)
        except FloodWaitError:
            raise
        except Exception as e:
            pending_add(key, sid, "retry_error:%r" % (e,))
            failed.append(sid)
        await asyncio.sleep(1.0)
    return {"key": key, "todo": len(items), "fixed": fixed,
            "failed": failed, "waiting": waiting}


async def selfcheck_loop():
    """每 SELF_CHECK_MIN 分钟把所有没暂停的频道自检一遍。

    2026-11-29 20:42 紧急停用自动补：照片指纹在「复制」后变了（源 size≠副本 size），
    误判成缺 → 每轮往副本尾部补重复帖。现在默认 SELF_FIX=0，只报不补；
    等指纹改成「按 grouped_id 对齐 + 条数」再开。
    """
    fix = os.getenv("SIMPLE_SELF_FIX", "0") == "1"
    # 补漏清单重试用的是 idmap（记账本）判定，不会再往副本里补重复，
    # 所以它默认开；verify_tail 的自动补还留着开关（SELF_FIX）观察。
    retry_fix = os.getenv("SIMPLE_SELF_RETRY", "1") == "1"
    await asyncio.sleep(120)
    while True:
        try:
            st = load_state()
            for key, rec in (st.get("channels") or {}).items():
                if rec.get("paused"):
                    continue
                try:
                    r = await verify_tail(key, rec, n=6, tail=200, do_fix=fix)
                    if r.get("missing"):
                        log("自检 %s：源尾部缺 %s（补 %s，fix=%s）" %
                            (key, r.get("missing"), r.get("fixed"), fix))
                except Exception as e:
                    log("自检 %s 出错：%r" % (key, e))
                try:
                    rp = await retry_pending(key, rec, limit=15, do_fix=retry_fix)
                    if rp.get("todo"):
                        log("补漏清单 %s：待补 %d，补上 %s，仍失败 %s" %
                            (key, rp.get("todo"), rp.get("fixed"), rp.get("failed")))
                except Exception as e:
                    log("补漏重试 %s 出错：%r" % (key, e))
                await asyncio.sleep(3)
        except Exception as e:
            log("自检循环出错：%r" % (e,))
        await asyncio.sleep(max(600, int(os.getenv("SIMPLE_SELFCHECK_MIN", "30")) * 60))


async def _api_find_size(body):
    """只读：在某个频道里按字节数找消息（核对「某组到底在不在副本」用）。

    body: {peer, sizes:[...], limit}  → {ok, scanned, hits:[{id,size,date,gid,caption}]}
    """
    peer = await _resolve_peer(body.get("peer"))
    sizes = set(int(x) for x in (body.get("sizes") or []))
    lim = int(body.get("limit") or 40000)
    hits = []
    scanned = 0
    async for m in _client.iter_messages(peer, limit=lim):
        scanned += 1
        md = getattr(m, "media", None)
        doc = getattr(md, "document", None) if md else None
        sz = getattr(doc, "size", 0) or 0
        if not sz and getattr(md, "photo", None):
            sizes_list = getattr(md.photo, "sizes", []) or []
            sz = max((getattr(s, "size", 0) or 0) for s in sizes_list) if sizes_list else 0
        if sz and sz in sizes:
            hits.append({"id": m.id, "size": sz,
                         "date": m.date.isoformat() if m.date else None,
                         "gid": getattr(m, "grouped_id", None),
                         "caption": (m.message or "")[:60]})
    return json.dumps({"ok": True, "scanned": scanned, "hits": hits}, ensure_ascii=False)


async def _api_del_msgs(body):
    """按 id 删副本消息（补重复了要能撤回）。body: {peer, ids:[...]}"""
    peer = body.get("peer")
    ids = [int(x) for x in (body.get("ids") or [])]
    if not peer or not ids:
        return json.dumps({"ok": False, "error": "need peer + ids"})
    ent = await _resolve_peer(peer)
    await _client.delete_messages(ent, ids)
    log("手动删除副本消息 %s：%s" % (peer, ids))
    return json.dumps({"ok": True, "peer": str(getattr(ent, "id", peer)), "deleted": ids})


async def build_diff_rows(deep=False):
    """把「每个频道 源最新 / 副本 / 待补 / 账本」整理成行，给 /diff_report 和每日报告共用。"""
    st = load_state()
    led = _ledger_load()
    bf = _json_load(BACKFILL_PATH, {})
    out = []
    for key, rec in (st.get("channels") or {}).items():
        row = {"key": key, "title": rec.get("title"),
               "last_id": rec.get("last_id"), "paused": bool(rec.get("paused")),
               "pending_skip": pending_count(key),
               "ledger_open": len((led.get(key) or {}).get("open") or []),
               "backfilled": len(bf.get(key) or [])}
        if deep and not rec.get("paused"):
            try:
                row.update(await verify_tail(key, rec, n=5, tail=150, do_fix=False))
            except Exception as e:
                row["verify_error"] = repr(e)[:140]
            await asyncio.sleep(1)
        out.append(row)
    return out


async def _api_diff_report(body):
    """只读：每个频道「源最新 vs 副本」的差异总览。body: {deep:true} 会连网真对一遍尾部。"""
    out = await build_diff_rows(bool(body.get("deep")))
    return json.dumps({"ok": True, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "channels": out}, ensure_ascii=False)


REPORT_HOUR = int(os.getenv("SIMPLE_REPORT_HOUR", "9"))
LAST_CHAT_PATH = BASE / "_last_chat.txt"


def _remember_chat(cid):
    try:
        LAST_CHAT_PATH.write_text(str(cid), encoding="utf-8")
    except Exception:
        pass


def _last_chat():
    try:
        return int(LAST_CHAT_PATH.read_text(encoding="utf-8").strip())
    except Exception:
        return None


async def daily_report_text(deep=True):
    """每天一份差异报告：只写有问题的频道，全对齐就一句话。

    尾部缺几条多半是「刚发出来还没轮到搬」（自动更新 10 分钟一轮），
    所以只有**昨天也缺同一批**才算真漏——不然每天都报一堆假警报，报告就没人看了。
    """
    rows = await build_diff_rows(deep=deep)
    seen_path = BASE / "_tail_seen.json"
    seen = _json_load(seen_path, {})
    now_seen = {}
    bad = []
    for r in rows:
        mis = [int(x) for x in (r.get("missing") or [])]
        prev = set(int(x) for x in (seen.get(r["key"]) or []))
        now_seen[r["key"]] = mis
        stuck = [x for x in mis if x in prev]     # 两轮都缺 = 卡住了
        bits = []
        if r.get("paused"):
            bits.append("已暂停(%s)" % (r.get("pause_reason") or "手动"))
        if stuck:
            bits.append("尾部卡了 %d 条（%s…）" % (len(stuck), stuck[0]))
        if r.get("pending_skip"):
            bits.append("待补 %d" % r["pending_skip"])
        if r.get("ledger_open"):
            bits.append("账本挂 %d 组" % r["ledger_open"])
        if r.get("verify_error"):
            bits.append("核对失败")
        if bits:
            bad.append((r, bits))
    _json_save(seen_path, now_seen)
    head = "📋 克隆日报 %s" % datetime.now().strftime("%m-%d")
    lines = [head, "共 %d 个频道，%s" % (len(rows), "全部对齐 ✅" if not bad else "%d 个要你看一眼" % len(bad))]
    for r, bits in bad:
        lines.append("· %s：%s" % ((r.get("title") or r.get("key"))[:24], "，".join(bits)))
    if bad:
        lines.append('（详细：`POST /diff_report {"deep":true}`）')
    return "\n".join(lines)


async def daily_report_loop():
    """每天 REPORT_HOUR 点出一份差异报告：写文件 + 发给最近跟我说话的号。"""
    await asyncio.sleep(90)
    while True:
        try:
            now = datetime.now()
            if now.hour == REPORT_HOUR and now.minute < 30:
                stamp = now.strftime("%Y-%m-%d")
                mark = BASE / "_daily_report.date"
                if mark.exists() and mark.read_text(encoding="utf-8").strip() == stamp:
                    pass
                else:
                    text = await daily_report_text(deep=True)
                    try:
                        (BASE / "_daily_report.md").write_text(text, encoding="utf-8")
                    except Exception:
                        pass
                    chat = _last_chat()
                    if chat:
                        await asyncio.to_thread(bot_send, chat, text)
                    log("每日差异报告已生成：%s" % text.replace("\n", " | ")[:300])
                    mark.write_text(stamp, encoding="utf-8")
        except Exception as e:
            log("每日报告出错：%r" % (e,))
        await asyncio.sleep(600)


async def _api_daily_report(body):
    text = await daily_report_text(deep=bool(body.get("deep", True)))
    if body.get("push"):
        chat = _last_chat()
        if chat:
            await asyncio.to_thread(bot_send, chat, text)
    return json.dumps({"ok": True, "text": text}, ensure_ascii=False)


# ------------------------------------------------------------------ 评论
SRC_LINK_RE = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/(?:s/)?(?:c/(?P<cid>\d+)|(?P<name>[A-Za-z0-9_]+))/"
    r"(?P<mid>\d+)(?P<q>\?[^\s<>\"']*)?")


def map_path(key):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)[:80] or "channel"
    return MAP_DIR / (safe + ".json")


def load_map(key):
    """源消息 id -> 副本消息 id，给时间戳链接改写用。"""
    try:
        data = json.loads(map_path(key).read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in (data.get("posts") or {}).items()}
    except Exception:
        return {}


def save_map(key, idmap, clone_id):
    try:
        MAP_DIR.mkdir(exist_ok=True)
        p = map_path(key)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps({"clone_id": clone_id, "posts": idmap},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as e:
        log("保存链接映射失败：%r" % e)


def make_rewriter(src, clone_id, idmap):
    """把评论文本里指向源频道的链接，改到副本对应帖子上（保留 ?t= 时间点）。"""
    src_id = str(getattr(src, "id", ""))
    names = set()
    uname = getattr(src, "username", None)
    if uname:
        names.add(uname.lower())
    names.add(src_id)
    names.add("c/" + src_id)

    def rewrite(text):
        if not text or not src_id:
            return text

        def repl(m):
            peer = (m.group("cid") and ("c/" + m.group("cid"))) or (m.group("name") or "")
            if peer.lower() not in names:
                return m.group(0)
            tgt = idmap.get(m.group("mid"))
            if not tgt:
                return m.group(0)   # 还没搬到的帖子，先保持原样，别造死链
            return "https://t.me/c/%s/%s%s" % (clone_id, tgt, m.group("q") or "")

        return SRC_LINK_RE.sub(repl, text)

    return rewrite


async def linked_group(src):
    """源频道挂的讨论组；没有就 None。"""
    try:
        full = await _client(GetFullChannelRequest(src))
        cid = getattr(full.full_chat, "linked_chat_id", None)
        if not cid:
            return None
        return await _client.get_entity(cid)
    except Exception as e:
        log("取源讨论组失败：%r" % e)
        return None


async def _call_wait(req, label, status=None, tries=3):
    """建频道/挂评论区这类一次性管理请求：撞 FloodWait 就等到期再重试。"""
    for _ in range(tries):
        try:
            return await _client(req)
        except FloodWaitError as e:
            wait = int(e.seconds) + 5
            log("%s 限流 %ss，等完再试" % (label, wait))
            if status is not None:
                try:
                    await status.say("⏳ Telegram 限流，等 %d 分钟后继续（%s）"
                                     % (max(1, wait // 60), label), force=True)
                except Exception:
                    pass
            await asyncio.sleep(wait)
    return None


def _record_resource(key, field, ent, archived=None):
    """把为某个频道临时建的东西记进 state，跑完才能按规则清理。"""
    if not key or ent is None:
        return
    try:
        s = load_state()
        r = s.get("channels", {}).get(key)
        if r is None:
            return
        if field == "group":
            r["group"] = {
                "id": int(getattr(ent, "id", 0) or 0),
                "access_hash": int(getattr(ent, "access_hash", 0) or 0),
                "title": entity_title(ent),
            }
            if archived is not None:
                r["group"]["archived"] = bool(archived)
        save_state(s)
    except Exception as e:
        log("记录资源失败：%r" % e)


async def archive_chat(ent, label=""):
    """规则：评论区建好第一时间归档，不占聊天列表。"""
    name = label or entity_title(ent)
    try:
        peer = await _client.get_input_entity(ent)   # EditPeerFolders 不会自己解析 peer
        await _client(EditPeerFoldersRequest(
            folder_peers=[InputFolderPeer(peer=peer, folder_id=ARCHIVE_FOLDER)]))
        log("已归档：%s" % name)
        return True
    except FloodWaitError as e:
        log("归档限流 %ss：%s" % (e.seconds, name))
        return False
    except Exception as e:
        log("归档失败 %r：%s" % (e, name))
        return False


async def ensure_comment_group(target, title, key, status=None):
    """保证副本有评论区：已挂就复用，没有就建一个超级群挂上去，并立刻归档。"""
    try:
        full = await _client(GetFullChannelRequest(target))
        cid = getattr(full.full_chat, "linked_chat_id", None)
        if cid:
            grp = await _client.get_entity(cid)
            ok = await archive_chat(grp, "评论区")
            _record_resource(key, "group", grp, archived=ok)
            return grp
    except Exception as e:
        log("查副本评论区失败：%r" % e)
    try:
        created = await _call_wait(CreateChannelRequest(
            title=(("%s · %s" % (COMMENT_GROUP_PREFIX, title))[:100]),
            about="频道克隆的评论区（评论住在这里，删组等于删评论）",
            megagroup=True,
        ), "建评论区", status)
        if created is None or not created.chats:
            return None
        grp = await _client.get_entity(created.chats[0])
        # 建完先归档，再挂到频道上：两件事互不影响，先做省得后面撞限流漏掉
        archived = await archive_chat(grp, "评论区")
        ok = await _call_wait(SetDiscussionGroupRequest(
            broadcast=InputChannel(target.id, target.access_hash),
            group=InputChannel(grp.id, grp.access_hash),
        ), "挂评论区", status)
        if ok is None:
            log("评论区挂不上，群「%s」先留着" % grp.title)
            return None
        _record_resource(key, "group", grp, archived=archived)
        log("评论区已挂上：%s id=%s" % (grp.title, grp.id))
        return grp
    except Exception as e:
        log("评论区创建/挂载失败：%r" % e)
        return None


async def send_comment(target, msg, tgt_post, rewrite, source_ent=None):
    """把一条评论发到副本帖子的评论区。返回 1/0。"""
    text = rewrite(msg.message or "") or ""
    is_media = bool(msg.media) and not isinstance(msg.media, MessageMediaWebPage)
    if is_media:
        if msg.file and msg.file.size and msg.file.size > MAX_MB * 1024 * 1024:
            record_skip(source_ent, msg, "comment_too_big")
            return None
        try:
            return await _client.send_file(target, msg.media,
                                           caption=(text[:1024] or None),
                                           comment_to=tgt_post)
        except FloodWaitError:
            raise
        except Exception as e:
            log("评论直拷失败，改下载重传：%r" % e)
        if NO_DOWNLOAD:
            # 2026-11-27 主人定：禁止本机下载重传，评论里的媒体搬不了就跳过记档
            # （文字评论照发，媒体等中转恢复再补）。
            record_skip(source_ent, msg, "comment_no_download")
            if text:
                return await _client.send_message(target, text[:4000], comment_to=tgt_post,
                                                  link_preview=False)
            return None
        path = None
        try:
            path = await dl_guard(msg)
            if not path:
                return None
            return await _client.send_file(target, path,
                                           caption=(text[:1024] or None),
                                           comment_to=tgt_post)
        finally:
            if path:
                try:
                    os.remove(path)
                except Exception:
                    pass
    if text:
        return await _client.send_message(target, text[:4000], comment_to=tgt_post,
                                          link_preview=False)
    return None


async def copy_comments(src, src_group, target, src_post, tgt_post, rewrite, stats,
                        tgt_group=None, pending_fix=None):
    """把一条帖子的评论区整条线程搬到 tgt_post 下。"""
    if src_group is None or tgt_post is None:
        return 0
    try:
        disc = await _client(GetDiscussionMessageRequest(peer=src, msg_id=src_post.id))
    except FloodWaitError:
        raise
    except Exception:
        return 0      # 帖子没挂讨论组 / 已删除：没有评论可搬
    if not disc.messages:
        return 0
    mirror = min(disc.messages, key=lambda m: m.id)
    n = getattr(getattr(mirror, "replies", None), "replies", 0) or 0
    if n <= 0:
        return 0      # 没人评论就不再多花请求

    got = 0
    offset_id = 0
    while True:
        try:
            r = await _client(GetRepliesRequest(
                peer=src_group, msg_id=mirror.id, offset_id=offset_id,
                offset_date=None, add_offset=0, limit=100, max_id=0, min_id=0, hash=0))
        except FloodWaitError:
            raise
        except Exception as e:
            log("取评论失败 post=%s：%r" % (src_post.id, e))
            return got
        msgs = list(getattr(r, "messages", None) or [])
        if not msgs:
            break
        fail_streak = 0
        for cm in reversed(msgs):          # 老 → 新，评论区顺序才对
            ok = False
            for attempt in range(4):
                try:
                    sent = await send_comment(target, cm, tgt_post, rewrite, src)
                    if sent is not None:
                        got += 1
                        _note_fix(pending_fix, tgt_group, sent, cm)
                    ok = True
                    break
                except FloodWaitError:
                    raise
                except Exception as e:
                    if attempt == 3:
                        log("评论复制失败 %s/%s：%r" % (src_post.id, cm.id, e))
                        stats["cskip"] += 1
                    else:
                        # 刚发的帖子，讨论组镜像可能还没建好，等一下再试
                        await asyncio.sleep(2.0 * (attempt + 1))
            if ok:
                fail_streak = 0
            else:
                fail_streak += 1
                if fail_streak >= 5:
                    # 2026-11-16：评论镜像挂不上时，一条条失败会磨几十分钟，整帖跳过
                    log("评论连续失败 %d 条，本帖剩余评论跳过" % fail_streak)
                    return got
        oldest = min(m.id for m in msgs)
        if len(msgs) < 100 or oldest == offset_id:
            break
        offset_id = oldest
    return got


def _note_fix(pending_fix, entity, sent, src_msg):
    """源文本里有指向源频道的链接（自己引用自己、或还没搬到的帖子）→ 留到最后统一改。"""
    if pending_fix is None or entity is None or sent is None:
        return
    text = src_msg.message or ""
    if "t.me/" in text or "telegram.me/" in text:
        pending_fix.append((entity, sent.id))


async def fixup_links(pending_fix, rewrite):
    """克隆末尾统一补链接：这时映射已经全了，自己引用自己也能改对。"""
    fixed = 0
    seen = set()
    for entity, mid in pending_fix:
        k = (getattr(entity, "id", 0), mid)
        if k in seen:
            continue
        seen.add(k)
        try:
            m = await _client.get_messages(entity, ids=mid)
        except FloodWaitError:
            raise
        except Exception:
            continue
        if not m or not m.message:
            continue
        new = rewrite(m.message)
        if not new or new == m.message:
            continue
        try:
            await _client.edit_message(entity, mid, new, link_preview=False,
                                       parse_mode=None)
            fixed += 1
        except FloodWaitError:
            raise
        except Exception as e:
            log("补链接失败 %s/%s：%r" % (getattr(entity, "id", ""), mid, e))
    return fixed


def align_sent(batch, sent):
    """源消息 -> 副本消息。相册按媒体顺序对齐，纯文本对齐第一条。"""
    out = {}
    if not sent:
        return out
    media = [m for m in batch if m.media and not isinstance(m.media, MessageMediaWebPage)]
    if media and len(sent) == len(media):
        for m, s in zip(media, sent):
            out[m.id] = s
        return out
    if len(sent) == len(batch):
        for m, s in zip(batch, sent):
            out[m.id] = s
        return out
    out[batch[0].id] = sent[0]
    return out


# ------------------------------------------------------------------ 中转（@msg_fwbot）
# 受限频道（禁止转发）没法服务器直拷，本机下载再上传又慢又占带宽。
# 做法：把 t.me/源/ID 丢给中转 bot，它在自己机房下载+重发；我们只把它发回来的媒体
# 服务器直拷进副本，本机一个字节都不落地。
RELAY_BOTS = [b.strip().lstrip("@") for b in
              os.getenv("RELAY_BOTS", "msg_fwbot,save_restricted_content004_bot").split(",")
              if b.strip()]

# 自建中转（relay_self.py）发的 bot 用户名：它读不了频道历史，得由我们把成员 id 一并发过去
SELF_RELAYS = set(b.strip().lstrip("@") for b in
                  os.getenv("SELF_RELAYS", "xiaohei_clone2_bot").split(",") if b.strip())

# 中转池（2026-11-27 全网实测后定）：文件 relay_pool.json 可热改，
# {"single": [单条帖能用的], "album": [相册能用的], "note": "..."}。
# 没有文件就退回 RELAY_BOTS / msg_fwbot。
RELAY_POOL_PATH = BASE / "relay_pool.json"
_RELAY_POOL_CACHE = {"mtime": None, "pool": None}


def _relay_pool():
    try:
        mt = RELAY_POOL_PATH.stat().st_mtime
    except Exception:
        return None
    if _RELAY_POOL_CACHE["pool"] is not None and _RELAY_POOL_CACHE["mtime"] == mt:
        return _RELAY_POOL_CACHE["pool"]
    try:
        pool = json.loads(RELAY_POOL_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        log("relay_pool.json 读不了，按默认来：%r" % (e,))
        return None
    _RELAY_POOL_CACHE["mtime"] = mt
    _RELAY_POOL_CACHE["pool"] = pool
    return pool


def _relay_names(multi=False):
    """multi=True 是相册帖（整组多条媒体），只有能回整组的中转才顶得住。"""
    pool = _relay_pool() or {}
    names = pool.get("album" if multi else "single") or []
    names = [str(n).strip().lstrip("@") for n in names if str(n).strip()]
    if not names:
        names = ["msg_fwbot"] if multi else list(RELAY_BOTS)
    return names

_RELAY_ENTS = {}
_RELAY_STARTED = set()
_RELAY_FAIL = {}          # {源 username: 连续失败次数}，连挂 3 次就本轮不再试
_RELAY_FAIL_AT = {}       # {源 username: 最后一次失败时间}，10 分钟后自动解禁

# 中转 bot 的限流冷却表（2026-11-27 教训：@msg_fwbot 被连发几十组相册喂到
# FLOOD_WAIT 10.8 小时，整条克隆线停摆半天。以后谁看到「wait of N seconds」
# 就把 N 写进这张表，所有发起方先读它，没到点一条都不发 —— 冷却全局生效）。
CD_PATH = BASE / "_relay_cooldown.json"


def _cd_load():
    try:
        return json.loads(CD_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _cd_save(d):
    try:
        CD_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def relay_cooldown_left(name):
    """这个中转 bot 还要等多少秒（0=立刻能发）。"""
    d = _cd_load().get(name or "")
    if not isinstance(d, dict):
        return 0
    left = float(d.get("until") or 0) - time.time()
    return int(left) if left > 0 else 0


def relay_cooldown_set(name, secs, reason=""):
    """记一条冷却。取「更晚的那次」，不让后到的短等待盖掉前面的长等待。"""
    name = name or "?"
    try:
        secs = max(30, int(secs))
    except Exception:
        secs = 300
    d = _cd_load()
    cur = d.get(name) if isinstance(d.get(name), dict) else {}
    until = max(float(cur.get("until") or 0), time.time() + secs)
    d[name] = {"until": until, "reason": (reason or "")[:200], "at": time.time(),
               "wait_secs": int(until - time.time())}
    _cd_save(d)
    log("中转冷却 %s：%d 分钟（%s）" % (name, int((until - time.time()) / 60), (reason or "")[:60]))


def relay_cooldown_clear(name):
    d = _cd_load()
    if name in d:
        d.pop(name, None)
        _cd_save(d)


async def _relay_ent(name, cli=None):
    cli = cli or _client
    k = (name, id(cli))
    ent = _RELAY_ENTS.get(k)
    if ent is None:
        ent = await cli.get_entity(name)
        _RELAY_ENTS[k] = ent
    return ent


async def _relay_start(ent, cli=None):
    cli = cli or _client
    uname = (getattr(ent, "username", None) or str(getattr(ent, "id", "")), id(cli))
    if uname in _RELAY_STARTED:
        return
    try:
        await cli.send_message(ent, "/start")
        await asyncio.sleep(0.4)
    except Exception:
        pass
    _RELAY_STARTED.add(uname)


async def relay_unit(bot_ent, username, items, timeout=45, link=None, cli=None):
    """发一个链接，把整帖（相册整组）从中转 bot 取回来。

    只要发相册里任意一条的链接，它会把整组发回来；
    按「类型 + 文件大小」把回来的消息对回源消息，避免拿错/重复。
    """
    cli = cli or _client
    try:
        last = (await cli.get_messages(bot_ent, limit=1))[0].id
    except Exception:
        last = 0
    link = link or ("https://t.me/%s/%d" % (username, items[0].id))
    req = link
    # 自建中转（relay_self.py）拿不到频道历史，只能按我们给的 id 逐个拷 → 相册要带上成员 id
    if getattr(bot_ent, "username", "") in SELF_RELAYS:
        req = link + "|" + ",".join(str(m.id) for m in items)
    sent = await cli.send_message(bot_ent, req, link_preview=False)
    pending = list(items)
    matched = {}
    used = set()
    loop = asyncio.get_event_loop()
    t0 = loop.time()
    last_new = t0
    while pending and loop.time() - t0 < timeout:
        await asyncio.sleep(0.6)
        try:
            msgs = await cli.get_messages(bot_ent, limit=20)
        except FloodWaitError:
            raise
        except Exception:
            continue
        got_new = False
        for x in msgs:
            if x.id <= last or x.out or x.id in used:
                continue
            # 回包是「限流提示」而不是媒体 → 立刻记冷却、退出，别白等 40 秒
            txt = x.text or ""
            if not x.media and ("FLOOD_WAIT" in txt or "wait of" in txt.lower()):
                mm = re.search(r"wait of (\d+)\s*seconds?", txt)
                relay_cooldown_set(getattr(bot_ent, "username", None),
                                   int(mm.group(1)) if mm else 300, "回包限流：" + txt[:80])
                return {}
            if not x.media or isinstance(x.media, MessageMediaWebPage):
                continue
            used.add(x.id)
            got_new = True
            size = getattr(x.file, "size", None)
            # 2026-11-27：单条帖只回来一条媒体 → 直接认，别因为大小对不上（中转 bot
            # 可能重新编码/改尺寸）把本来能搬的帖子判成「缺」、整帖跳过。
            if len(items) == 1:
                matched[items[0].id] = x
                pending.remove(items[0])
                break
            for it in list(pending):
                same_kind = ((bool(it.photo) and bool(x.photo))
                             or (bool(it.document) and bool(x.document)))
                if same_kind and size and it.file and it.file.size == size:
                    matched[it.id] = x
                    pending.remove(it)
                    break
        if got_new:
            last_new = loop.time()
        if not pending:
            break
        # 它已经不回了：别干等
        if loop.time() - last_new > 20 and loop.time() - t0 > 8:
            break
    if pending:
        # 2026-11-27：中转没成时把「要什么 / 收到什么」记下来，别再瞎猜
        log("中转回包对不上：缺 %s" % ([m.id for m in pending],))
    return matched


async def relay_send(target, media, text, username, src_ent=None):
    """走中转 bot 把整组媒体服务器直拷进目标。成返回发出的消息列表，不成返回 None。

    私密/受限频道没有 username，就用 ExportMessageLinkRequest 取消息链接，
    中转 bot 照样能凭链接取到（实测 某个公开频道 的链接是公开形态）。
    """
    if not RELAY_BOTS or not media:
        return None
    key = username or ("id%s" % getattr(src_ent, "id", "?"))
    link = None
    if not username:
        if src_ent is None:
            return None
        try:
            r = await _client(ExportMessageLinkRequest(channel=src_ent, id=media[0].id,
                                                      grouped=False, thread=False))
            link = (getattr(r, "link", "") or "").split("?")[0]
        except Exception as e:
            log("取消息链接失败：%r" % e)
            return None
        if not link:
            return None
    # 有些频道虽然公开，但中转 bot 不是成员/内容受限 → 它永远取不到，干等只会拖慢
    # （实测 源频道 每个帖子白等 40s）。同一个源连挂 3 次就这一轮不再试；
    # 2026-11-09 20:2x：以前这个黑名单是终身的，源被误杀一次就几小时不再走中转、
    # 全落回本机慢下载 —— 改成 10 分钟自动解禁，别再「一次挂全屋停」。
    _fail_at = _RELAY_FAIL_AT.get(key, 0)
    if _RELAY_FAIL.get(key, 0) >= 3 and time.time() - _fail_at < 600:
        return None
    # 实测：save_restricted_content004 只认单条，整组相册它给不齐 → 相册只走主 bot
    names = _relay_names(len(media) > 1)
    # 限流冷却：先剔掉还在等的，一个都不剩就别白试（也别记成源的失败）
    usable = []
    for _n in names:
        _left = relay_cooldown_left(_n)
        if _left > 0:
            log("中转 %s 冷却中（还剩 %.0f 分钟），跳过" % (_n, _left / 60))
            continue
        usable.append(_n)
    if not usable:
        log("中转全在冷却，本条先跳过：%s" % (username or key))
        return None
    for name in usable:
        stage = "relay"
        try:
            ent = await _relay_ent(name)
            await _relay_start(ent)
            matched = await relay_unit(ent, username or "", media, link=link)
            missing = [m.id for m in media if m.id not in matched]
            if missing:
                log("中转 %s 没成（缺 %s）→ 换下一个" % (name, missing))
                continue
            files = [matched[m.id].media for m in media]
            caps = text if isinstance(text, list) else [text] + [""] * (len(media) - 1)
            stage = "post"
            sent = await post_file(target, files if len(files) > 1 else files[0],
                                   caption=([c[:1024] for c in caps] if len(files) > 1
                                            else (caps[0][:1024] or None)))
            log("中转 %s 成：%d 条" % (name, len(files)))
            _RELAY_FAIL[key] = 0
            return sent if isinstance(sent, list) else [sent]
        except FloodWaitError as e:
            if stage == "relay":
                # 是中转 bot 被限流：记进冷却表、换下一个通道，别把整帖判死
                relay_cooldown_set(name, int(getattr(e, "seconds", 0) or 300),
                                   "FloodWaitError(取源)")
                continue
            raise
        except Exception as e:
            log("中转 %s 没成：%r" % (name, e))
    _RELAY_FAIL[key] = _RELAY_FAIL.get(key, 0) + 1
    _RELAY_FAIL_AT[key] = time.time()
    if _RELAY_FAIL[key] == 3:
        log("中转对 %s 连挂 3 次 → 10 分钟内改走下载重传" % (username or key))
    return None


# ------------------------------------------------------------------ 复制
async def dl_reupload(target, media, caps, text, source_ent=None, reply_to=None):
    """群组专用：本机下载再上传（中转进不去群、直拷又被禁止转发拦）。

    只发给群组用（见 dl_allowed / _grp_dl），频道仍走中转。
    一条下不下来就整组不发（主人 2026-11-21 定的：宁缺不残），记 skipped 回头补。
    """
    paths = []
    lost = []
    try:
        for m in media:
            try:
                p = await dl_guard(m)
            except Exception as e:
                log("群组下载失败 %s：%r" % (getattr(m, "id", "?"), e))
                p = None
            if p:
                paths.append(p)
            else:
                lost.append(m)
        if lost:
            log("群组整组跳过（有媒体下载失败）：%s" % ([getattr(m, "id", "?") for m in lost],))
            for m in lost:
                record_skip(source_ent, m, "group_dl_failed")
            return []
        cap = None
        if len(paths) > 1:
            cap = ([c[:1024] for c in caps] if len(paths) == len(caps)
                   else (text[:1024] or None))
        elif paths:
            cap = (text[:1024] or None)
        log("群组下载重传：%d 条（%s）" % (len(paths), [getattr(m, "id", "?") for m in media]))
        sent = await post_file(target, paths if len(paths) > 1 else paths[0],
                               caption=cap, reply_to=reply_to)
    finally:
        for p in paths:
            try:
                os.remove(p)
            except Exception:
                pass
    out = sent if isinstance(sent, list) else [sent]
    out = [s for s in out if s is not None]
    return out


async def copy_unit(target, msgs, source_ent=None, rewrite=None, reply_to=None, _refetched=False):
    """把一个帖子（单条或整组相册）复制到 target。返回发出去的 Message 列表。"""
    msgs = [m for m in msgs if m and getattr(m, "action", None) is None]
    if not msgs:
        return []

    media = [m for m in msgs if m.media and not isinstance(m.media, MessageMediaWebPage)]
    # 2026-11-11：评论区里的视频也并进这条相册（主人要求「以后的帖子视频都放正文里」）。
    # 只有频道+单帖才有评论区；相册本来就满 10 条就不加了。
    if source_ent is not None and len(media) < 10 and not getattr(source_ent, "megagroup", False):
        try:
            _extra = []
            async for _c in _client.iter_messages(source_ent, reply_to=msgs[0].id, limit=12):
                _d = getattr(_c, "document", None)
                if getattr(_c, "video", None) or (_d and (_d.mime_type or "").startswith("video")):
                    _extra.append(_c)
            _room = 10 - len(media)
            _add = _extra[:_room]
            media.extend(_add)
            if _add:
                log("评论区视频并入相册：%d 条" % len(_add))
        except Exception as _e:
            pass
    # 文案按「原样挂在哪一条」跟着走：相册里文案常常不在第一条上，
    # 整组只传一个字符串的话它会落到第一条，看着就像顺序错乱（2026-11-09 20:2x 他报的）。
    caps = []
    for m in media:
        t = m.text or ""
        if rewrite and t:
            t = rewrite(t) or ""
        caps.append(t)
    text = next((c for c in caps if c), "") or ""

    # 超过本机上传上限的大文件：先让中转 bot 试（服务器对服务器搬，不受本机限制），
    # 中转也拿不到才记跳过。以前先判死，白丢了一批 1.9GB 的帖子。
    big = [m for m in media if m.file and m.file.size and m.file.size > MAX_MB * 1024 * 1024]

    if not media:
        out = []
        if text:
            for chunk in [text[i:i + 4000] for i in range(0, len(text), 4000)]:
                sent = await post_text(target, chunk, reply_to=reply_to)
                if sent is not None:
                    out.append(sent)
        return out

    if len(media) > 10:
        # Telegram 一个相册最多 10 条；超出的按单条继续，宁可分开也不丢。
        out = []
        for m in media:
            out.extend(await copy_unit(target, [m], source_ent, rewrite, reply_to=reply_to))
        return out

    files = [m.media for m in media]
    sent = None
    # ① 先走中转 bot：服务器→服务器直拷，本机不下载。受限频道（禁转）只有这条路。
    # 中转偶尔会因为 MediaEmpty / 频道解析慢掉一次，重试两次比直接下载 1.5G 划算得多。
    # 群组（bot 进不去）中转必然白等 3 个 bot × 20 秒，直接跳过、走下载重传。
    _grp_dl = bool(GROUP_DL and getattr(source_ent, "megagroup", False)
                   and not getattr(source_ent, "broadcast", False))
    if _grp_dl:
        # 群组：中转和直拷都必死（bot 进不去、转发受限），直接走「下载 → 上传」，
        # 不浪费时间试通道。
        return await dl_reupload(target, media, caps, text, source_ent, reply_to)
    for _try in range(2):
        sent = await relay_pool_send(_tid_of(target), media, caps, getattr(source_ent, "username", None), src_ent=source_ent, reply_to=reply_to)
        if sent is not None:
            break
        await asyncio.sleep(2.0)
    # ② 中转没成 → 原来的直拷；③ 再不行才本机下载重传。
    if sent is None and big:
        for m in big:
            record_skip(source_ent, m, "too_big")
        return []
    if sent is None:
        try:
            sent = await post_file(target, files if len(files) > 1 else files[0],
                                   caption=([c[:1024] for c in caps] if len(files) > 1
                                            else (caps[0][:1024] or None)), reply_to=reply_to)
        except FloodWaitError:
            raise
        except Exception as e:
            if "MediaEmpty" in repr(e) or "media object is invalid" in repr(e):
                # 批量读出来的消息偶尔会带着空媒体（Telegram 抽风），单条重取一次往往就好了。
                # 以前直接记跳过 → 整套相册永久缺失，这就是「核对不上」的根子。
                if not _refetched and source_ent is not None:
                    try:
                        fresh = await _client.get_messages(source_ent, ids=[m.id for m in media])
                        if not isinstance(fresh, list):
                            fresh = [fresh]
                        fresh = [f for f in fresh if f is not None and f.media
                                 and not isinstance(f.media, MessageMediaWebPage)]
                        if len(fresh) == len(media):
                            log("MediaEmpty 重取成功：%s" % ([f.id for f in fresh],))
                            return await copy_unit(target, fresh, source_ent, rewrite,
                                                   reply_to=reply_to, _refetched=True)
                        log("MediaEmpty 重取仍不全：%s" % ([f.id for f in fresh],))
                    except Exception as e2:
                        log("MediaEmpty 重取失败：%r" % e2)
                # 2026-11-11：MediaEmpty 不一定真取不到 —— 先用「下载再上传」兜一次，
                # 还不行才算跳过（源频道的 11458 就是这么被白丢的）。
                # 2026-11-27 主人定：频道禁止本机下载，只对群组放开。
                if not dl_allowed(source_ent):
                    log("禁止下载重传，MediaEmpty 跳过：%s" % ([m.id for m in media],))
                    for m in media:
                        record_skip(source_ent, m, "media_empty")
                    return []
                try:
                    _paths = []
                    for _m in media:
                        try:
                            _p = await dl_guard(_m)
                        except Exception:
                            _p = None
                        if _p:
                            _paths.append(_p)
                    if _paths:
                        log("MediaEmpty 改下载重传：%d 条" % len(_paths))
                        _sent = await post_file(target, _paths, caption=(text[:1024] or None),
                                                reply_to=reply_to)
                        for _p in _paths:
                            try:
                                os.remove(_p)
                            except Exception:
                                pass
                        if _sent is not None:
                            return _sent if isinstance(_sent, list) else [_sent]
                except Exception as e3:
                    log("MediaEmpty 下载重传失败：%r" % e3)
                # 这种媒体连下载也拿不到（会卡 0 字节），别浪费时间，记跳过往后走。
                log("媒体搬不了（MediaEmpty），跳过：%s" % ([m.id for m in media],))
                for m in media:
                    record_skip(source_ent, m, "media_empty")
                return []
            if not dl_allowed(source_ent):
                # 2026-11-27 主人定：频道不许本机下载重传。中转没成 + 直拷受限 = 这帖先跳过，
                # 记进 skipped.tsv，等中转恢复再补（宁可慢，也不把整条线堵在下载上）。
                log("禁止下载重传（频道），整帖跳过（中转没成 + 直拷受限）：%s" % (
                    [getattr(m, "id", "?") for m in media],))
                for m in media:
                    record_skip(source_ent, m, "relay_fail_no_download")
                return []
            log("直拷失败，改下载重传：%r" % e)
            paths = []
            lost = []
            try:
                for m in media:
                    # 中转没成、只能本机下载时，超大文件直接跳档（下载/上传都太慢，
                    # 一条就能把整条线卡几十分钟）；记进 skipped.tsv，回头单独补。
                    if m.file and m.file.size and m.file.size > BIG_SKIP_MB * 1024 * 1024:
                        log("太大且中转没成，先跳过：%s (%dMB)" % (
                            getattr(m, "id", "?"), int(m.file.size / 1048576)))
                        lost.append(m)
                        continue
                    # 单条下载失败只丢这一条，不能把整组（最多 10 条）一起扔掉
                    try:
                        p = await dl_guard(m)
                    except Exception as de:
                        log("下载失败 %s：%r" % (getattr(m, "id", "?"), de))
                        p = None
                    if p:
                        paths.append(p)
                    else:
                        lost.append(m)
                if lost:
                    # 2026-11-21 主人定的：有超时/取不到的就整帖跳过并标记，
                    # 不许只发文字、也不许留残相册。
                    log("整帖跳过（有媒体下载失败）：%s" % ([getattr(m, "id", "?") for m in media],))
                    for m in lost:
                        too_big = (m.file and m.file.size and m.file.size > BIG_SKIP_MB * 1024 * 1024)
                        record_skip(source_ent, m, "too_big_after_relay" if too_big else "unit_skipped_timeout")
                    return []
                cap = None
                if len(paths) > 1:
                    # 丢了某几条时下标就对不上了，退回「整组一个文案」，别把文案按到错的媒体上
                    cap = ([c[:1024] for c in caps] if len(paths) == len(caps)
                           else (text[:1024] or None))
                elif paths:
                    cap = (text[:1024] or None)
                sent = await post_file(target, paths if len(paths) > 1 else paths[0],
                                       caption=cap, reply_to=reply_to)
            finally:
                for p in paths:
                    try:
                        os.remove(p)
                    except Exception:
                        pass

    sent_list = sent if isinstance(sent, list) else [sent]
    sent_list = [s for s in sent_list if s is not None]
    if len(sent_list) != len(media):
        for s in sent_list:
            try:
                await _client.delete_messages(target, [s.id])
            except Exception:
                pass
        raise RuntimeError("条数不对：源 %d，目标 %d" % (len(media), len(sent_list)))

    for s, m in zip(sent_list, media):
        # 图片会被 Telegram 重新压缩，大小不可比；文档/视频比大小。
        if m.document and s.document and m.file and s.file and m.file.size and s.file.size:
            if m.file.size != s.file.size:
                for x in sent_list:
                    try:
                        await _client.delete_messages(target, [x.id])
                    except Exception:
                        pass
                raise RuntimeError("文件大小不对 id=%s" % m.id)
    return sent_list


def group_around(msgs, anchor):
    if not anchor or not anchor.grouped_id:
        return [anchor] if anchor else []
    gid = anchor.grouped_id
    return sorted([m for m in msgs if m is not None and m.grouped_id == gid], key=lambda m: m.id)


# ------------------------------------------------------------------ 收藏
def load_save_map():
    try:
        with open(SAVE_MAP, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_save_map(d):
    tmp = SAVE_MAP.with_name(SAVE_MAP.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SAVE_MAP)


async def save_sync_loop():
    """收藏夹里删掉的消息，如果当初是从频道收藏的，频道里也同步删掉。"""
    await asyncio.sleep(45)
    while True:
        try:
            m = load_save_map()
            if m:
                coll = await ensure_collection(None)
                tids = [int(k) for k in m.keys()]
                alive = set()
                for i in range(0, len(tids), 100):
                    chunk = tids[i:i + 100]
                    try:
                        got = await _client.get_messages(coll, ids=chunk)
                    except FloodWaitError as e:
                        await asyncio.sleep(int(e.seconds) + 5)
                        continue
                    if not isinstance(got, list):
                        got = [got]
                    for x in got:
                        if x is not None:
                            alive.add(int(x.id))
                changed = False
                for tid in tids:
                    if tid in alive:
                        continue
                    rec = m.get(str(tid)) or {}
                    chat, src = rec.get("chat"), rec.get("src")
                    if chat and src:
                        try:
                            ent = await _client.get_entity(int(chat))
                            await _client.delete_messages(ent, [int(src)])
                            log("收藏同步删除：频道 %s 的 %s" % (chat, src))
                        except Exception as e:
                            log("收藏同步删除失败 %s/%s：%r" % (chat, src, e))
                    del m[str(tid)]
                    changed = True
                if changed:
                    save_save_map(m)
        except Exception as e:
            log("收藏同步循环出错：%r" % e)
        await asyncio.sleep(60)


async def ensure_collection(status=None):
    st = load_state()
    rec = st.get("collection")
    if rec:
        try:
            ent = await _client.get_entity(tg_input(rec))
            return ent
        except Exception:
            pass
    if status:
        await status.say("📦 第一次用，先建「🐋 收藏」…", force=True)
    created = await _client(CreateChannelRequest(
        title=COLLECTION_TITLE,
        about="Telegram 频道克隆搬运自动收进来的帖子",
        megagroup=False,
    ))
    full = created.chats[0]
    full = await _client.get_entity(full)
    st = load_state()
    st["collection"] = {"id": full.id, "access_hash": full.access_hash, "title": full.title}
    save_state(st)
    log("收藏频道建好 id=%s" % full.id)
    return full


async def save_msgs_to_collection(msgs, status, source_ent=None, label="帖子"):
    if not msgs:
        await status.say("❌ 没找到内容", force=True)
        return
    collection = await ensure_collection(status)
    await status.say("📦 正在收…", force=True)
    sent = await copy_unit(collection, msgs, source_ent)
    n = len(sent)
    # 记下「收藏里的 id ↔ 源频道消息」的映射，整理收藏夹时删掉的，频道里也同步删
    if sent:
        try:
            m = load_save_map()
            src_ids = [int(x.id) for x in msgs]
            cid = int(source_ent.id) if source_ent is not None else None
            for i, s in enumerate(sent):
                if s is None or i >= len(src_ids):
                    continue
                m[str(int(s.id))] = {"chat": cid, "src": src_ids[i]}
            save_save_map(m)
        except Exception as e:
            log("收藏映射记录失败：%r" % e)
    if n:
        await status.say("✅ 已收进「%s」：%s，%d 条" % (COLLECTION_TITLE, label, n), force=True)
    else:
        await status.say("⚠️ 没搬成，可能内容太大或受限", force=True)


async def save_post(text, status):
    ent, mid = await resolve_link(text)
    if not mid:
        raise ValueError("这是频道链接，不是帖子链接")
    one = await _client.get_messages(ent, ids=mid)
    if not one:
        raise ValueError("帖子不存在或没权限")
    if one.grouped_id:
        ids = list(range(max(1, mid - 9), mid + 10))
        near = await _client.get_messages(ent, ids=ids)
        msgs = group_around(near, one)
    else:
        msgs = [one]
    await save_msgs_to_collection(msgs, status, ent, label="帖子")


async def save_forward(chat, origins, status):
    # origins = [(源 chat_id, 源 message_id), ...]
    # 注意：Bot API 的 message_id 和用户端看到的 id 不是一套，
    # 所以只认 forward_origin 里的原始消息 id，回源频道取原件。
    pairs = []
    for cid, mid in origins:
        if cid is None or mid is None:
            continue
        pairs.append((cid, int(mid)))
    if not pairs:
        await status.say("❌ 这条转发没带来源，收不了", force=True)
        return

    msgs = []
    seen = set()
    for cid, mid in pairs:
        try:
            ent = await _client.get_entity(cid)
            m = await _client.get_messages(ent, ids=mid)
            if isinstance(m, list):
                m = m[0] if m else None
            if m and m.id not in seen:
                seen.add(m.id)
                msgs.append(m)
        except Exception as e:
            log("取原件失败 %s/%s: %r" % (cid, mid, e))

    if not msgs:
        await status.say("❌ 原件取不到，可能删了或没权限", force=True)
        return

    # 相册：把同 grouped_id 的补齐
    if msgs[0].grouped_id:
        gid = msgs[0].grouped_id
        try:
            near = await _client.get_messages(await _client.get_entity(pairs[0][0]),
                                              ids=list(range(max(1, msgs[0].id - 9), msgs[0].id + 10)))
            msgs = group_around(near, msgs[0])
        except Exception:
            pass

    await save_msgs_to_collection(msgs, status, label="转发")


# ------------------------------------------------------------------ 克隆
async def sync_avatar(source, target, title=""):
    """克隆规则：克隆频道头像直接用源频道的。返回是否同步成功。"""
    try:
        if getattr(target, "photo", None) and not isinstance(target.photo, ChatPhotoEmpty):
            return True
        data = await _client.download_profile_photo(source, file=bytes)
        if not data:
            log("头像同步跳过：源频道没有头像 %s" % title)
            return True
        up = await _client.upload_file(data, file_name="photo.jpg")
        await _client(EditPhotoRequest(channel=target,
                                       photo=InputChatUploadedPhoto(file=up)))
        log("头像已同步：%s" % title)
        return True
    except FloodWaitError as e:
        log("头像同步待补（限流 %ss）：%s" % (e.seconds, title))
        return False
    except Exception as e:
        log("头像同步跳过：%r" % e)
        return False


_PIN_COOLDOWN = [0.0]   # 置顶操作撞 FloodWait 后的冷却截止时间
_FIX = {"running": False, "channel": "", "checked": 0, "incomplete": 0, "fixed": 0, "finished": False}


async def _clone_copy_id(target, msg):
    """在副本里找源消息对应的那条（先按媒体指纹，再按文案）。找不到返回 0。"""
    want = None
    if getattr(msg, "photo", None):
        want = "P%d" % msg.photo.id
    elif getattr(msg, "document", None):
        want = "D%d" % msg.document.id
    if want:
        async for m in _client.iter_messages(target, limit=8000):
            if getattr(m, "photo", None) and want == "P%d" % m.photo.id:
                return int(m.id)
            if getattr(m, "document", None) and want == "D%d" % m.document.id:
                return int(m.id)
    tip = (msg.message or "").strip()[:16]
    if tip:
        async for m in _client.iter_messages(target, limit=8000):
            if tip in (m.message or ""):
                return int(m.id)
    return 0


async def _pin_copy(target, msg):
    """把源帖复制进副本（受限频道直发失败就下载重传）。返回副本消息 id 或 0。"""
    cap = (msg.message or "")[:1024] or None
    sent = None
    if msg.media and not isinstance(msg.media, MessageMediaWebPage):
        try:
            sent = await _client.send_file(target, msg.media, caption=cap)
        except Exception as e:
            log("置顶复制直发失败：%r" % e)
            path = None
            try:
                path = await _client.download_media(msg, file=TMP_DIR)
                if path:
                    sent = await _client.send_file(target, path, caption=cap)
            except Exception as e2:
                log("置顶复制下载重传也失败：%r" % e2)
            finally:
                if path:
                    try:
                        os.remove(path)
                    except Exception:
                        pass
    else:
        sent = await _client.send_message(target, (msg.message or "")[:4000],
                                          link_preview=False)
    if not sent:
        return 0
    first = sent[0] if isinstance(sent, list) else sent
    return int(first.id) if first is not None else 0


def _pin_skip_note(key, pid, err):
    """立刻把「这条置顶置不上」写进 state（后面的置顶撞限流会提前 return，不能等函数末尾）。"""
    try:
        st = load_state()
        r = st.get("channels", {}).get(key)
        if r is None:
            return
        d = dict(r.get("pin_skip") or {})
        d[str(pid)] = {"err": str(err)[:180],
                       "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
        r["pin_skip"] = {k: v for k, v in list(d.items())[-40:]}
        save_state(st)
    except Exception as e:
        log("记录置顶放弃失败：%r" % e)


async def sync_pinned(source, target, key, status=None):
    """把源频道「所有」置顶消息同步到副本（一个频道可以有多条置顶）。

    已经搬过的置顶帖直接复用副本里那一条；没搬过的先复制（受限频道下载重传），
    再逐条置顶。每次克隆/自动续跑都会跑一次，源换了置顶副本跟着换。
    """
    if time.time() < _PIN_COOLDOWN[0]:
        return
    try:
        pinned_msgs = await _client.get_messages(
            source, limit=100, filter=InputMessagesFilterPinned())
        pinned_msgs = [m for m in (pinned_msgs or []) if getattr(m, "id", None)]
    except Exception as e:
        log("读源置顶失败：%r" % e)
        return
    if not pinned_msgs:
        return
    pin_ids = [int(m.id) for m in pinned_msgs]
    st = load_state()
    rec = st.get("channels", {}).get(key) or {}
    if sorted(pin_ids) == sorted(int(x) for x in (rec.get("pinned_src_list") or [])):
        return
    last = int(rec.get("last_id") or 0)
    try:
        target = await _client.get_entity(target)
    except Exception as e:
        log("置顶同步：解析副本失败 %r" % e)
        return
    idmap = load_map(key)
    # 已经判过「这条置顶在副本里根本不存在」的，别再每轮重试（2026-11-30：一天 161 次 MessageIdInvalid）
    pin_skip = dict(rec.get("pin_skip") or {})
    # 一次性扫一遍副本建立索引（否则每条置顶都要翻几千条，慢到十几分钟）
    scan_media = {}
    scan_texts = []
    need_scan = any(not idmap.get(str(m.id)) for m in pinned_msgs)
    if need_scan:
        try:
            async for m in _client.iter_messages(target, limit=8000):
                if getattr(m, "photo", None):
                    scan_media["P%d" % m.photo.id] = int(m.id)
                if getattr(m, "document", None):
                    scan_media["D%d" % m.document.id] = int(m.id)
                t = (m.message or "").strip()
                if t:
                    scan_texts.append((int(m.id), t))
        except Exception as e:
            log("置顶：扫副本建索引失败：%r" % e)
    synced = []
    for msg in sorted(pinned_msgs, key=lambda m: m.id):
        pid = int(msg.id)
        if str(pid) in pin_skip:
            # 之前已判过：这条源置顶在副本里没有对应的消息，置顶不了，别再试
            if pid not in synced:
                synced.append(pid)
            continue
        if pid > last:
            # 这条置顶还没搬进副本，等克隆追到再说
            continue
        tgt_id = int(idmap.get(str(pid)) or 0)
        if not tgt_id:
            want = None
            if getattr(msg, "photo", None):
                want = "P%d" % msg.photo.id
            elif getattr(msg, "document", None):
                want = "D%d" % msg.document.id
            if want:
                tgt_id = int(scan_media.get(want) or 0)
            if not tgt_id:
                tip = (msg.message or "").strip()[:16]
                if tip:
                    for mid, txt in scan_texts:
                        if tip in txt:
                            tgt_id = mid
                            break
        if not tgt_id:
            if is_stickerish(msg) or (rec.get("media_only") and not msg.media):
                log("置顶帖是贴纸/无媒体，media_only 下跳过：src %s" % pid)
                continue
            tgt_id = await _pin_copy(target, msg)
            if tgt_id:
                idmap[str(pid)] = tgt_id
                try:
                    save_map(key, idmap, rec.get("id"))
                except Exception:
                    pass
        if not tgt_id:
            continue
        try:
            await _client(UpdatePinnedMessageRequest(peer=target, id=tgt_id, silent=True))
        except FloodWaitError as e:
            # 置顶也是限流的：撞一次就整体歇一会儿，别每 2 分钟继续撞
            _PIN_COOLDOWN[0] = time.time() + int(getattr(e, "seconds", 600)) + 60
            log("置顶撞限流，%ss 后再试（其余置顶先挂起）" % int(getattr(e, "seconds", 600)))
            return
        except Exception as e:
            err = repr(e)
            if "MessageIdInvalid" in err or "message ID is invalid" in err:
                # 副本里那条已经删了/从没到过 → 这条置顶永远置不上，记进 pin_skip 不再重试
                pin_skip[str(pid)] = {"err": err[:180],
                                      "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
                _pin_skip_note(key, pid, err)
                if pid not in synced:
                    synced.append(pid)
                log("置顶放弃 src %s：副本里没有这条（已记档，不再重试）" % pid)
                continue
            log("置顶同步失败 src %s：%r" % (pid, e))
            continue
        synced.append(pid)
        log("源置顶已同步：src %s -> tgt %s" % (pid, tgt_id))
        await asyncio.sleep(2.5)   # 置顶接口很敏感，逐条之间留点间隔
    if synced:
        st = load_state()
        r = st.get("channels", {}).get(key)
        if r is not None:
            r["pinned_src_list"] = synced
            if pin_skip:
                r["pin_skip"] = {k: v for k, v in list(pin_skip.items())[-40:]}
            save_state(st)
    elif pin_skip:
        st = load_state()
        r = st.get("channels", {}).get(key)
        if r is not None and r.get("pin_skip") != pin_skip:
            r["pin_skip"] = {k: v for k, v in list(pin_skip.items())[-40:]}
            save_state(st)


async def ensure_posters_can_post(channel, status=None):
    """把轮发池里的每个号拉进副本、只给「发消息」权限。

    副本是主号建的，备号根本不在里面 → 轮到备号发帖就报
    "Could not find the input entity for PeerChannel(..."，整帖被跳过。
    2026-11-09 23:3x 克隆某频道时踩的，所以建好副本就顺手办好。
    """
    link = None
    try:
        inv = await _client(ExportChatInviteRequest(channel))
        link = inv.link
    except FloodWaitError:
        raise
    except Exception as e:
        log("取副本邀请链接失败：%r" % e)
        return
    if not link or "+" not in link:
        log("副本没有可用的邀请链接，跳过备号入群")
        return
    rights = ChatAdminRights(post_messages=True)
    done = []
    for p in POSTERS:
        cli = p.get("cli")
        if cli is None or cli is _client:
            continue
        try:
            await cli(ImportChatInviteRequest(link.split("+")[-1]))
        except FloodWaitError:
            raise
        except Exception:
            pass      # 已经在群里就行，报 USER_ALREADY_PARTICIPANT 也当成功
        try:
            me = await cli.get_me()
            # 2026-12-01：主号实体缓存里根本没有备号（从没私聊过）→ get_entity(me.id)
            # 必报 "Could not find the input entity for PeerUser(...)"，一天 21 次，
            # 这些备号就一直进不了副本、轮到它们发帖就整帖失败。
            # 改用备号 get_me() 自带的 access_hash 拼 InputPeerUser，绕开实体缓存。
            if getattr(me, "access_hash", None):
                u = InputPeerUser(me.id, me.access_hash)
            else:
                u = await _client.get_entity(me.id)
            await _client(EditAdminRequest(channel, u, rights, rank="poster"))
            done.append(p["name"])
        except FloodWaitError:
            raise
        except Exception as e:
            log("备号入副本失败 %s：%r" % (p.get("name"), e))
    if done:
        log("备号已入副本并可发帖：%s" % ("/".join(done),))


async def clone_channel(text, status):
    """单通道：同一时刻只跑一个克隆，评论跟着帖子一起搬。"""
    async with _clone_lock:
        await _clone_channel(text, status)


async def _clone_channel(text, status):
    log("clone_channel start %r" % text)
    source, _ = await resolve_link(text)
    log("clone_channel resolved %s" % entity_title(source))
    if not isinstance(source, Channel):
        await status.say("❌ 只能搬频道，群组不行", force=True)
        return
    title = entity_title(source)
    key = src_key(source)
    # 源是「群」还是「频道」决定搬法：群里的回复要在副本里也保持 reply 关系，
    # 不能像频道那样把每条都当独立帖拍平（源频道就是这么坏掉的）。
    src_is_group = bool(getattr(source, "megagroup", False)) and not getattr(source, "broadcast", False)
    if src_is_group:
        log("源是群组（megagroup），按「群→群」搬，回复关系一并映射：%s" % title)

    st = load_state()
    rec = st.get("channels", {}).get(key)
    if rec:
        try:
            target = tg_input(rec)
            await _client.get_entity(target)
            last_id = int(rec.get("last_id") or 0)
            await status.say("♻️ 搬过「%s」，从第 %d 条往后接着补…" % (title, last_id), force=True)
        except Exception as e:
            # 已有记录但暂时解析不到目标：绝不新建，免得建出重复频道。
            await status.say("❌ 已有副本记录但解析失败：%r；先不新建，稍后重试。" % (e,), force=True)
            return
    if not rec:
        await status.say("📢 建副本「%s」…" % (title + CLONE_SUFFIX)[:100], force=True)
        created = await _call_wait(CreateChannelRequest(
            title=(title + CLONE_SUFFIX)[:100],
            about=("克隆自 %s" % title)[:255],
            megagroup=bool(src_is_group),
        ), "建副本", status)
        if created is None or not created.chats:
            await status.say("❌ 建副本失败（Telegram 一直限流），稍后再试", force=True)
            return
        target = created.chats[0]
        target = await _client.get_entity(target)
        link = ""
        try:
            inv = await _client(ExportChatInviteRequest(target))
            link = inv.link
        except Exception:
            pass
        rec = {
            "id": target.id,
            "access_hash": target.access_hash,
            "title": target.title,
            "source": title,
            "last_id": 0,
            "done": 0,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "link": link,
        }
        st = load_state()
        st.setdefault("channels", {})[key] = rec
        save_state(st)
        last_id = 0
        await status.say("✅ 副本建好：%s" % (link or target.title), force=True)

    tgt_full = (await _client.get_entity(target)
                if isinstance(target, InputChannel) else target)
    queue_drop(text, key)
    await ensure_posters_can_post(tgt_full, status)
    if not await sync_avatar(source, tgt_full, title):
        s0 = load_state()
        r0 = s0.get("channels", {}).get(key)
        if r0 is not None:
            r0["avatar_pending"] = True
            save_state(s0)
    # 源频道的置顶也搬到副本置顶（限流/失败都不挡后面的搬运）
    try:
        await sync_pinned(source, tgt_full, key, status)
    except Exception as e:
        log("置顶同步跳过：%r" % e)

    # 评论区必须先挂好再搬帖子：Telegram 只给挂好之后的帖子建镜像，
    # 有了镜像 comment_to 才认得「这是哪条帖子的评论」。
    if getattr(source, "megagroup", False):
        src_group = tgt_group = None      # 群组本身没有讨论组，别乱建
    else:
        src_group = await linked_group(source)
        tgt_group = await ensure_comment_group(tgt_full, title, key, status)
    comments_on = bool(src_group and tgt_group)
    if comments_on:
        log("评论区就绪 %s -> %s" % (src_group.id, tgt_group.id))
    elif src_group is None:
        log("源频道没有讨论组，只搬正文")
    else:
        await status.say("⚠️ 评论区没挂上，这次先只搬正文", force=True)

    clone_id = int(tgt_full.id)
    idmap = load_map(key)

    # 顺序硬准则（作者）：断点只在整帖成功后前移，重启会从 last_id 重发。
    # 如果上次崩/重启时已经发出去了几条但还没记账，它们会排在副本尾部变成重复段落 ——
    # 顺序就乱了。所以开工前先把「断点之后发出去、但没记账」的消息删掉，
    # 退回到最后一个断点，让重发出来的正好接在正确位置。
    # 记账用 last_tgt（每帖写完立刻落盘）—— 比靠 idmap 稳，idmap 十分钟才存一次。
    _st0 = load_state()
    _r0 = _st0.get("channels", {}).get(key) or {}
    last_tgt = int(_r0.get("last_tgt") or 0)
    known = set()
    for v in idmap.values():
        try:
            known.add(int(v))
        except (TypeError, ValueError):
            pass
    if last_id and last_tgt and known:
        try:
            tail = await _client.get_messages(tgt_full, limit=60)
            # 置顶索引可能是多段（主帖 + 若干条 reply）：整条链都不能当孤儿删
            try:
                _pf = await _client(GetFullChannelRequest(tgt_full))
                _pinned_id = int(getattr(_pf.full_chat, "pinned_msg_id", 0) or 0)
            except Exception:
                _pinned_id = 0
            orphans = []
            for m in tail:                       # 尾部按 id 从大到小
                _index_part = bool(_pinned_id) and int(m.reply_to_msg_id or 0) == _pinned_id
                # 只有「断点之后、没记账」的帖子才算孤儿；置顶消息（标签索引）
                # 及其续页单独保命，遇到它就不再往回滚，保证置顶索引不会被误删
                if (int(m.id) > last_tgt and int(m.id) not in known) and not m.pinned and not _index_part:
                    orphans.append(m)
                else:
                    break
            if 0 < len(orphans) <= 40:
                for m in orphans:
                    await _client.delete_messages(tgt_full, [m.id])
                log("回滚副本尾部 %d 条（超过断点 %d 的没记账帖 → 防重复）"
                    % (len(orphans), last_tgt))
        except FloodWaitError:
            raise
        except Exception as e:
            log("副本尾部回滚失败（照常续跑）：%r" % e)
    rewrite = make_rewriter(source, clone_id, idmap)

    st = load_state()
    r = st.get("channels", {}).get(key)
    if r is not None:
        r["src"] = text
        r["pending"] = True
        r["follow"] = True          # 克隆流程自带自动更新：搬完继续盯源
        save_state(st)
    # 只搬带媒体的帖子（群聊里纯文字闲聊不要）—— 每条克隆有独立开关 media_only
    media_only = bool((load_state().get("channels", {}).get(key) or {}).get("media_only"))

    stats = {"done": 0, "skipped": 0, "seen": last_id, "comments": 0, "cskip": 0}
    committed = {"done": 0, "comments": 0}
    pending_fix = []          # [(entity, msg_id)]：结尾补链接用
    buf = []
    buf_gid = None

    async def checkpoint():
        s = load_state()
        r = s.get("channels", {}).get(key)
        if r is not None:
            r["last_id"] = max(int(r.get("last_id") or 0), stats["seen"])
            r["done"] = int(r.get("done") or 0) + (stats["done"] - committed["done"])
            r["comments"] = (int(r.get("comments") or 0)
                             + stats["comments"] - committed["comments"])
            r["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            save_state(s)
        committed["done"] = stats["done"]
        committed["comments"] = stats["comments"]
        save_map(key, idmap, clone_id)

    _ord0 = int(((load_state().get("channels", {}).get(key) or {}).get("last_tgt")) or 0)
    order_state = {"last": _ord0}

    async def flush(batch):
        """返回 {源消息 id: 副本 Message}。"""
        if not batch:
            return {}
        for attempt in range(4):
            try:
                # 群组模式：把源里的 reply 关系映射到副本对应消息上（idmap 是 src→tgt）。
                reply_to = None
                if src_is_group and batch:
                    rt = getattr(batch[0], "reply_to", None)
                    rid = getattr(rt, "reply_to_msg_id", None) if rt is not None else None
                    if rid:
                        reply_to = idmap.get(str(rid))
                        if reply_to is None:
                            log("被回复的 %s 还没搬进副本，这条先不挂回复" % rid)
                sent = await copy_unit(target, batch, source, rewrite=rewrite, reply_to=reply_to)
                sent_ids = [int(x.id) for x in (sent or []) if x is not None]
                # 顺序硬校验（既定准则）：源按 id 升序搬 → 副本也必须跟着升序，
                # 且这一单的第一条一定要排在上一单最后一条之后。乱序 = 错搬，整单作废。
                prev = order_state["last"]
                if sent_ids and (sent_ids != sorted(sent_ids)
                                 or (prev and sent_ids[0] <= prev)):
                    log("顺序异常：本单 ids=%s / 上一单结尾 %s → 整单作废"
                        % (sent_ids, prev))
                    for x in (sent or []):
                        if x is None:
                            continue
                        try:
                            await _client.delete_messages(target, [x.id])
                        except Exception:
                            pass
                    raise RuntimeError("顺序倒了 ids=%s prev=%s" % (sent_ids, prev))
                if sent_ids:
                    order_state["last"] = sent_ids[-1]
                    # 每帖成功立刻记下副本的最后一条 id：崩了重启也只知道「该删到哪」，
                    # 不会把已经发出去的重发一遍（重复段落 = 顺序错）
                    try:
                        _s = load_state()
                        _r = _s.get("channels", {}).get(key)
                        if _r is not None:
                            _r["last_tgt"] = sent_ids[-1]
                            _r["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            save_state(_s)
                    except Exception:
                        pass
                stats["done"] += len([m for m in batch if m.text or m.media])
                pace_recover(_LAST_PACE["p"])
                return align_sent(batch, sent)
            except FloodWaitError as e:
                log("FloodWait %ss" % e.seconds)
                pace_flood(e.seconds, _LAST_PACE["p"])
                await asyncio.sleep(e.seconds + 4)
            except Exception as e:
                log("这组失败 ids=%s: %r" % ([m.id for m in batch], e))
                if "WorkerBusy" in repr(e) or "having internal issues" in repr(e):
                    # Telegram 自己忙，不是我们的错，等一会儿重试这一组，别记跳过。
                    log("Telegram 忙，等 8 秒重试这一组")
                    await asyncio.sleep(8)
                    continue
                stats["skipped"] += 1
                for m in batch:
                    record_skip(source, m, "download_timeout" if isinstance(e, (HardFail, asyncio.TimeoutError)) else "copy_fail")
                return {}
        return {}

    async def handle_unit(unit):
        sent_map = await flush(unit)
        for m in unit:
            tgt = sent_map.get(m.id)
            if tgt is not None:
                idmap[str(m.id)] = int(tgt.id)
                _note_fix(pending_fix, target, tgt, m)
        if comments_on:
            for m in unit:
                tgt = sent_map.get(m.id)
                if tgt is None:
                    continue
                try:
                    stats["comments"] += await copy_comments(
                        source, src_group, target, m, tgt, rewrite, stats,
                        tgt_group=tgt_group, pending_fix=pending_fix)
                except FloodWaitError:
                    raise
                except Exception as e:
                    log("评论处理失败 post=%s：%r" % (m.id, e))
        return sent_map

    async def _unit_and_note(unit):
        """搬一个单位；没搬成的写进待补清单（游标照样前移，靠自检来补）。

        2026-11-29 源频道 教训：跳过也前移游标 = 永久漏。所以「前移」和「记账」必须分开：
        游标只是读到哪，缺失由 _pending_skip.json + verify_tail 兜。
        """
        sent_map = await handle_unit(unit) or {}
        miss = [m for m in unit if m.id not in sent_map]
        for m in miss:
            try:
                size = (m.file.size if getattr(m, "file", None) else 0) or 0
            except Exception:
                size = 0
            pending_add(key, m.id, "copy_fail", size)
        if miss:
            log("漏搬 %d 条（源 %s）→ 记进待补清单"
                % (len(miss), ",".join(str(m.id) for m in miss[:5])))
        return sent_map

    # 断点用 cur 记录「已经整帖处理完」的位置：中途撞 FloodWait 时从 cur 续，
    # 不重发已发过的帖子，也不会跳过还没发的（stats["seen"] 是读到哪，不等于发到哪）。
    cur = last_id

    # 批次闸（2026-11-10）：「检查自动更新」时发现 siwatiantan 这种上万条的大频道
    # 会把 worker 一个人占住，别的频道源里来了新帖只排队不执行。所以一轮最多干
    # SIMPLE_BATCH_SECS 秒，到点就先收工、把自己重新入队，队列里排着的自动更新能先跑。
    _t0 = time.time()
    BATCH_SECS = int(os.getenv("SIMPLE_BATCH_SECS", "900"))
    _stop = False

    def _persist_cur(c):
        """每处理完一帖就把「处理到哪」落到 state：崩了重启从这之后接着来，
        不会把已经发出去的重发一遍（重复段落 = 顺序错）。"""
        try:
            s = load_state()
            r = s.get("channels", {}).get(key)
            if r is not None and int(r.get("last_id") or 0) < c:
                r["last_id"] = c
                save_state(s)
        except Exception:
            pass

    async def adv(v):
        nonlocal cur
        if v > cur:
            cur = v
            _persist_cur(cur)
        return cur
    while True:
        try:
            async for m in _client.iter_messages(source, reverse=True, min_id=cur):
                stats["seen"] = max(stats["seen"], m.id)
                if getattr(m, "action", None) is not None:
                    cur = await adv(m.id)
                    continue
                if media_only:
                    # 只搬图/视/音频：纯文字、表情包贴纸（粘贴属性或 webm/tgs）一律跳过
                    if is_stickerish(m) or not (m.media and not isinstance(m.media, MessageMediaWebPage)):
                        stats["skipped"] += 1
                        cur = await adv(m.id)
                        continue
                if m.grouped_id:
                    if buf and m.grouped_id != buf_gid:
                        await _unit_and_note(buf)
                        cur = await adv(buf[-1].id)
                        buf = []
                    buf_gid = m.grouped_id
                    buf.append(m)
                    if len(buf) >= 10:
                        await _unit_and_note(buf)
                        cur = await adv(buf[-1].id)
                        buf = []
                else:
                    if buf:
                        await _unit_and_note(buf)
                        cur = await adv(buf[-1].id)
                        buf = []
                        buf_gid = None
                    await _unit_and_note([m])
                    cur = await adv(m.id)

                await asyncio.sleep(random.uniform(0.2, 0.8))   # 节奏交给 pace_wait，这里只留一点间隔
                if time.time() - _t0 >= BATCH_SECS:
                    _stop = True
                    break
                n = stats["done"] + stats["skipped"]
                if n and n % 10 == 0:
                    stats["seen"] = cur          # 只把处理完的位置落盘
                    await checkpoint()
                    await status.say("🔄 已搬 %d 帖 / %d 评论（跳过 %d）…到 id %d" % (
                        stats["done"], stats["comments"], stats["skipped"], cur))
            if _stop:
                stats["seen"] = max(stats["seen"], cur)
                await checkpoint()
                _s = load_state()
                _r = _s.get("channels", {}).get(key)
                if _r is not None:
                    _r["pending"] = True
                    _r["follow"] = True
                    _r["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    save_state(_s)
                # 2026-11-10 19:0x：这里以前用 prio 1，导致大频道的续跑批次
                # 永远插在别的频道「新帖更新」前面（那些是 prio 9）→ 小更新被饿死。
                await put_job(9, ("resume", text))
                log("批次到点 %ds，先收工让别的频道跟上；已重新入队 %s @ id %s"
                    % (BATCH_SECS, key, cur))
                return
            break
        except FloodWaitError as e:
            wait = int(e.seconds) + 5
            log("克隆中限流 %ss，从 id %d 续（已发的不重发）" % (wait, cur))
            buf = []
            buf_gid = None
            await asyncio.sleep(wait)

    stats["seen"] = max(stats["seen"], cur)
    if buf:
        await _unit_and_note(buf)
        cur = await adv(buf[-1].id)
        stats["seen"] = max(stats["seen"], cur)
    await checkpoint()

    if pending_fix:
        try:
            fixed = await fixup_links(pending_fix, rewrite)
            log("补链接完成 %d 条（候选 %d）" % (fixed, len(pending_fix)))
        except FloodWaitError as e:
            log("补链接 FloodWait %ss" % e.seconds)
            await asyncio.sleep(e.seconds + 4)

    # 头像：开头撞限流没同步成的，跑完补一次（克隆规则：头像必须跟源频道一致）
    s = load_state()
    r = s.get("channels", {}).get(key, {})
    if r.get("avatar_pending"):
        if await sync_avatar(source, tgt_full, title):
            s = load_state()
            r = s.get("channels", {}).get(key)
            if r is not None:
                r.pop("avatar_pending", None)
                save_state(s)
                log("头像补齐：%s" % title)
        else:
            log("头像仍没补上，下次续跑再试：%s" % title)

    # 资源清理：评论区就是评论的家，默认保留；只有 state 里标了
    # temp_group 且 keep_group=false 的临时群才删（删组 = 删评论，别乱删）。
    s = load_state()
    r = s.get("channels", {}).get(key) or {}
    g = r.get("group")
    if g and r.get("temp_group") and not r.get("keep_group", True):
        try:
            _defer_delete(InputChannel(int(g["id"]), int(g.get("access_hash") or 0)),
                          "评论区 %s" % g.get("title", ""))
            log("评论区已排期删除：%s" % g.get("title", ""))
        except Exception as e:
            log("评论区删除失败：%r" % e)

    s = load_state()
    r = s.get("channels", {}).get(key, {})
    link = r.get("link") or ""
    total_c = int(r.get("comments") or 0)
    if stats["done"] == 0 and stats["skipped"] == 0:
        await status.say("✅ 「%s」没有新帖子。" % title, force=True)
    else:
        await status.say("✅ 搬完「%s」：%d 帖 / %d 评论（跳过 %d）\n%s" % (
            title, stats["done"], total_c, stats["skipped"], link), force=True)
    log("克隆完成 %s done=%s comments=%s skipped=%s" % (
        key, stats["done"], stats["comments"], stats["skipped"]))
    s = load_state()
    r = s.get("channels", {}).get(key)
    if r is not None:
        r["pending"] = False
        r["follow"] = True          # 搬完不等于结束：源有新帖就接着搬
        r["follow_since"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        save_state(s)
        try:
            await status.say("🔁 已开启自动更新：每 10 分钟看一次源，有新帖自动接着搬。", force=True)
        except Exception:
            pass
    await enqueue_pending(except_key=key)


# ------------------------------------------------------------------ 任务
async def handle_job(job):
    kind = job[0]
    log("job start %s" % (kind,))
    try:
        if kind == "link":
            _, text, chat, mid = job
            status = Status(chat, await asyncio.to_thread(bot_send, chat, "📥 收到，正在看…"))
            parsed = parse_link(text)
            if parsed and parsed[2]:
                await save_post(text, status)
            else:
                queue_add(text)
                await clone_channel(text, status)
        elif kind == "api_clone":
            _, link = job
            queue_add(link)
            mid = await asyncio.to_thread(bot_send, ADMIN, "📥 收到链接，开始搬运…")
            status = Status(ADMIN, mid)
            await clone_channel(link, status)
        elif kind == "resume":
            _, link = job
            queue_add(link)
            await clone_channel(link, _AutoStatus())
        elif kind == "save":
            _, chat, mids = job
            status = Status(chat, await asyncio.to_thread(bot_send, chat, "📥 收到，正在收…"))
            await save_forward(chat, mids, status)
    except FloodWaitError as e:
        wait = min(int(e.seconds) + 5, 1800)
        log("任务 FloodWait %ss，%d 秒后重排" % (e.seconds, wait))
        await asyncio.sleep(wait)
        await put_job(1, job)      # 别让整个任务因为一次限流就没了
    except Exception as e:
        log("任务出错 %r\n%s" % (e, traceback.format_exc()))
        chat = None
        if kind == "link":
            chat = job[2]
        elif kind == "api_clone":
            chat = ADMIN
        elif kind == "save":
            chat = job[1]
        if chat:
            try:
                await asyncio.to_thread(bot_send, chat, "❌ %s" % str(e)[:500])
            except Exception:
                pass


async def worker():
    while True:
        item = await _job_q.get()
        job = item[-1]
        log("worker got %s" % (job[0],))
        try:
            await handle_job(job)
        finally:
            _job_q.task_done()
            if _job_q.empty():
                _done.set()


async def put_job(prio, job):
    """入队：prio 越小越先跑（1=用户点的，9=自动续跑）。"""
    global _job_seq
    _job_seq += 1
    await _job_q.put((prio, _job_seq, job))


def queue_add(link):
    """待办队列落盘：任务在内存队列里排队时进程重启，重启后还能接着搬。"""
    st = load_state()
    q = st.setdefault("queue", [])
    if link not in q:
        q.append(link)
        save_state(st)
        log("待办落盘：%s" % link)


def queue_drop(link, key=None):
    st = load_state()
    q = st.get("queue") or []
    keep = [e for e in q
            if not (e == link or (key and key and key.lower() in e.lower()))]
    if len(keep) != len(q):
        st["queue"] = keep
        save_state(st)
        log("待办出队：%s" % link)


# ------------------------------------------------------------------ 收消息
_pending_groups = {}


async def flush_group(gid, chat, delay=1.2):
    await asyncio.sleep(delay)
    mids = _pending_groups.pop(gid, [])
    if mids:
        await put_job(1, ("save", chat, mids))


async def handle_update(up):
    msg = up.get("message")
    if not msg:
        return
    log("handle_update from=%s" % ((msg.get("from") or {}).get("id"),))
    if (msg.get("from") or {}).get("id") != ADMIN:
        return
    chat = msg["chat"]["id"]
    text = msg.get("text") or ""
    mid = msg["message_id"]
    _remember_chat(chat)   # 每日报告发给最近跟我说话的这个号

    if text.startswith("/start") or text.startswith("/help"):
        await asyncio.to_thread(bot_send, chat, INTRO)
        return

    if "t.me/" in text or "telegram.me/" in text or re.fullmatch(r"@[A-Za-z0-9_]{3,}", text.strip()):
        await put_job(1, ("link", text, chat, mid))
        return

    gid = msg.get("media_group_id")
    is_forward = bool(msg.get("forward_origin") or msg.get("forward_from_chat") or msg.get("forward_from"))
    has_media = any(k in msg for k in ("photo", "video", "document", "audio", "voice", "animation"))
    if is_forward:
        fo = msg.get("forward_origin") or {}
        fchat = fo.get("chat") or msg.get("forward_from_chat") or {}
        fmid = fo.get("message_id") or msg.get("forward_from_message_id")
        origin = (fchat.get("id"), fmid)
        if gid:
            _pending_groups.setdefault(gid, []).append(origin)
            if len(_pending_groups[gid]) == 1:
                asyncio.create_task(flush_group(gid, chat))
        else:
            await put_job(1, ("save", chat, [origin]))
        return
    if has_media:
        await asyncio.to_thread(bot_send, chat,
                                "这个直接发我收不了。\n转发给我（或发帖子链接）就能收进收藏。")
        return

    await asyncio.to_thread(bot_send, chat, INTRO)


async def heartbeat():
    """Keep the userbot session alive; reconnect only when it is really down.

    A stuck Bot-API poll is handled inside poll_loop: reconnecting the userbot
    would not fix it and could abort a running clone job.
    """
    global _last_heartbeat_reconnect
    backoff = 10
    while True:
        await asyncio.sleep(30)
        try:
            if _client is None:
                continue
            if _client.is_connected():
                backoff = 10
                continue
            now = time.time()
            if now - _last_heartbeat_reconnect < backoff:
                continue
            _last_heartbeat_reconnect = now
            log("心跳：Telegram 连接断开，尝试重连")
            try:
                await _client.connect()
                log("心跳：Telegram 重连成功")
                backoff = 10
            except Exception as e:
                log("心跳：Telegram 重连失败 %r，%ss 后再试" % (e, backoff))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
        except Exception as e:
            log("心跳异常：%r" % (e,))


def next_poll_delay(delay):
    """Bounded exponential backoff for a failed Bot-API poll: 3 → 6 → ... → 20.

    2026-12-01：上限从 60s 收到 20s。失败基本是 TLS 抖动，实测 3 秒后重试多半就通，
    等满 60 秒只是让控制端白白失联（当天累计约 1.5 小时）。
    """
    return min(delay * 2, 20)


async def poll_loop(start_offset=0):
    global _last_poll_ok
    offset = start_offset
    log("轮询开始 offset=%s" % offset)
    delay = 3
    while True:
        try:
            r = await asyncio.to_thread(get_updates_raw, offset)
        except Exception as e:
            log("getUpdates err %r" % e)
            r = {"ok": False}
        if not r.get("ok"):
            why = r.get("description") or r.get("error") or "ok=false"
            log("getUpdates 失败（%s），%ss 后重试（指数退避，上限 60s）"
                % (str(why)[:200], delay))
            await asyncio.sleep(delay)
            delay = next_poll_delay(delay)
            continue
        delay = 3
        _last_poll_ok = time.time()
        for up in r.get("result") or []:
            offset = max(offset, up["update_id"] + 1)
            msg = up.get("message") or {}
            log("update %s from=%s text=%r" % (up["update_id"], (msg.get("from") or {}).get("id"), (msg.get("text") or "")[:60]))
            try:
                await handle_update(up)
            except Exception as e:
                log("handle update err %r" % e)


# ------------------------------------------------------------------ 启动
class _AutoStatus:
    """自动续跑时没有真人聊天对象，状态只写日志。"""

    async def say(self, text, force=False):
        log("自动续跑：%s" % text)


_auto_resumed = False


async def auto_resume():
    """Bot 被外部杀掉后重启：把 state 里 pending=True 的克隆接着跑。

    只入队，不直接跑：所有克隆都排进同一条队列，才不会两条一起跑、吃 FloodWait。
    """
    global _auto_resumed
    await asyncio.sleep(5)
    if _auto_resumed:
        return
    st = load_state()
    pend = [(k, v) for k, v in st.get("channels", {}).items()
            if v.get("pending") and not v.get("paused")]
    todo = list(st.get("queue") or [])
    if not pend and not todo:
        return
    _auto_resumed = True
    for key, rec in pend:
        log("自动续跑入队 %s：从 id %s 继续" % (key, rec.get("last_id")))
        await put_job(9, ("resume", rec.get("src") or key))
    # 上次没轮到的待办（排在别的任务后面时进程重启了）：接着排
    for link in todo:
        log("待办恢复入队：%s" % link)
        await put_job(9, ("resume", link))


async def enqueue_pending(except_key=None):
    """一个克隆跑完后，把其他还没跑完的 pending 排到队尾（paused 的也排）。"""
    st = load_state()
    for k, v in (st.get("channels") or {}).items():
        if k == except_key or not v.get("pending"):
            continue
        log("排队下一个：%s（从 id %s）" % (k, v.get("last_id")))
        await put_job(9, ("resume", v.get("src") or k))


_auto_queued = {}          # key -> 上次自动入队时间戳，防同一个源 10 分钟里反复插队
_auto_bad = {}             # key -> 连续探源失败次数；失败的源少刷日志
AUTO_SECS = int(os.getenv("SIMPLE_AUTO_SECS", "120"))


async def auto_update_loop():
    """自动更新：定时看每个源有没有新帖，有就接上搬。

    不是只管当前那一条 —— state 里每条克隆都算，新帖进来自己续上。
    """
    await asyncio.sleep(45)
    while True:
        try:
            st = load_state()
            now = time.time()
            _dirty = False
            for key, rec in (st.get("channels") or {}).items():
                if rec.get("paused"):
                    continue
                if rec.get("follow") is False:
                    continue
                src = rec.get("src") or key
                lr = rec.get("last_run")
                busy = False
                try:
                    if rec.get("pending") and lr:
                        busy = (datetime.now() - datetime.strptime(
                            lr, "%Y-%m-%d %H:%M:%S")).total_seconds() <= 1800
                except Exception:
                    busy = bool(rec.get("pending"))
                if busy:
                    continue
                if now - float(_auto_queued.get(key) or 0) < 1800:
                    continue
                if _auto_bad.get(key, 0) >= 3:
                    continue
                try:
                    ent = await _client.get_entity(src)
                    msgs = await _client.get_messages(ent, limit=1)
                    latest = int(msgs[0].id) if msgs else 0
                except Exception as e:
                    n = _auto_bad.get(key, 0) + 1
                    _auto_bad[key] = n
                    if n == 1:
                        log("自动更新 %s 探源失败（后续静默）：%r" % (key, e))
                    # 2026-12-01：网络抖动/掉线不算「源坏了」，只有解析不到实体这种
                    # 确定性错误才累计；累计到 12 次就自动暂停，别每 10 分钟白试一天。
                    txt = repr(e)
                    transient = any(t in txt for t in (
                        "ConnectionError", "disconnected", "AuthKeyDuplicated",
                        "FloodWait", "TimeoutError", "TimedOut", "ServerError"))
                    if not transient:
                        rec["src_fail"] = int(rec.get("src_fail") or 0) + 1
                        if rec["src_fail"] >= 12 and not rec.get("paused"):
                            rec["paused"] = True
                            rec["pause_reason"] = "src_unresolvable"
                            log("自动更新 %s 连续 %d 次解析不到源，已自动暂停"
                                "（修好源链接后手动恢复）" % (key, rec["src_fail"]))
                    _dirty = True
                    continue
                if rec.get("src_fail"):
                    rec["src_fail"] = 0
                    _dirty = True
                _auto_bad.pop(key, None)
                # 置顶同步：跟有没有新帖无关，源换了置顶就跟着换（失败不影响搬帖）
                # 2026-12-01：每个频道每轮（10 分钟）都去读一次源置顶 = 一天 1500+ 次请求，
                # 常常撞 FLOOD_WAIT（718s 那种）把后面所有频道一起挂起。改成每频道 30 分钟看一次。
                if now - float(rec.get("pin_checked") or 0) > 1800:
                    rec["pin_checked"] = now
                    _dirty = True
                    try:
                        await sync_pinned(ent, tg_input(rec), key)
                    except Exception:
                        pass
                last = int(rec.get("last_id") or 0)
                if latest - last < 1:
                    continue
                _auto_queued[key] = now
                log("自动更新 %s：源到 %s，从 %s 续（新 %d 条）"
                    % (key, latest, last, latest - last))
                await put_job(9, ("resume", src))
            if _dirty:
                save_state(st)
        except Exception as e:
            log("自动更新循环出错：%r" % (e,))
        await asyncio.sleep(AUTO_SECS)


def take_lock():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        return None


async def main():
    global _client, _ready
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", help="发这个链接给 bot，跑一遍并退出")
    ap.add_argument("--selftest-forward", help="把这个帖子转发给 bot，跑一遍并退出")
    args = ap.parse_args()

    lock = take_lock()
    if lock is None:
        log("已有实例在跑，退出")
        return

    # Start the local API before Telegram setup: the port must exist during the
    # (sometimes slow, proxied) login window. POSTs get 503 until ready.
    if not (args.selftest or args.selftest_forward):
        start_api()

    cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    proxy = {"proxy_type": "http", "addr": "127.0.0.1", "port": PROXY_PORT, "rdns": True}
    TMP_DIR.mkdir(exist_ok=True)

    _client = TelegramClient(str(SESSION), cfg["api_id"], cfg["api_hash"],
                             proxy=proxy, connection_retries=5, timeout=30)
    await _client.connect()
    if not await _client.is_user_authorized():
        log("aobaxi.session 未授权")
        return
    me = await _client.get_me()
    log("userbot 在线：%s id=%s" % (me.first_name, me.id))
    await init_posters()
    try:
        await _client.get_dialogs(limit=1)
    except Exception:
        pass

    start_offset = 0
    if args.selftest or args.selftest_forward:
        start_offset = await asyncio.to_thread(skip_backlog)
    else:
        _ready = True
        log("就绪：API 可接收搬运请求")
    asyncio.create_task(poll_loop(start_offset))
    asyncio.create_task(worker())
    asyncio.create_task(heartbeat())
    if not (args.selftest or args.selftest_forward):
        asyncio.create_task(auto_resume())
        asyncio.create_task(auto_update_loop())
        asyncio.create_task(selfcheck_loop())
        asyncio.create_task(daily_report_loop())
        asyncio.create_task(save_sync_loop())

    if args.selftest or args.selftest_forward:
        await asyncio.sleep(1.0)
        await _client.send_message(BOT_USERNAME, "/start")
        await asyncio.sleep(1.0)
        _done.clear()
        if args.selftest:
            await _client.send_message(BOT_USERNAME, args.selftest)
        else:
            ent, mid = await resolve_link(args.selftest_forward)
            msg = await _client.get_messages(ent, ids=mid)
            await _client.forward_messages(BOT_USERNAME, msg, ent)
        try:
            await asyncio.wait_for(_done.wait(), timeout=900)
            print("SELFTEST_DONE", flush=True)
        except asyncio.TimeoutError:
            print("SELFTEST_TIMEOUT", flush=True)
        await asyncio.sleep(1.0)
        return

    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        # launch_simple.py keeps stderr; this also preserves the reason in the
        # service log when the process is started detached with stdio=DEVNULL.
        log("fatal: %r" % (e,))
        log(traceback.format_exc())
        raise
