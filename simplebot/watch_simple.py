#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Keep simplebot alive: restart it with bounded exponential backoff.

This is a code-only supervisor. It is NOT started automatically by the fix;
run `launch_simple.py --watch` (or this file) when a restart is acceptable.

It never kills a running bot. If the port is open but /health is not ready, it
waits (startup window) instead of starting a second instance; bot.py's own
lock on 47394 also prevents duplicates.
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
BOT = BASE / "bot.py"
PID = BASE / "bot.pid"
LOG = BASE / "watch_simple.log"
OUT = BASE / "simplebot.out.log"
HEALTH = "http://127.0.0.1:47395/health"
LOCK_PORT = 47396
FLAGS = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW

# pythonw / no-console: keep print() alive by pointing stdout at the out log.
if sys.stdout is None:
    sys.stdout = open(str(OUT), "a", encoding="utf-8", buffering=1)
if sys.stderr is None:
    sys.stderr = sys.stdout


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def take_supervisor_lock():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        return None


def port_open(port=47395, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def health(timeout=2.0):
    try:
        r = requests.get(HEALTH, timeout=timeout,
                         proxies={"http": None, "https": None})
        if r.status_code != 200:
            return False, "HTTP %s" % r.status_code
        data = r.json()
        if data.get("ok") is not True:
            return False, "ok=false"
        if data.get("ready") is False:
            return False, "ready=false"
        return True, data
    except Exception as e:
        return False, repr(e)


def spawn():
    env = os.environ.copy()
    for k in list(env):
        if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            env.pop(k, None)
    out = open(OUT, "ab", buffering=0)
    p = subprocess.Popen(
        [sys.executable, str(BOT)],
        cwd=str(BASE),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        creationflags=FLAGS,
    )
    out.close()
    PID.write_text(str(p.pid), encoding="utf-8")
    log("started bot pid=%s" % p.pid)
    return p


def main():
    lock = take_supervisor_lock()
    if lock is None:
        log("另一个 supervisor 已在跑，退出")
        return 0
    log("supervisor start")
    backoff = 1
    last_state = None
    not_ready_since = None
    while True:
        ok, detail = health()
        if ok:
            backoff = 1
            not_ready_since = None
            if last_state != "up":
                pid = detail.get("pid") if isinstance(detail, dict) else "?"
                log("bot healthy pid=%s" % pid)
                last_state = "up"
            time.sleep(5)
            continue
        last_state = "down"
        if port_open():
            # API is up but still starting (POST would return 503). Give it time.
            if not_ready_since is None:
                not_ready_since = time.time()
                log("port 47395 open but health not ready: %s" % detail)
            elif time.time() - not_ready_since > 300:
                log("still not ready after %.0fs: %s" % (time.time() - not_ready_since, detail))
                not_ready_since = time.time()  # log every 5 min, do not kill
            time.sleep(5)
            continue
        not_ready_since = None
        p = spawn()
        started = time.time()
        code = p.wait()
        ran = time.time() - started
        log("bot exited code=%s after %.0fs" % (code, ran))
        if ran > 60:
            backoff = 1
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
