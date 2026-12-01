# -*- coding: utf-8 -*-
"""只读检查：每个开着 follow 的频道，源最新一条 id 与本地 last_id 的差距。
不改任何东西、不发消息。

⚠️ 绝对不要复制 ops.session 来连！复制同一个 session 并发连 = AuthKeyDuplicatedError，
会把主号的 key 永久吊销（2026-11-21、2026-11-27 各踩过一次）。
这里改用独立的 sessions/main_qr（同一个号、另一把 key），只读、单连接。
"""
import asyncio
import json
import os
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.types import PeerChannel

import proxycfg

BASE = Path(os.environ.get("CLONE_HOME", str(Path(__file__).resolve().parent.parent)))
STATE = BASE / "simplebot" / "simple_state.json"
SESSION = BASE / "sessions" / "main_qr"   # 独立 key，不要动 ops.session


async def main():
    st = json.loads(STATE.read_text(encoding="utf-8"))
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8-sig"))
    cli = TelegramClient(str(SESSION), cfg["api_id"], cfg["api_hash"], proxy=proxycfg.tcp(),
                         connection_retries=5, timeout=30)
    await cli.connect()
    print("proxy_port=%s" % proxycfg.PORT)
    rows = []
    for key, ch in st["channels"].items():
        if not ch.get("follow") or ch.get("retired") or ch.get("paused"):
            continue
        src = ch.get("src") or ""
        try:
            if "/c/" in src:
                ent = PeerChannel(int(key))
            else:
                ent = await cli.get_entity(src.split("/")[-1])
            msgs = await cli.get_messages(ent, limit=1)
            latest = msgs[0].id if msgs else 0
            gap = latest - int(ch.get("last_id") or 0)
            rows.append((key, ch.get("title", "")[:22], ch.get("last_id"), latest, gap,
                         ch.get("last_run", "")))
        except Exception as e:
            rows.append((key, ch.get("title", "")[:22], ch.get("last_id"), -1, -999, "ERR " + str(e)[:60]))
    print("%-16s %-24s %8s %8s %6s %s" % ("key", "title", "last_id", "latest", "gap", "last_run"))
    for r in sorted(rows, key=lambda x: -x[4]):
        print("%-16s %-24s %8s %8s %6s %s" % r)
    await cli.disconnect()


asyncio.run(main())
