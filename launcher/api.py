"""Basalt 启动器：本地 HTTP API 与静态页面。"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import engine as eng
from . import engines as engm
from . import engine_runtime, fixers
from . import window as winmod
from . import __version__ as LAUNCHER_VERSION
from . import hub
from . import listeners
from . import models as mod
from . import model_idle, model_tools
from . import net
from . import probe
from . import planner, planning
from . import launch_config
from . import gpu_policy
from . import profiles
from . import recommend
from . import pyenv
from . import releases
from . import settings as cfg
from . import activity, service, telemetry
from . import workbench_api
from .timings import request_timings, response_timings
from . import auth as login
from . import autostart

HEARTBEAT = {"t": time.time(), "seen": False}
QUIT = threading.Event()
_MACHINE_CACHE = {"t": 0.0, "data": None}
_MODEL_CACHE: dict = {}
_SERVER: ThreadingHTTPServer | None = None
_STOP_PATH = "/api/engine/stop"

def public_settings(settings: dict, *, gpus=None) -> dict:
    """给前端看的设置：口令散列这类东西不下发。"""
    out = profiles.select(settings or {})
    path = out.get("last_model")
    if gpus is None and _MACHINE_CACHE["data"]:
        gpus = _MACHINE_CACHE["data"].get("gpus")
    out["tensor_status"] = gpu_policy.tensor_status(out, path)
    report = launch_config.review(out, path, gpus=gpus) if path else {}
    out["gpu_error"] = report.get("gpu_error", "")
    out["gpu_errors"] = out.get("_gpu_errors", {})
    for key in out["gpu_errors"]:
        out[key] = None
    out["preview"] = report.pop("preview", None)
    out["profile_review"] = report
    out = {k: v for k, v in out.items() if not k.startswith("_") and k not in ("model_profiles", "deployed_models")}
    try:
        if report.get("port_unresolved"):
            raise ValueError("部署端口未确认")
        out["next_panel"] = profiles.panel_options(out, _SERVER.server_address[1] if _SERVER else None)
    except ValueError as exc:
        out["next_panel"] = {"mode": "invalid", "error": str(exc)}
    out.pop("auth_pass", None)
    out["password_set"] = login.password_is_set((settings or {}).get("auth_pass") or "")
    return out


def _commit_engine_switch(expected: str, target: str) -> tuple[dict | None, str]:
    # 探测和列表扫描都在锁外。与启停互斥，持设置锁重新读取并只改引擎目录。
    with eng.manager.lifecycle, cfg.LOCK:
        current = cfg.read_stored()
        if current.get("engine_dir", "") != expected:
            return None, "当前引擎已改变，请刷新后再切换"
        if eng.manager.running():
            return None, "引擎正在运行，请先停止再切换"
        previous = cfg.resolve_engine_dir(current)
        selected = cfg.resolve_engine_dir({"engine_dir": target})
        if engm.installing() or engine_runtime.busy(previous) or engine_runtime.busy(selected):
            return None, "引擎正在安装或准备运行环境，请稍后再切换"
        if not (selected / "bin/basalt.exe").is_file():
            return None, "目标引擎已改变，请重新检测"
        if (previous / "bin" / "basalt.exe").is_file():
            engm.register(previous, "local")
        return cfg.save_engine_dir(current, target), ""


def _stored_settings(fallback: dict | None = None) -> dict:
    """在设置锁内读取待增量修改的原始配置，失败时拒绝覆盖现有文件。"""
    if os.path.lexists(cfg.SETTINGS_FILE):
        return cfg.read_stored()
    source = fallback or {}
    return {key: value for key, value in source.items() if key in cfg.DEFAULTS}


def _settings_view(stored: dict) -> dict:
    """把原始配置转换成响应和业务逻辑使用的有效设置，不触发二次写盘。"""
    return cfg._load(stored=stored)


def _write_incremental_settings(stored: dict, values: dict) -> dict:
    """保留未知扩展字段，只把已知设置字段增量写回并返回有效视图。"""
    updated = dict(stored)
    updated.update({key: value for key, value in values.items() if key in cfg.DEFAULTS})
    cfg._write_json(cfg.SETTINGS_FILE, updated)
    return _settings_view(updated)


def display_meta(settings: dict, state: dict) -> dict:
    """服务在线时只展示该服务对应的模型和启动快照。"""
    path = state["model_path"] if state["running"] else settings.get("last_model", "")
    current = profiles.select(settings, path, deployed=state["external"])
    meta = dict(model_meta(current))
    if state["external"]:
        caps = state.get("capabilities") or {}
        # 同名部署只能作上下文参考。下一次启动的 KV 和视觉开关不能证明在线服务的能力。
        deployed = settings.get("_local", {}).get(profiles.identity(path), {}) if path else {}
        meta.update(alias=state.get("target_model") or state["model"],
                    max_context=state.get("reported_context") or deployed.get("values", {}).get("max_context"),
                    kv=state.get("reported_kv"), vision=caps.get("vision_enabled"))
        return meta
    if not path:
        return meta
    active = state.get("active_config")
    pending = active or launch_config.review(current, path)["preview"]
    params = pending["models"][0] if pending else {}
    meta.update(alias=state["model"] or params.get("alias", current["alias"]),
                max_context=state.get("reported_context") or params.get("max-context"),
                kv=state.get("reported_kv") or params.get("kv"), vision=params.get("vision", "off"))
    return meta


def request_target(query: dict) -> dict:
    """按页面、按实例选择；不改变启动配置或其他客户端的请求目标。"""
    name = service.model_id(query.get("target", [""])[0])
    instance = query.get("instance", [""])[0]
    return {"target": name, "target_instance": instance} if name and instance else {}


def same_secret(given: str, expected: str) -> bool:
    """定长比较；按 UTF-8 字节比，避免 secret 里出现非 ASCII 时 compare_digest 抛 TypeError。"""
    try:
        return secrets.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
    except Exception:      # noqa: BLE001
        return False


DIALOG_SCRIPT = r"""
import json, sys, tkinter as tk
from tkinter import filedialog
mode = sys.argv[1]
root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)
if mode == 'dir':
    p = filedialog.askdirectory(parent=root, title='选择文件夹')
