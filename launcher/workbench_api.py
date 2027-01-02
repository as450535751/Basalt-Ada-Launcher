"""本机工作台路由，以及只由本机启动请求创建的一次性就绪检查。"""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
import json
import re
import threading
import time

from . import activity, engine

try:
    from . import workbenches  # 保留静态导入，供 PyInstaller 收集
except ImportError:
    workbenches = None


_ROOT = "/api/workbenches"
_FIELDS = {"scan": set(), "pick": set(), "rename": {"id", "name"}, "remove": {"id"},
           "default": {"id"}, "auto": {"enabled"}, "open": {"id"}}
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_JSON = re.compile(r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I | re.ASCII)
_TIMEOUT = 180.0
_POLL = 1.0


def matches(path: str) -> bool:
    return path == _ROOT or path.startswith(_ROOT + "/")


def _local(handler) -> bool:
    headers = getattr(handler, "headers", None)
    if not headers or not activity.local_view(handler):
        return False
    # HTTPMessage.get 只返回首个值，不接受相互矛盾的来源或消息边界。
    fields = ("Host", "Origin", "Referer", "Sec-Fetch-Site", "Content-Type", "Content-Length")
    if hasattr(headers, "get_all") and any(len(headers.get_all(k, [])) > 1 for k in fields):
        return False
    referer = headers.get("Referer")
    origin = "http://" + headers.get("Host").lower()
    return referer is None or referer == origin or referer.startswith(origin + "/")


def available(handler) -> bool:
    return workbenches is not None and _local(handler)


def local_json(handler, path: str) -> bool:
    """没有显式来源的旧版启停请求仍走原接口，但不能授权打开桌面程序。"""
    return (available(handler) and handler.path == handler._url(path)
            and bool(handler.headers.get("Origin"))
            and bool(_JSON.fullmatch(handler.headers.get("Content-Type", "").strip())))


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _invalid_constant(value):
    raise ValueError


def read_object(handler, *, limit=8192) -> dict | None:
    """空对象有操作含义；读取或解析失败绝不能回退为 {}。"""
    headers = handler.headers
    length = headers.get("Content-Length", "")
    if "Content-Encoding" in headers:
        handler.close_connection = True
        handler._err("请直接提交 UTF-8 JSON", 415)
        return None
    if "Transfer-Encoding" in headers or not re.fullmatch(r"[0-9]+", length):
        handler.close_connection = True
        handler._err("请求长度无效")
        return None
    if len(length) > 6 or int(length) > limit:
        handler.close_connection = True
        handler._err("请求内容过大", 413)
        return None
    try:
        raw = handler.rfile.read(int(length))
        if len(raw) == int(length):
            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)
            if isinstance(obj, dict):
                return obj
    except (ValueError, RecursionError, OSError):
        pass
    handler.close_connection = True
    handler._err("请提交有效的 JSON 对象")
    return None


def _valid(action: str, body: dict) -> bool:
    if body.keys() != _FIELDS[action]:
        return False
    if "id" in body:
        item_id = body["id"]
        if action == "default" and item_id == "":
            return True
        if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
            return False
    if action == "rename":
        name = body["name"].strip() if isinstance(body["name"], str) else ""
        if not 1 <= len(name) <= 80 or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", name):
            return False
        body["name"] = name
    return action != "auto" or type(body["enabled"]) is bool


def handle(handler, path: str, *, post=False):
    # 拒绝时不读取未授权的请求体，也不在同一连接继续解析遗留字节。
    if not _local(handler) or (post and not handler.headers.get("Origin")):
        handler.close_connection = True
        return handler._err("请在本机启动器中操作工作台", 403)
    if workbenches is None:
        handler.close_connection = True
        return handler._err("工作台组件不可用", 503)
    action = path.removeprefix(_ROOT + "/")
    known = action in _FIELDS if post else path == _ROOT
    if not known or handler.path != handler._url(path):
        handler.close_connection = True
        return handler._err("未知的工作台操作", 404)
    if post:
        if not _JSON.fullmatch(handler.headers.get("Content-Type", "").strip()):
            handler.close_connection = True
            return handler._err("请使用本机同源页面提交 JSON", 415)
        body = read_object(handler)
        if body is None:
            return
        if not _valid(action, body):
            return handler._err("工作台操作参数无效")
    try:
        result = auto_open.apply(action, body) if post else workbenches.snapshot()
    except ValueError:
        if action == "auto":
            return handler._err("需先设置一个可用的默认工作台，才能开启就绪后自动打开。")
        if action == "pick":
            return handler._err("请在选择窗口中选择有效的本机 Windows 桌面程序（.exe）")
        return handler._err("请检查工作台选择和名称，必要时重新检测或添加")
    except OSError:
        return handler._err("工作台操作失败，请检查本机程序、登记文件和目录权限", 500)
    except Exception:  # 不转发系统异常、路径或命令
        return handler._err("工作台暂时不可用，请稍后重试", 500)
    return handler._json(result)


def _same(left: engine.StopTarget, right: engine.StopTarget) -> bool:
    return left.proc is right.proc and left.instance == right.instance


