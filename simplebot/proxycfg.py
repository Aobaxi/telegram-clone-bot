"""本机代理端口的唯一来源。

Clash Verge 升级或改设置后端口会从 7890 变成 7897 之类，脚本里写死就会
出现 "Connection to Telegram failed 5 time(s)"。所有脚本都从这里拿端口。
"""
import os
import socket

_CANDIDATES = (7897, 7890, 7891, 10808, 1080, 2080, 8889)


def detect_port() -> int:
    env = (os.getenv("SIMPLE_PROXY_PORT") or "").strip()
    if env.isdigit():
        return int(env)
    for port in _CANDIDATES:
        with socket.socket() as s:
            s.settimeout(0.2)
            try:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return port
            except OSError:
                continue
    return 7897


PORT = detect_port()


def tcp():
    """Telethon 的 proxy= 参数格式。"""
    return ("http", "127.0.0.1", PORT, True, None, None)


def tcp_dict():
    """Telethon 的 proxy= 参数格式（dict 版）。"""
    return {"proxy_type": "http", "addr": "127.0.0.1", "port": PORT, "rdns": True}


def urls():
    """requests / aiohttp 用的代理映射。"""
    u = f"http://127.0.0.1:{PORT}"
    return {"http": u, "https": u}
