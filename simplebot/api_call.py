#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给鲸鱼娘调用的小客户端：把链接交给正在跑的搬运 bot。"""
import json
import sys

import requests

API = "http://127.0.0.1:47395"
HEADERS = {"X-Move-Token": "whale-local-7f3a9c"}


def main():
    if len(sys.argv) < 3:
        print("用法：api_call.py clone|save <链接>")
        return 2
    action, link = sys.argv[1], sys.argv[2]
    if action not in ("clone", "save"):
        print("未知动作：%s" % action)
        return 2
    try:
        r = requests.post(
            "%s/%s" % (API, action),
            json={"link": link},
            headers=HEADERS,
            proxies={"http": None, "https": None},
            timeout=1900,
        )
        data = r.json()
    except Exception as e:
        print("❌ 本机搬运服务没连上：%s" % e)
        return 1
    if data.get("ok"):
        print(data.get("text") or "✅ 完成")
        return 0
    print("❌ %s" % (data.get("error") or "未知错误"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
