"""从本机套接字表确认服务实例；只对选定端口和同一进程的网页端口做 HTTP 校验。"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import re
import urllib.error

try:
    import psutil
except ImportError:
    psutil = None

LOCAL = "127.0.0.1"
ANY = "0.0.0.0"


def url(port: int) -> str:
    return f"http://{LOCAL}:{port}"


@dataclass(frozen=True)
class Listener:
    port: int
    host: str
    pid: int
    created: float
    peers: tuple = ()

    @property
    def instance(self):
        return f"{self.port}:{self.pid}:{self.created}"

    def belongs_to(self, pid):
        if self.pid == pid:
            return True
        try:
            return any(p.pid == pid for p in psutil.Process(self.pid).parents())
        except (OSError, psutil.Error):
            return False


def lookup(port: int) -> Listener | None:
    if not psutil:
        return None
    try:
        rows = [c for c in psutil.net_connections("tcp4") if c.status == psutil.CONN_LISTEN
                and c.laddr.ip in (LOCAL, ANY) and c.pid]
        matches = [c for c in rows if c.laddr.port == port]
        if len(matches) != 1:
            return None
        row = matches[0]
        peers = tuple((c.laddr.port, c.laddr.ip) for c in rows if c.pid == row.pid and c != row)
        return Listener(port, row.laddr.ip, row.pid, psutil.Process(row.pid).create_time(), peers)
    except (OSError, psutil.Error):
        return None


def unavailable(note: str) -> dict:
    return {"available": False, "url": "", "note": note}


def page_matches(html: bytes, api_port: int, split: bool) -> bool:
    if not re.search(rb"<title>\s*Basalt(?:-Ada)?\s*</title>", html, re.I):
        return False
    if b"web/" not in html:
        return False
    # 分端口时页面在首个脚本里注入 API 地址；从不把响应里的 URL 用作访问目标。
    origin = re.search(rb'window\.BT_API_ORIGIN\s*=[^\n;]*":(\d+)/"', html)
    return bool(origin and origin[1] == str(api_port).encode()) if split else not origin


def panel(listener, options, opener, health) -> dict:
    if options and options["mode"] == "off":
        return unavailable("已关闭网页控制台（--no-ui），API 独立可用")
    if not listener:
        return unavailable("无法确认本机监听进程，未提供网页入口")
    candidates = [(listener.port, listener.host)]
    if options and options["mode"] == "split":
        candidates = [pair for pair in listener.peers if pair[0] == options["port"]]
    elif options is None and len(listener.peers) == 1:
        candidates.extend(listener.peers)
    for port, host in candidates:
        split = port != listener.port
        if split and not health(port):
            continue
        try:
            with opener.open(url(port) + "/", timeout=.8) as response:
                if response.status != 200 or response.headers.get_content_type() != "text/html":
                    continue
                if not page_matches(response.read(16384), listener.port, split):
                    continue
        except urllib.error.HTTPError as exc:
            exc.close()
            continue
        except (OSError, http.client.HTTPException):
            continue
        return {"available": True, "url": url(port) + "/", "port": port, "host": host,
                "note": "独立端口" if split else "与 API 共用端口"}
    return unavailable("网页控制台已关闭或无法确认，API 可单独使用")