@dataclass
class _Pending:
    target: engine.StopTarget
    expected_id: str
    quitting: threading.Event
    deadline: float
    cancelled: threading.Event = field(default_factory=threading.Event)

    def current(self, manager) -> bool:
        with manager.lock:
            return (not self.cancelled.is_set() and not self.quitting.is_set()
                    and time.monotonic() < self.deadline and manager is engine.manager
                    and _same(self.target, manager.stop_target()) and manager.running()
                    and manager.phase in ("starting", "ready", "loaded") and not manager.error)


class AutoOpen:
    """仅保留一个实例的等待任务。授权代次同时覆盖耗时的启动预检阶段。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._changes = threading.Lock()
        self._revision = 0
        self._closed = False
        self._pending: _Pending | None = None

    def cancel(self, target: engine.StopTarget | None = None, *, closing=False):
        with self._lock:
            if target is None:
                self._revision += 1
                self._closed |= closing
            if self._pending and (target is None or _same(target, self._pending.target)):
                self._pending.cancelled.set()
                self._pending = None

    def apply(self, action, body):
        # 只串行化授权操作和最终分派。检测、选择器不能挡住其他页面撤销授权。
        with self._changes if action in ("auto", "default", "remove") else nullcontext():
            result = workbenches.apply(action, body)
            # 默认项或授权失效时取消等待。关后再开不得追溯。
            if not result["auto_open"] and not result.get("cancelled"):
                self.cancel()
            return result

    def start(self, manager, settings, model, *, local, quitting, **options):
        with self._lock:
            revision = self._revision
            allowed = local and not self._closed and not quitting.is_set()
        try:
            expected_id = workbenches.auto_target() if allowed else ""
        except Exception:
            expected_id = ""
        if not isinstance(expected_id, str) or not _ID.fullmatch(expected_id):
            return manager.start(settings, model, **options)

        # 与原有 start 的 RLock 串行，成功返回和取得新实例之间不能插入另一次启停。
        with manager.lifecycle:
            previous = manager.stop_target()
            result = manager.start(settings, model, **options)
            if result[0]:
                try:
                    target = manager.stop_target()
                    if (target.proc is not None and target.proc is not previous.proc
                            and target.instance and target.instance != previous.instance):
                        self._arm(manager, target, expected_id, quitting, revision)
                except Exception:
                    pass  # 工作台联动不能改变已完成的引擎启动结果
            return result

    def _arm(self, manager, target, expected_id, quitting, revision):
        pending = _Pending(target, expected_id, quitting, time.monotonic() + _TIMEOUT)
        with self._lock:
            if self._closed or self._revision != revision or quitting.is_set():
                return
            if self._pending:
                self._pending.cancelled.set()
            self._pending = pending
        try:
            threading.Thread(target=self._run, args=(manager, pending), name="workbench-ready", daemon=True).start()
        except Exception:
            self.cancel(target)

    def _run(self, manager, pending):
        try:
            self._wait(manager, pending)
        except Exception:
            pass  # 无法确认状态或系统分派结果时，终止本次等待
        finally:
            with self._lock:
                if self._pending is pending:
                    self._pending = None

    def _wait(self, manager, pending):
        """只读探测；生命周期锁只用于最后一次实例复核及分派，不跨轮询或等待。"""
        settings = {"port": manager.port}
        while pending.current(manager):
            state = manager.status(settings, fresh=True)
            phase = state.get("phase")
            if (state.get("instance") != pending.target.instance or state.get("owned") is not True
                    or state.get("external") or state.get("running") is not True
                    or any(state.get(k) for k in ("failed", "paused", "external_sleep", "asleep",
                                                  "sleeping", "stopping", "stopped"))):
                return
            if phase == "error":
                # _snapshot 在 30 秒后将 /health 未响应显示为错误。仅此情形复核
                # 原进程仍存活且无引擎错误，沿用本次启动的截止时间继续等待。
                if (state.get("online") is not False or state.get("instance_verified") is not False
                        or state.get("error") != "进程仍在运行，未确认 API 可用" or not pending.current(manager)):
                    return
            elif phase not in ("starting", "ready", "loaded") or state.get("error"):
                return
            states = {state.get("model_state"), (state.get("live") or {}).get("state")}
            states.update(row.get("state") for row in state.get("model_states", ()))
            if states & {"error", "failed", "paused", "external_sleep", "asleep", "sleeping", "stopping", "stopped"}:
                return
            ready = (phase in ("ready", "loaded") and state.get("online") is True
                     and state.get("instance_verified") is True and not state.get("loading")
                     and not states.intersection(("starting", "loading", "unloading")))
            if ready and self._dispatch(manager, pending):
                return
            pending.cancelled.wait(min(_POLL, max(0, pending.deadline - time.monotonic())))

    def _dispatch(self, manager, pending):
        # 偏好更改或引擎启停期间丢弃就绪结论，下一轮重新探测。
        with ExitStack() as held:
            for lock in (self._changes, manager.lifecycle):
                if not lock.acquire(blocking=False):
                    return False
                held.callback(lock.release)
            if pending.current(manager):
                workbenches.open_if_enabled(pending.expected_id)
            return True  # 包括被撤销和打开失败，均不重试


auto_open = AutoOpen()