elif mode == 'zip':
    p = filedialog.askopenfilename(
        parent=root, title='选择引擎安装包',
        filetypes=[('Zip 压缩包', '*.zip'), ('所有文件', '*.*')])
else:
    p = filedialog.askopenfilename(
        parent=root, title='选择 Basalt 模型文件',
        filetypes=[('Basalt 模型', '*.basalt'), ('所有文件', '*.*')])
root.destroy()
print(json.dumps({'path': p or ''}))
"""


def machine_info() -> dict:
    now = time.time()
    if _MACHINE_CACHE["data"] and now - _MACHINE_CACHE["t"] < 3.0:
        return _MACHINE_CACHE["data"]
    mem = probe.memory_info()
    data = {
        "cpu": probe.cpu_name(),
        "cores": os.cpu_count(),
        "ram_total": mem["total"],
        "ram_available": mem["available"],
        "gpus": probe.gpu_list(),
    }
    data["gpu_view"] = gpu_policy.device_view(data["gpus"])
    _MACHINE_CACHE.update({"t": now, "data": data})
    return data


def model_meta(settings: dict) -> dict:
    """当前模型的体积/格式（按 路径+mtime 缓存，避免每次轮询都读文件）。"""
    path = settings.get("last_model") or ""
    if not path:
        return {"path": "", "exists": False, "size": 0, "version": None, "valid": False, "name": ""}
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {"path": path, "exists": False, "size": 0, "version": None, "valid": False, "name": Path(path).name}
    key = f"{path}|{mtime}"
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    info = mod.file_info(Path(path))
    data = {
        "path": path,
        "name": info.get("name") or Path(path).stem,
        "exists": True,
        "size": info.get("size", 0),
        "version": info.get("version"),
        "valid": info.get("valid", False),
        "error": info.get("error", ""),
    }
    if len(_MODEL_CACHE) > 16:
        _MODEL_CACHE.clear()
    _MODEL_CACHE[key] = data
    return data


POWERSHELL_DIALOG = r"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$mode = $env:BASALT_PICK_MODE
if ($mode -eq 'dir') {
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = 'Select folder'
    $kind = 'dir'
} else {
    $d = New-Object System.Windows.Forms.OpenFileDialog
    if ($mode -eq 'zip') {
        $d.Title = 'Select engine package'
        $d.Filter = 'Zip archive (*.zip)|*.zip|All files (*.*)|*.*'
    } else {
        $d.Title = 'Select Basalt model'
        $d.Filter = 'Basalt model (*.basalt)|*.basalt|All files (*.*)|*.*'
    }
    $kind = 'file'
}
if ($env:BASALT_PICK_TEST -eq '1') {
    Write-Output ("KIND=" + $kind)
    if ($kind -eq 'file') { Write-Output ("FILTER=" + $d.Filter); Write-Output ("TITLE=" + $d.Title) }
    exit
}
if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
    if ($d.FileName) { Write-Output $d.FileName } elseif ($d.SelectedPath) { Write-Output $d.SelectedPath }
}
"""


def _pick_with_powershell(mode: str) -> str:
    """exe 形态下用系统 PowerShell 弹 WinForms 对话框，不依赖 tkinter。"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", POWERSHELL_DIALOG],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
            env={**os.environ, "BASALT_PICK_MODE": mode},
        )
    except Exception:      # noqa: BLE001
        return ""
    return (proc.stdout or "").strip().splitlines()[-1].strip() if proc.stdout else ""


def pick_path(mode: str) -> str:
    if getattr(sys, "frozen", False):
        return _pick_with_powershell(mode)
    try:
        proc = subprocess.run([sys.executable, "-c", DIALOG_SCRIPT, mode],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except Exception:      # noqa: BLE001
        return ""
    for line in (proc.stdout or "").strip().splitlines()[::-1]:
        try:
            return json.loads(line).get("path", "")
        except json.JSONDecodeError:
            continue
    return ""


class Handler(BaseHTTPRequestHandler):
    server_version = "BasaltLauncher/1.0"
    protocol_version = "HTTP/1.1"

    # ---------- 工具 ----------
    def handle_one_request(self) -> None:
        """浏览器关掉 keep-alive 连接时别打印整段 traceback。"""
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def _json(self, payload, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, message: str, code: int = 400) -> None:
        self._json({"ok": False, "error": message}, code)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:      # noqa: BLE001
            return {}

    # ---------- 局域网访问控制 ----------
    def _remote(self) -> bool:
        address = getattr(self, "client_address", ("127.0.0.1", 0))
        return address[0] not in ("127.0.0.1", "::1")

    # 登录页自己能用的资源；其余一律要过闸门
    PUBLIC_PAGES = (
        "/login", "/login.html", "/login.js", "/style.css", "/i18n.js",
        "/logo.svg", "/icon.ico", "/icon-256.png", "/icon-512.png", "/favicon.ico",
    )

    def _redirect(self, location: str, session: str = "", hours: float = 24) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        if session:
            self.send_header(
                "Set-Cookie",
                f"{login.SESSION_COOKIE}={session}; Path={self._prefix or '/'}; "
                f"HttpOnly; SameSite=Lax; Max-Age={int(hours * 3600)}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _gate_page(self, path: str, query: dict) -> bool:
        """返回 True 表示已经处理（发了重定向），调用方直接 return。"""
        if path in self.PUBLIC_PAGES or path.startswith("/i18n/"):
            return False
        current = cfg.load()
        if not self._remote() or not current.get("web_lan"):
            return False                     # 本机 / 没开局域网
        if login.session_valid(self._session_token()):
            return False                     # 已有会话

        expected = (current.get("web_token") or "").strip()
        token = (query.get("token") or [""])[0].strip()
        if token and expected and same_secret(token, expected):
            # 老链接：验过就给会话，并把地址栏里的 token 抹掉
            hours = float(current.get("session_hours") or 24)
            self._redirect(self._url(path), login.new_session(hours), hours)
            return True

        self._redirect(self._url("/login") + "?next=" + urllib.parse.quote(self._url(path)))
        return True

    def _code_prefix(self) -> str:
        current = cfg.load()
        code = (current.get("web_token") or "").strip()
        if not code or not current.get("web_lan"):
            return ""
        return "/" + code

    def _resolve_path(self, raw: str) -> tuple[str | None, str]:
        """把 /<code>/xxx 剥成 /xxx；远端拿不到正确前缀就返回 (None, "")。"""
        prefix = self._code_prefix()
        if not prefix:
            return raw, ""
        if raw == prefix or raw.startswith(prefix + "/"):
            rest = raw[len(prefix):] or "/"
            return rest, prefix
        if not self._remote():
            return raw, ""          # 本机也能用/不用前缀
        return None, ""

    def _url(self, rest: str) -> str:
        rest = rest if rest.startswith("/") else "/" + rest
        prefix = getattr(self, "_prefix", "") or ""
        return prefix + rest if prefix else rest

    def _cookies(self) -> dict:
        raw = self.headers.get("Cookie") or ""
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                out[key.strip()] = urllib.parse.unquote(value.strip())
        return out

    def _session_token(self) -> str:
        token = self.headers.get("X-Basalt-Session") or ""
        if not token:
            token = self._cookies().get(login.SESSION_COOKIE, "")
        return token.strip()

    def _authorized(self) -> bool:
        """本机免登录；远端只看会话 cookie。"""
        current = cfg.load()
        if not self._remote():
            return True
        if not current.get("web_lan"):
            return True
        return login.session_valid(self._session_token())

    def _require_auth(self, code: int = 401) -> bool:
        if self._authorized():
            return True
        self._json({"ok": False, "auth_required": True, "error": "需要登录"}, code)
        return False

    def _static(self, rel: str) -> None:
        rel = rel.lstrip("/")
        if not rel:
            rel = "index.html"
        elif rel in ("login", "login/"):
            rel = "login.html"
        try:
            target = (cfg.WEB_DIR / rel).resolve()
            inside = target.is_relative_to(cfg.WEB_DIR.resolve())
        except OSError:
            self.send_error(404, "not found")
            return
        if not inside or not target.is_file():
            self.send_error(404, "not found")
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):        # 静音，避免刷屏
        pass

    # ---------- GET ----------
    def do_GET(self):        # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path, self._prefix = self._resolve_path(parsed.path)
        if path is None:
            self.send_error(404, "not found")      # 不知道访问码的人：这里什么都没有
            return
        query = urllib.parse.parse_qs(parsed.query)
        settings = cfg.load()

        if path == "/api/session":
            current = cfg.load()
            authed = not self._remote() or not current.get("web_lan") or login.session_valid(self._session_token()) or self._authorized()
            self._json({
                "ok": True,
                "local": not self._remote(),
                "lan": bool(current.get("web_lan")),
                "authenticated": bool(authed),
                "user": current.get("auth_user") or "admin",
                "sessions": login.session_count(),
                "locale": current.get("locale") or "auto",
                "launcher_version": LAUNCHER_VERSION,
            })
            return

        if path.startswith("/api/"):
            if not self._require_auth():
                return
        else:
            if path in ("/login", "/login.html") and self._remote() \
                    and cfg.load().get("web_lan") and login.session_valid(self._session_token()):
                self._redirect(self._url("/"))
                return
            # 登录页带着过期的 next（旧访问码/旧页面）时，登录后会跳到 404；
            # 这里直接把它丢掉，重定向到干净的登录页。
            if path in ("/login", "/login.html") and self._remote() and self._prefix:
                nxt = (query.get("next") or [""])[0]
                if nxt and not (nxt == self._prefix or nxt.startswith(self._prefix + "/")):
                    self._redirect(self._url("/login"))
                    return
            if self._gate_page(path, query):
                return

        if path == "/api/state":
            status = eng.manager.status(settings, **request_target(query))
            active = engm.active_engine(settings)
            python = {} if engine_runtime.busy(cfg.resolve_engine_dir(settings)) else pyenv.resolve(settings=settings)
            update = engm.cached_update(settings)
            host, port = self.server.server_address
            self._json({
                "ok": True,
                "engine": status,
                "machine": machine_info(),
                "settings": public_settings(settings),
                "engine_version": active.get("version", ""),
                "engine_variant": active.get("source") if active.get("source") in releases.REPOS else "unknown",
                "update_checked_ts": update.get("checked_ts", 0),
                "engine_update_available": engm.update_badge(settings, update),
                "model_meta": display_meta(settings, status),
                "python_env": {
                    k: python.get(k)
                    for k in ("path", "source", "version", "deps_ok", "missing")
                },
                "autostart": {"enabled": autostart.enabled(), "command": autostart.current()},
                "web": {
                    "workbenches_local": workbench_api.available(self),
                    "model_idle": (model_idle.controller.view() if getattr(self, "headers", None)
                                   and activity.local_view(self) else None),
                    "host": host, "url": f"http://127.0.0.1:{port}/",
                    "lan": host == "0.0.0.0",
                    "token": str(settings.get("web_token") or ""),
                    "port": port,
                    "urls": net.lan_urls(port, str(settings.get("web_token") or "")) if host == "0.0.0.0" else [],
                    "remote": self._remote(),
                },
                "launcher_version": LAUNCHER_VERSION,
                "data_dir": str(cfg.DATA_DIR),
                "version": LAUNCHER_VERSION,
            })
            return
        if path == "/api/models":
            rows = mod.scan(settings)
            for row in rows:
                row["alias"] = profiles.select(settings, row["path"])["alias"]
            self._json({"ok": True, "models": rows,
                        "settings": public_settings(settings)})
            return
        if path == "/api/window":
            ok, info = winmod.native_available()
            self._json({"ok": True, "available": ok, "webview2": info,
                        "mode": str((settings or {}).get("window_mode") or "webview")})
            return
        if path == "/api/fix/status":
            self._json({"ok": True, **fixers.status()})
            return
        if path == "/api/engines":
            rows = engm.scan(settings)
            self._json({
                "ok": True,
                "runtime_local": activity.local_view(self),
                "root": str(engm.repo_root(settings)),
                "mirrors": engm.MIRRORS,
                "engines": rows,
                "active": engm.active_engine(settings),
                "update": engm.update_view(settings, rows),
                "download": engm.download_status(),
                "hidden": len(engm._load_registry()["hidden"]),
            })
            return
        if path == "/api/engines/check":
            force = (query.get("force") or ["0"])[0] in ("1", "true")
            self._json({"ok": True, "update": engm.check_update(settings, force=force)})
            return
        if path == "/api/engines/download/status":
            self._json({"ok": True, "download": engm.download_status()})
            return
        if workbench_api.matches(path):
            return workbench_api.handle(self, path)
        if path == "/api/model-presets":
            return model_tools.handle(self, path, machine_info)
        if path == "/api/activity":
            if not activity.local_view(self):
                self._json({"ok": False, "reason": "local"}, 403)
                return
            self._json(activity.snapshot(settings, query))
            return
        if path == "/api/logs":
            try:
                after = max(0, int(query.get("after", ["0"])[0]))
            except ValueError:
                return self._err("日志游标无效")
            instance = query.get("instance", [""])[0]
            external = not self._remote() and query.get("external") == ["1"]
            self._json({"ok": True, **eng.manager.console(settings, after, instance, external=external)})
            return
        if path == "/api/detect":
            model = query.get("model", [""])[0] or settings.get("last_model", "")
            if not model:
                rows = [r for r in mod.scan(settings) if r.get("exists")]
                model = rows[0]["path"] if rows else ""
            selected = profiles.select(settings, model)
            if _SERVER:
                host, selected["ui_port"] = _SERVER.server_address
                selected["web_lan"] = host == "0.0.0.0"
            self._json({"ok": True, **probe.detect(selected, model)})
            return
        if path == "/api/settings":
            self._json({"ok": True, "settings": public_settings(settings)})
            return
        if path == "/api/net":
            self._json({"ok": True, "ips": cfg.local_ipv4()})
            return
        if path == "/api/hw":
            hw = telemetry.snapshot()
            self._json({"ok": True, **hw, "gpu_view": gpu_policy.device_view(hw["gpus"])})
            return
        if path == "/api/hot-models":
            token = str(settings.get("modelscope_token") or "")
            source = str(settings.get("model_source") or "huggingface")
            force = (query.get("refresh") or ["0"])[0] in ("1", "true")
            result = hub.hot_models(token, source=source, force=force)
            self._json({"ok": True, **result, "token_set": bool(token), "requested": source})
            return
        if path == "/api/plan":
            model = (query.get("model") or [settings.get("last_model") or ""])[0]
            if not model:
                self._json({"ok": False, "error": "还没有选模型"})
                return
            overrides = {}
            for key in ("ctx", "kv", "max_running", "vram_reserve_mib", "ram_reserve_mib",
                        "resident_budget_gib", "expert_cache", "kv_resident",
                        "gpu", "gpu_mode", "gpu_share", "peer_reserve_mib"):
                value = query.get(key, [None])[0]
                if value not in (None, ""):
                    overrides[key] = value
            self._json({"ok": True, "plan": planner.plan(profiles.select(settings, model), model, overrides)})
            return
        if path == "/api/recommend":
            model = (query.get("model") or [settings.get("last_model") or ""])[0]
            if not model:
                self._json({"ok": True, "preset": None})
                return
            hw = telemetry.snapshot()
            gpus = hw.get("gpus") or []
            selected = profiles.select(settings, model)
            spec = (query.get("gpu") or [selected.get("gpu", "0")])[0]
            try:
                chosen = gpu_policy.select(gpus, spec)
            except gpu_policy.GpuError as exc:
                return self._err(str(exc))
            if len(chosen) > 1:
                self._json({"ok": True, "preset": None, "reason": "多卡推荐尚未确认，保留当前设备和并行策略"})
                return
            if gpu_policy.free_mib(chosen[0]) is None:
                self._json({"ok": True, "preset": None, "reason": gpu_policy.VRAM_UNKNOWN})
                return
            per_gpu_gib = [g["vram_total_mib"] / 1024 for g in chosen]
            gpu_ids = [g["logical"] for g in chosen]
            mem = hw.get("memory") or {}
            ram_gib = mem.get("total", 0) / 1024 ** 3
            ram_avail_gib = mem.get("available", 0) / 1024 ** 3
            info = mod.file_info(Path(model)) if Path(model).exists() else {}
            name = info.get("name") or Path(model).stem
            preset = recommend.suggest(name, per_gpu_gib[0], ram_gib, ram_avail_gib)
            self._json({"ok": True, "preset": preset,
                        "hw": {"vram_gib": round(sum(per_gpu_gib), 1),
                               "vram_per_gpu_gib": [round(v, 1) for v in per_gpu_gib],
                               "gpu_count": len(chosen), "gpu_ids": gpu_ids,
                               "ram_gib": round(ram_gib, 1),
                               "ram_avail_gib": round(ram_avail_gib, 1)}})
            return

        if path == "/api/scan-paths":
            self._json({"ok": True, "paths": probe.scan_paths(settings)})
            return
        if path == "/api/engine-stats":
            state = eng.manager.status(settings, fresh=True, **request_target(query))
            data = {}
            if state["online"] and state["loaded"] and not state["loading"]:
                key = eng.manager.api_key if state["owned"] else str(settings.get("api_key") or "")
                data = telemetry.engine_metrics(listeners.url(state["port"]), key, state)
            data.update(ok=True, running=state["online"], loaded=state["loaded"],
                        instance=state["instance"], model=state["model"], port=state["port"])
            # experts_map 里的 recent 是直方图，界面用不到，省点带宽
            emap = data.get("experts_map") or {}
            if emap.pop("recent", None) is not None:
                data["experts_map"] = emap
            self._json({"ok": True, **data})
            return
        if path == "/api/data-dir":
            self._json({"ok": True, "path": str(cfg.DATA_DIR)})
            return

        if path.startswith("/api/"):
            self.send_error(404, "unknown api")
            return
        self._static(path)

    # ---------- POST ----------
    def do_POST(self):       # noqa: N802
        raw = urllib.parse.urlparse(self.path).path
        # 路径可能带前缀；解析前缀要读设置，读取请求体也可能等待。
        # 停止目标必须在任何可能重读设置的鉴权/前缀解析前捕获，避免请求期间
        # 切换实例后把新的进程误当成原请求目标。
        stop_target = eng.manager.stop_target() if raw.endswith(_STOP_PATH) else None
        path, self._prefix = self._resolve_path(raw)
        if path is None:
            self.send_error(404, "not found")
            return
        if path.startswith("/api/") and path not in ("/api/login", "/api/logout"):
            # POST 未授权时必须在读取请求体前结束连接，避免把遗留 body 当成下一条请求。
            if not self._require_auth(code=403):
                self.close_connection = True
                return
        if workbench_api.matches(path):
            return workbench_api.handle(self, path, post=True)
        if path in ("/api/engine/start", "/api/engine/restart") and workbench_api.local_json(self, path):
            body = workbench_api.read_object(self, limit=256 * 1024)  # 启动请求还可能包含转义后的长模型路径
            if body is not None:
                return self._post(path, body, local_start=True)
            return
        if path.startswith(("/api/model-idle/", "/api/model-presets/")):
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch("[0-9]{1,6}", length) or int(length) > 96 * 1024:
                self.close_connection = True
                return self._err("请求内容无效", 413)
            return model_tools.handle(self, path, machine_info, self._body())
        body = self._body()
        if path == _STOP_PATH:
            return self._post(path, body, stop_target=stop_target)
        if path in ("/api/settings", "/api/settings/key"):
            with cfg.LOCK:
                return self._post(path, body)
        return self._post(path, body)

    def _post(self, path: str, body: dict, *, stop_target: eng.StopTarget | None = None, local_start=False):
        if path.startswith("/api/planning/"):
            return planning.handle_post(self, path, body)
        if path == _STOP_PATH and stop_target is None:
            stop_target = eng.manager.stop_target()
        settings = cfg.load()

        if path == "/api/fix/run":
            target = str(body.get("target") or "").strip()
            if target not in ("runtime", "cuda", "cublas", "python"):
                return self._err("未知的修复项")
            if not activity.local_view(self):
                return self._err("请在本机启动器中准备运行环境", 403)
            with eng.manager.lifecycle, cfg.LOCK:
                folder = cfg.resolve_engine_dir(cfg.load()).resolve()
                if (folder != cfg.resolve_engine_dir(settings).resolve() or
                        (target == "runtime" and str(folder) != body.get("engine_dir"))):
                    return self._err("当前引擎已改变，请刷新后再准备运行环境", 409)
                if engm.installing():
                    return self._err("正在安装引擎，请稍后重试", 409)
                if eng.manager.running():
                    return self._err("当前引擎正在运行，请先停止再准备环境", 409)
                settings = dict(settings, engine_dir=str(folder))
                job = str(time.monotonic_ns())
                ok, message = fixers.start(target, settings, job=job)
            self._json({"ok": ok, "job": job, "message": message, "error": "" if ok else message},
                       200 if ok else 409)
            return

        if path == "/api/login":
            current = cfg.load()
            ip = self.client_address[0]
            max_fails = int(current.get("login_max_fails") or 5)
            lock_seconds = int(current.get("login_lock_minutes") or 30) * 60
            wait = login.locked_for(ip, max_fails, lock_seconds)
            if wait > 0:
                minutes = max(1, int(wait // 60) + (1 if wait % 60 else 0))
                self._json({"ok": False, "auth_required": True,
                            "error": f"失败次数达到上限，这个访问被锁定，约 {minutes} 分钟后自动解除"}, 429)
                return

            user = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            if body.get("token"):
                # 访问码是路径前缀，不是密码；对外不解释
                login.note_failure(ip, max_fails, lock_seconds)
                self._json({"ok": False, "auth_required": True, "error": "用户名或密码不对"}, 401)
                return

            ok = False
            message = "登录失败"
            if True:
                stored = current.get("auth_pass") or ""
                if not login.password_is_set(stored):
                    # 不暴露"还没设密码"这种信息，对外一律是同一句
                    login.note_failure(ip, max_fails, lock_seconds)
                    self._json({"ok": False, "auth_required": True, "error": "用户名或密码不对"}, 401)
                    return
                if not password:
                    self._json({"ok": False, "auth_required": True, "error": "请输入密码"}, 401)
                    return
                if not user.isascii() or not password.isascii():
                    self._json({"ok": False, "auth_required": True,
                                "error": "用户名或密码里混进了全角字符（中文输入法），请切换到英文再输入"}, 401)
                    return
                ok = bool(user) and user == (current.get("auth_user") or "admin") \
                    and login.verify_password(password, stored)
                message = "已登录" if ok else "用户名或密码不对"

            if not ok:
                wait = login.note_failure(ip, max_fails, lock_seconds)
                suffix = ("，失败次数达到上限，已锁定 "
                          f"{max(1, int(wait // 60) + (1 if wait % 60 else 0))} 分钟") if wait > 0 else ""
                self._json({"ok": False, "auth_required": True, "error": message + suffix}, 401)
                return

            login.clear_failures(ip)
            hours = float(current.get("session_hours") or 24)
            session = login.new_session(hours)
            payload = json.dumps({"ok": True, "message": message,
                                  "user": current.get("auth_user") or "admin"}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header(
                "Set-Cookie",
                f"{login.SESSION_COOKIE}={session}; Path={self._prefix or '/'}; "
                f"HttpOnly; SameSite=Lax; Max-Age={int(hours * 3600)}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/logout":
            token = self._session_token()
            if token:
                login.drop_session(token)
            payload = json.dumps({"ok": True, "message": "已退出登录"}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Set-Cookie",
                             f"{login.SESSION_COOKIE}=; Path={self._prefix or '/'}; "
                             "HttpOnly; SameSite=Lax; Max-Age=0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/heartbeat":
            HEARTBEAT["t"] = time.time()
            HEARTBEAT["seen"] = True
            self._json({"ok": True})
            return

        if path == "/api/web":
            enabled = bool(body.get("enabled"))
            token = str(body.get("token") or "").strip()
            if enabled and not token:
                token = secrets.token_hex(4)
            with cfg.LOCK:
                stored = _stored_settings(settings)
                stored["web_lan"] = enabled
                stored["web_token"] = token
                merged = _write_incremental_settings(stored, stored)
            notes = []
            port = _SERVER.server_address[1] if _SERVER else int(merged.get("ui_port") or 8799)
            if enabled:
                ok_fw, msg = net.allow_port(port)
                if not ok_fw:
                    notes.append(msg)
            ok_bind, bind_msg = rebind()
            if not ok_bind:
                notes.append(bind_msg)
            self._json({
                "ok": True,
                "message": "已应用" + ("；" + "；".join(notes) if notes else ""),
                "settings": public_settings(merged),
                "web": {
                    "lan": enabled,
                    "token": token,
                    "port": port,
                    "urls": net.lan_urls(port, token) if enabled else [],
                },
            })
            return

        if path == "/api/models/pick":
            mode = str(body.get("mode") or "file")
            picked = pick_path(mode)
            self._json({"ok": bool(picked), "path": picked,
                        "error": "" if picked else "没有选择文件"})
            return

        if path == "/api/models/import":
            target = str(body.get("path") or "").strip()
            if not target:
                self._json({"ok": False, "error": "没有指定 .basalt 文件"}, 400)
                return
            ok, message, entry = mod.import_path(target)
            self._json({"ok": ok, "message": message, "model": entry,
                        "error": "" if ok else message}, 200 if ok else 400)
            return

        if path == "/api/models/remove":
            entry_id = str(body.get("id") or "")
            ok, message = mod.remove(entry_id, delete_file=bool(body.get("delete_file")))
            self._json({"ok": ok, "message": message,
                        "error": "" if ok else message}, 200 if ok else 400)
            return

        if path == "/api/models/reveal":
            target = str(body.get("path") or "").strip()
            if target and Path(target).exists():
                subprocess.Popen(["explorer", "/select,", str(Path(target))])
                self._json({"ok": True})
                return
            self._json({"ok": False, "error": "文件不存在"}, 404)
            return

        if path == "/api/engines/check":
            force = bool(body.get("force"))
            self._json({"ok": True, "update": engm.check_update(settings, force=force)})
            return

        if path == "/api/engines/activate":
            target = str(body.get("path") or "").strip()
            if not target:
                self._json({"ok": False, "error": "没有指定引擎路径"}, 400)
                return
            ok, message = engm.activate(settings, target)
            if not ok:
                self._json({"ok": False, "error": message}, 400)
                return
            try:
                settings, conflict = _commit_engine_switch(settings["engine_dir"], target)
            except OSError:
                return self._err("无法读取或保存引擎设置，请检查配置文件和目录权限后重试", 500)
            if conflict:
                return self._err(conflict, 409)
            self._json({"ok": True, "message": f"已切换到引擎 v{message}",
                        "version": message, "settings": public_settings(settings),
                        "engines": engm.scan(settings)})
            return

        if path == "/api/engines/unhide":
            count = engm.clear_hidden()
            self._json({"ok": True, "message": f"已恢复 {count} 个被移除的引擎",
                        "engines": engm.scan(settings)})
            return

        if path == "/api/engines/remove":
            target = str(body.get("path") or "").strip()
            delete_files = bool(body.get("delete_files"))
            with eng.manager.lifecycle, cfg.LOCK:
                settings = cfg.load()
                if not target or Path(target).resolve() == cfg.resolve_engine_dir(settings).resolve():
                    return self._err("这是当前引擎，先切到别的版本再删除")
                if eng.manager.running():
                    return self._err("引擎正在运行，请先停止", 409)
                ok, message = engm.remove(settings, target, delete_files)
            self._json({"ok": ok, "message": message, "error": "" if ok else message,
                        "engines": engm.scan(settings)}, 200 if ok else 400)
            return

        if path == "/api/engines/import":
            zip_path = str(body.get("zip") or "").strip()
            ok, message, installed = engm.import_zip(settings, zip_path)
            self._json({"ok": ok, "message": message, "model": installed,
                        "error": "" if ok else message,
                        "engines": engm.scan(settings)}, 200 if ok else 400)
            return

        if path == "/api/engines/download":
            version = str(body.get("version") or "").strip()
            ok, message = engm.start_download(settings, version, prepare_runtime=activity.local_view(self))
            self._json({"ok": ok, "message": message, "error": "" if ok else message},
                       200 if ok else 409)
            return

        if path == "/api/engines/download/cancel":
            ok, message = engm.cancel_download()
            self._json({"ok": ok, "message": message, "error": "" if ok else message},
                       200 if ok else 409)
            return

        if path == "/api/engines/reveal":
            target = str(body.get("path") or "").strip()
            if target and Path(target).exists():
                subprocess.Popen(["explorer", "/select,", str(Path(target))])
                self._json({"ok": True})
                return
            self._json({"ok": False, "error": "目录不存在"}, 404)
            return

        if path in ("/api/engine/start", "/api/engine/restart"):
            target = str(body.get("path") or settings.get("last_model") or "")
            if not target or target != settings.get("last_model"):
                return self._err("所选模型已改变，请刷新后确认启动", 409)
            ui_port = self.server.server_address[1]
            if int(settings["port"]) == ui_port:
                return self._err("请先修改 API 端口，避免与启动器界面冲突")
            try:
                profiles.panel_options(profiles.select(settings, target), ui_port)
            except ValueError as exc:
                return self._err(str(exc))
            ok, message = workbench_api.auto_open.start(
                eng.manager, settings, target, local=local_start, quitting=QUIT, restart=path.endswith("/restart"),
                confirmed_revision=body.get("confirmed_revision"), instance=body.get("instance"))
            self._json({"ok": ok, "message": message,
                        "prepare_runtime": not ok and ("准备运行环境" in message or
                            engine_runtime.status(cfg.resolve_engine_dir(settings)) == "incomplete"),
                        "error": "" if ok else message}, 200 if ok else 400)
            return

        if path == _STOP_PATH:
            # 兼容旧页面；显式指定的实例只能进一步限制入口时的目标。
            if "instance" in body and (not body["instance"] or body["instance"] != stop_target.instance):
                result = eng.STOP_CONFLICT
            else:
                workbench_api.auto_open.cancel(stop_target)
                result = eng.manager.stop(settings, target=stop_target)
            ok, message = result
            code = 409 if result == eng.STOP_CONFLICT else (200 if ok else 400)
            self._json({"ok": ok, "message": message, "error": "" if ok else message}, code)
            return

        if path in ("/api/detect/test", "/api/chat"):
            if not service.model_id(body.get("model")) or not isinstance(body.get("instance"), str) or not body["instance"]:
                return self._err("请先确认服务实例和本次请求模型", 409)
            target = {"expected": body["model"], "instance": body["instance"],
                      "allow_load": body.get("allow_load") is True}

        if path == "/api/detect/test":
            result = eng.manager.test_request(settings, **target)
            self._json({"ok": bool(result.get("ok")), "result": result,
                        "error": result.get("error", "")})
            return

        if path == "/api/chat":
            messages = body.get("messages") or []
            if not messages:
                self._json({"ok": False, "error": "没有对话内容"}, 400)
                return
            try:
                max_tokens = int(body.get("max_tokens") or 2048)
            except (TypeError, ValueError):
                max_tokens = 2048
            try:
                temperature = float(body.get("temperature"))
            except (TypeError, ValueError):
                temperature = 1.0
            payload = {
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "stream": False,
            }
            effort = str(body.get("effort") or "").strip()
            if effort:
                payload["reasoning_effort"] = effort
            started = time.perf_counter()
            try:
                data = eng.manager.chat(settings, payload, 900, **target)
            except ValueError as exc:
                return self._err(str(exc), 409)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    self._json({"ok": False,
                                "error": "API Key 与运行中的引擎不一致：重启引擎后生效"}, 502)
                    return
                self._json({"ok": False, "error": f"引擎返回 {exc.code}：{str(exc)[:160]}"}, 502)
                return
            except Exception as exc:      # noqa: BLE001
                hint = "引擎没在运行（或端口不通）"
                text = str(exc)
                self._json({"ok": False, "error": f"{hint}：{text[:200]}"}, 502)
                return
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            # 对话页只接收正文。没有正文时保留计时和提示所需的状态，不转发推理文本。
            text = message.get("content")
            if not isinstance(text, str) or not text.strip():
                text = ""
            reasoning_only = not text and bool(message.get("reasoning_content") or message.get("reasoning"))
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            raw = response_timings(data)
            elapsed = time.perf_counter() - started
            timings = request_timings(raw, usage, response=data)
            timings["total_ms"] = round(elapsed * 1000)  # 包括等待；不能用两个引擎阶段的和代替
            finish = choice.get("finish_reason", "") or ""
            self._json({
                "ok": True,
                "text": text,
                "reasoning_only": reasoning_only,
                "finish": finish,
                "truncated": finish == "length",
                "seconds": round(elapsed, 2),
                "usage": usage,
                "timings": timings,
                "raw_timings": raw,
            })
            return

        if path == "/api/auth/unlock":
            current = cfg.load()
            max_fails = int(current.get("login_max_fails") or 5)
            lock_seconds = int(current.get("login_lock_minutes") or 30) * 60
            locked = login.locked_ips(max_fails, lock_seconds)
            login.clear_all_failures()
            message = (f"已解除 {len(locked)} 个访问的锁定：" + "、".join(locked[:5])
                       if locked else "当前没有被锁定的访问（失败计数也一并清零）")
            self._json({"ok": True, "message": message, "unlocked": len(locked)})
            return

        if path == "/api/settings":
            with cfg.LOCK:
                stored = _stored_settings(settings)
                settings = _settings_view(stored)
                incoming = body.get("settings") or {}
                if not isinstance(incoming, dict):
                    return self._err("设置格式错误")
                if "profile_for" in body and body["profile_for"] != settings.get("last_model"):
                    return self._err("所选模型已改变，请刷新后再保存", 409)
                if "profile_revision" in body and settings.get("last_model"):
                    current = public_settings(settings)["profile_review"]
                    if body["profile_revision"] != current["revision"]:
                        return self._err("部署或参数已变化，请刷新页面核对后重新编辑", 409)
                merged = dict(settings)
                internal = {"auth_pass", "model_profiles", "deployed_models", "port_manual", "port", "last_model"}
                merged.update({k: v for k, v in incoming.items()
                               if k in cfg.DEFAULTS and k not in internal and k not in profiles.FIELDS})
                try:
                    ui_port = _SERVER.server_address[1] if _SERVER else int(merged["ui_port"])
                    gpus = machine_info()["gpus"] if gpu_policy.FIELDS.intersection(incoming) else None
                    profiles.update(merged, incoming, ui_port, reset=body.get("reset_profile") is True, gpus=gpus)
                except (ValueError, TypeError) as exc:
                    return self._err(str(exc))
                new_password = str(body.get("password") or "")
                if new_password:
                    if not new_password.isascii():
                        self._json({"ok": False, "error": "密码里混进了全角字符（中文输入法），请切换到英文再输入"}, 400)
                        return
                    if len(new_password) < 8:
                        self._json({"ok": False, "error": "密码至少 8 位"}, 400)
                        return
                    if str(body.get("password_confirm") or "") != new_password:
                        self._json({"ok": False, "error": "两次输入的密码不一致，未修改"}, 400)
                        return
                    merged["auth_pass"] = login.hash_password(new_password)
                    login.drop_all_sessions()          # 改密码后旧会话全部失效
                    try:                               # 审计：万一被误改，日志里有时间戳和来源
                        _audit = cfg.DATA_DIR / "logs" / "launcher.log"
                        _audit.parent.mkdir(parents=True, exist_ok=True)
                        with _audit.open("a", encoding="utf-8") as fh:
                            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 登录密码被修改"
                                     f"（来源 {self.client_address[0]}，本机={not self._remote()}）\n")
                    except Exception:                  # noqa: BLE001
                        pass
                if merged.get("lan") and not (merged.get("api_key") or "").strip():
                    merged["api_key"] = os.urandom(12).hex()
                # 保留既有保存钩子的调用语义；最终文件仍由下面的增量写入恢复
                # 原始扩展字段，并且两次写入都在同一把设置锁内完成。
                merged = cfg.save(merged)
                merged = _write_incremental_settings(stored, merged)
            if "autostart" in incoming or "autostart_hidden" in incoming:
                ok, note = autostart.apply(merged)
            else:
                ok, note = autostart.enabled(), ""
            self._json({"ok": True, "settings": public_settings(merged), "autostart": ok,
                        "message": "设置已保存" + (f"；{note}" if note else "")})
            return

        if path == "/api/settings/key":
            with cfg.LOCK:
                stored = _stored_settings(settings)
                stored["api_key"] = os.urandom(12).hex()
                settings = _write_incremental_settings(stored, stored)
            self._json({"ok": True, "settings": public_settings(settings), "message": "已生成新的 API Key"})
            return

        if path == "/api/clipboard":
            # 只有本机界面能改宿主剪贴板；远端浏览器用客户端自己的 Clipboard API
            if self._remote():
                self._json({"ok": False, "error": "remote"})
                return
            text = str(body.get("text") or "")
            if not text:
                self._json({"ok": False, "error": "没有可复制的内容"}, 400)
                return
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", "$input | Set-Clipboard"],
                    input=text, text=True, encoding="utf-8", errors="replace",
                    capture_output=True, timeout=15, creationflags=0x08000000)
                ok = proc.returncode == 0
                err = (proc.stderr or "").strip()[:200]
            except Exception as exc:      # noqa: BLE001
                ok, err = False, str(exc)[:200]
            self._json({"ok": ok, "error": "" if ok else (err or "写入剪贴板失败")})
            return

        if path == "/api/shutdown":
            if self._remote():
                return self._err("仅本机可以关闭启动器", 403)
            workbench_api.auto_open.cancel(closing=True)
            self._json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
            return

        if path == "/api/launcher/quit":
            # Graceful exit request for the background owner instance.  The main
            # loop sees QUIT and runs its finally block, which stops the engine.
            if self._remote():
                self._json({"ok": False, "error": "仅本机可以退出启动器"}, 403)
                return
            workbench_api.auto_open.cancel(closing=True)
            self._json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.25), QUIT.set()), daemon=True).start()
            return

        self.send_error(404, "unknown api")


class LauncherServer(ThreadingHTTPServer):
    def server_bind(self):
        if os.name == "nt":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(host: str, port: int) -> ThreadingHTTPServer:
    """起界面服务；host 为 0.0.0.0 时局域网可访问（需要访问码）。"""
    global _SERVER
    httpd = LauncherServer((host, port), Handler)
    httpd.daemon_threads = True
    _SERVER = httpd
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    return httpd


def rebind() -> tuple[bool, str]:
    """按当前设置重新绑定监听地址：切换局域网开关后立刻生效，不用重启启动器。"""
    global _SERVER
    current = cfg.load()
    host = "0.0.0.0" if current.get("web_lan") else "127.0.0.1"
    port = _SERVER.server_address[1] if _SERVER else int(current.get("ui_port") or 8799)
    if _SERVER is not None:
        try:
            _SERVER.shutdown()
            _SERVER.server_close()
        except Exception:      # noqa: BLE001
            pass
        _SERVER = None
    last = ""
    for _ in range(25):
        try:
            serve(host, port)
            return True, f"已监听 {host}:{port}"
        except OSError as exc:
            last = str(exc)
            time.sleep(0.2)
    try:
        serve("127.0.0.1", port)
    except OSError:
        pass
    return False, f"重新监听失败（{last}），已退回仅本机"


def local_url() -> str:
    port = _SERVER.server_address[1] if _SERVER else 8799
    return f"http://127.0.0.1:{port}/"
