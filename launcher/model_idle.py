"""Model-scoped lifecycle controls. Never kill a process to implement idle unload."""
from __future__ import annotations

import http.client
import json
import secrets
import sys
import threading
import time
import urllib.error

from . import engine, listeners, model_presets, settings as cfg
from .timings import count


# Basalt-Ada 0.12's CUDA checkpoint backend is Linux-only. Never substitute an
# external hold (/sleep without a model), a pause or an earlier unload for it.
CHECKPOINT = sys.platform.startswith('linux')
MODES = {"performance": (0, 0), "balanced": (10, 30), "power": (0, 5),
         "game": (0, 0), "server": (0, 60)}
DEFAULT = dict(mode="performance", sleep=0, unload=0, automatic=False, notify=True)
POLL = 4
WARNING = 30
ROUTES = {"unload": ("/v1/unload", "unloadModel", "unloaded"),
          "sleep": ("/sleep", "sleep", "asleep"), "load": ("/v1/load", "loadModel", "loaded")}
_ERRORS = (ValueError, TypeError, OSError, RecursionError, http.client.HTTPException)


def validate(options):
    if (not isinstance(options, dict) or set(options) != set(DEFAULT) or
            not isinstance(options["mode"], str) or options["mode"] not in (*MODES, "custom") or
            any(type(options[k]) is not bool for k in ("automatic", "notify")) or
            any(type(options[k]) is not int or not 0 <= options[k] <= 1440 for k in ("sleep", "unload"))):
        raise ValueError("请检查调度设置，分钟数为 0 至 1440 的整数")
    sleep, unload = options["sleep"], options["unload"]
    if options["mode"] in MODES and (sleep, unload) != MODES[options["mode"]]:
        raise ValueError("预设时间已更改，请选择自定义")
    if sleep and unload and sleep >= unload:
        raise ValueError("休眠时间必须早于卸载时间")
    if (not unload and not (sleep and CHECKPOINT)) and options["automatic"]:
        raise ValueError("请先设置可用的空闲操作")
    return dict(options)


class Refused(ValueError):
    """A safe reason for not sending or repeating a control request."""


def _obj(value):
    return value if isinstance(value, dict) else {}


def capabilities(spec):
    """Require the engine's own model-scoped contract, not just a reachable port."""
    schema = _obj(_obj(_obj(spec.get("components")).get("schemas")).get("ControlRequest"))
    if _obj(_obj(schema.get("properties")).get("model")).get("type") != "string":
        return set()
    result = set()
    for action, (path, op, _) in ROUTES.items():
        entry = _obj(_obj(_obj(spec.get("paths")).get(path)).get("post"))
        body = _obj(_obj(_obj(entry.get("requestBody")).get("content")).get("application/json"))
        if (entry.get("operationId") == op and _obj(body.get("schema")).get("$ref") ==
                "#/components/schemas/ControlRequest" and (action != "sleep" or CHECKPOINT)):
            result.add(action)
    return result


class Target:
    """A fixed process, model, API and optional separate web control listener."""

    def __init__(self, manager):
        self.manager = manager
        with manager.lock:
            self.proc, self.instance = manager.stop_target()
            self.model, self.port = manager.model_name, manager.port
            self.access = manager.api_key
            self.control = (manager._panel or {}).get("port") or self.port
            self.launch = manager.launch_snapshot
            self.native = manager.native_idle
            self.pool = _obj((manager.active_config or {}).get("models", [{}])[0]).get("gpu-mode") == "pool"
        self.listener = self.verify()
        self.identity = (self.instance, self.listener.instance, self.model)

    def verify(self):
        manager = self.manager
        with manager.lock:
            if (not self.proc or manager.proc is not self.proc or manager._instance != self.instance or
                    manager.model_name != self.model or not self.model or not manager.running() or
                    manager.phase in ("idle", "stopping", "error")):
                raise Refused("未确认受管模型就绪")
        listener = listeners.lookup(self.port)
        if (not listener or not listener.belongs_to(self.proc.pid) or
                getattr(self, 'listener', listener).instance != listener.instance):
            raise Refused("无法确认受管引擎的监听进程")
        if self.control != self.port:
            panel = listeners.lookup(self.control)
            if not panel or (panel.pid, panel.created) != (listener.pid, listener.created):
                raise Refused("独立控制台与推理服务的进程不一致")
        return listener

    def read(self):
        data = engine.http_json(listeners.url(self.port) + "/v1/status", self.access, timeout=1.5)
        if not isinstance(data, dict) or data.get("service") != "basalt" or data.get("model") != self.model:
            raise Refused("模型身份未确认")
        return data

    def discover(self):
        try:
            spec = engine.http_json(listeners.url(self.control) + "/openapi.json", timeout=2)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (404, 405, 501):
                return set()
            raise
        return capabilities(_obj(spec))

    def send(self, action):
        path, _, expected = ROUTES[action]
        self.verify()
        try:
            result = engine.http_json(listeners.url(self.control) + path, self.access,
                                      payload={"model": self.model}, timeout_post=30)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (409, 429):
                raise Refused("引擎正忙，已取消本次操作") from None
            raise Refused("引擎未接受该操作，请检查版本和运行状态") from None
        self.verify()
        if (not isinstance(result, dict) or result.get("status") != expected or
                result.get("model", self.model) != self.model):
            raise Refused("引擎未确认操作成功，请核对模型状态")


def inspect(target, data):
    """Fail closed on mixed, incomplete or stale evidence, including other clients' work."""
    if data.get("external_sleep") is not False or data.get("paused", False) is not False:
        raise Refused("服务已暂停或休眠归属不明，请在原服务中恢复")
    if target.pool:
        raise Refused("无法核实所有 pool 副本的空闲时间")
    rows = data.get("models")
    if (not isinstance(rows, list) or len(rows) != 1 or _obj(rows[0]).get("id") != target.model or
            data.get("loaded_models", []) not in ([], [target.model])):
        raise Refused("仅调度可独立核实的单模型服务")
    row = rows[0]
    state = _obj(row.get("status")).get("value", row.get("status"))
    if (data.get("loading") is not False or data.get("swap") or data.get("load") or
            _obj(data.get("vram")).get("pending") or row.get("loading", False) is not False or
            _obj(data.get("startup")).get("failed")):
        raise Refused("模型正在加载、切换或调整显存")
    if (type(data.get("loaded")) is not bool or type(data.get("asleep")) is not bool or
            (not data["loaded"] and (data["asleep"] or data.get("loaded_models"))) or
            row.get("loaded", data["loaded"]) is not data["loaded"] or
            state != ("loaded" if data["loaded"] else "unloaded") or
            row.get("asleep", data["asleep"]) is not data["asleep"] or
            row.get("external_sleep", False) is not False or row.get("paused", False) is not False or
            _obj(row.get("status")).get("external_sleep", False) is not False or
            row.get("auto_load", True) is not True or data.get("auto_load") is not True):
        raise Refused("未确认加载状态或按需恢复能力")
    activity = _obj(data.get("activity"))
    requests = count(activity.get("requests"))
    last = activity.get("last_request_at")
    if (requests is None or "last_request_at" not in activity or (last is not None and count(last) is None) or
            "in_flight" not in activity or "queue_limits" in data and "waiting" not in _obj(data["queue_limits"])):
        raise Refused("缺少可靠的请求计数，暂不调度")
    def busy(source):
        return source.get("busy", False) is not False or any(
            count(source.get(k, 0)) != 0 for k in ("running", "queued", "waiting"))

    if (count(activity["in_flight"]) != 0 or count(_obj(data.get("queue_limits")).get("waiting", 0)) != 0 or
            data.get("state", "idle") not in ("idle", "asleep", "unloaded") or
            any(busy(source) for source in (data, row, activity))):
        raise Refused("有正在处理或排队的请求")
    phase = "asleep" if data["asleep"] else state
    return phase, (requests, last)


class Timer:
    """Measure uninterrupted verified idle time on a monotonic clock."""
    def __init__(self):
        self.marker = self.seen = self.phase = None

    def observe(self, marker, phase, now):
        changed = marker != self.marker or phase == "loaded" and self.phase != "loaded"
        if changed:
            self.skipped = set()
            self.defer = 0
        # A missed probe invalidates the clock and ticket, not an explicit user cancellation.
        if changed or self.seen is None or now - self.seen > POLL * 3:
            self.since = now
            self.warned = set()
            self.ticket = secrets.token_hex(12)
        elif self.phase != phase:
            self.ticket = secrets.token_hex(12)
        self.phase, self.marker, self.seen = phase, marker, now

    def due(self, options, available, now):
        for action in ("sleep", "unload"):
            minutes = options[action]
            if minutes and action in available and action not in self.skipped:
                return action, max(0, max(self.defer, self.since + minutes * 60) - now)
        return "", 0


class Controller:
    def __init__(self, manager, clock=time.monotonic, target=Target):
        self.manager, self.clock, self.target = manager, clock, target
        self._lock = threading.Lock()
        self.timer = Timer()
        self._options = dict(DEFAULT)
        self._revision = secrets.token_hex(8)
        self._config_error = False
        self._identity = self._sample = self._capabilities = None
        self._last_ready = self._notice = None
        self._notice_time = 0
        self._history_version = 0
        self._history_error = False
        self._quit = threading.Event()
        self._publish("等待受管引擎")

    def _publish(self, reason="", **fields):
        # Read-only snapshots don't block page polls during a slow engine operation.
        view = dict(options=self._options, revision=self._revision, reason=reason,
                    checkpoint=CHECKPOINT, modes=MODES, actions=[], notice=self._notice,
                    config_error=self._config_error, history_error=self._history_error, history_version=self._history_version)
        self._view = {**view, **fields}

    def view(self):
        view = self._view.copy()
        observed = view.pop("observed", None)
        if observed is not None:
            elapsed = max(0, self.clock() - observed)
            if elapsed > POLL * 3:
                view.update(actions=[], reason="等待重新确认模型状态", next="", seconds=0)
            else:
                view["seconds"] = max(0, view["seconds"] - int(elapsed))
                view["idle"] += int(elapsed)
        if self.clock() - self._notice_time > WARNING:
            view["notice"] = None
        return view

    def load(self):
        file = cfg.DATA_DIR / "model-idle.json"
        try:
            if file.exists():
                if file.stat().st_size > 4096:
                    raise ValueError
                self._options = validate(json.loads(file.read_text('utf-8')))
        except _ERRORS:
            self._config_error = True
            self._options = dict(DEFAULT)
        self._publish("等待受管引擎")

    def _announce(self, text, desktop=False):
        self._notice_time = self.clock()
        self._notice = {"id": secrets.token_hex(6), "text": text}
        if desktop:
            from . import tray
            tray.notify_idle(text)

    def _observe(self, target, data):
        phase, activity = inspect(target, data)
        if self._capabilities is None:
            self._capabilities = target.discover()
        allowed = {"loaded": {"unload", "sleep"}, "unloaded": {"load"}, "asleep": {"unload", "load"}}
        actions = self._capabilities.intersection(allowed[phase])
        now = self.clock()
        if self.timer.marker and self.timer.marker != (target.identity, activity):
            self._notice = None
        self.timer.observe((target.identity, activity), phase, now)
        action, seconds = self.timer.due(self._options, actions, now)
        reason = ""
        if target.native:
            reason = "本次启动已指定引擎空闲参数，启动器不重复调度"
            action = ""
        elif not actions:
            reason = "引擎未声明对应的模型控制接口"
        elif self.timer.skipped and not action and phase != "unloaded":
            reason = "本轮空闲操作已取消，新的请求会重新计时"
        if action and seconds <= (WARNING if self._options["notify"] else 0) and action not in self.timer.warned:
            self.timer.warned.add(action)
            if self._options["notify"] or not self._options["automatic"]:
                self._announce(("模型即将自动休眠" if action == "sleep" else "模型即将自动卸载")
                               if self._options["automatic"] else "模型即将达到空闲阈值，可手动释放显存",
                               self._options["notify"])
        self._publish(reason, instance=target.instance, model=target.model, phase=phase, actions=sorted(actions),
                      observed=now, ticket=self.timer.ticket, idle=int(now - self.timer.since), next=action,
                      seconds=int(seconds + .999) if action else 0)
        return action if action and not seconds and self._options["automatic"] else ""

    def _execute(self, action, ticket):
        # The engine takes its own queue lock and can refuse a control if work arrived after our final read.
        with self.manager.lifecycle:
            view = self.view()
            if action not in view["actions"] or view.get("ticket") != ticket or self._quit.is_set():
                raise Refused("服务或请求状态已变化，请刷新后重试")
            target = self.target(self.manager)
            phase, activity = inspect(target, target.read())
            if (target.identity, activity) != self.timer.marker or phase != self.timer.phase or self._quit.is_set():
                raise Refused("服务或请求状态已变化，请刷新后重试")
            self._publish("正在等待引擎确认操作")
            # If the response is lost, the action may have succeeded. Never replay it blindly.
            self.timer.skipped.add(action)
            target.send(action)
            self._announce({"sleep": "模型已休眠", "unload": "模型已卸载，API 保持在线", "load": "模型已加载"}[action])
            if action != "sleep":
                self.timer = Timer()
            self._publish("等待重新确认模型状态")

    def _blocked(self, reason):
        self.timer.seen = None
        self._notice = None
        self._publish(reason)

    def _history(self, target, data):
        if (not target.launch or target.pool or data.get("loaded") is not True or data.get("loading") is not False or
                data.get("swap") or data.get("external_sleep") or data.get("asleep") or data.get("paused") or
                _obj(data.get("startup")).get("failed") or not isinstance(data.get("models"), list) or
                len(data["models"]) != 1 or _obj(data["models"][0]).get("id") != target.model):
            return
        row = data["models"][0]
        if _obj(row.get("status")).get("value", row.get("status")) != "loaded":
            return
        activity = _obj(data.get("activity"))
        stamp = (target.identity, activity.get("requests"), activity.get("last_request_at"),
                 _obj(data.get("last_timings")).get("at"))
        if self._sample != stamp:
            try:
                first = self._last_ready != target.identity
                model_presets.record(target.launch, data, ready=first)
                if first:
                    self._history_version += 1
                self._last_ready, self._sample = target.identity, stamp
                self._history_error = False
            except _ERRORS:
                self._history_error = True

    def tick(self):
        with self._lock:
            if self._quit.is_set() or not self.manager.running():
                self._identity = self._capabilities = self._notice = None
                self._blocked("等待受管引擎")
                return
            try:
                target = self.target(self.manager)
                if self._identity != target.identity:
                    self._identity, self._capabilities = target.identity, None
                    self._notice = None
                    self.timer = Timer()
                data = target.read()
                target.verify()
                self._history(target, data)
                action = self._observe(target, data)
                if action:
                    self._execute(action, self.timer.ticket)
            except Refused as exc:
                self._blocked(str(exc))
            except _ERRORS:
                self._blocked("无法确认引擎状态或控制能力，已暂停调度")

    def command(self, action, body):
        if not self._lock.acquire(timeout=.5):
            raise Refused("正在核对引擎状态，请稍后重试")
        try:
            if action in ("configure", "game"):
                fields = {"revision", "options", "ticket"} if action == "game" else {"revision", "options"}
                if set(body) != fields or self._revision != body["revision"]:
                    raise Refused("调度设置已变化，请刷新后重试")
                opts = validate(body["options"])
                if action == "game":
                    if opts["mode"] != "game":
                        raise Refused("该调度操作不可用")
                    self._manual("unload", body["ticket"])
                cfg._write_json(cfg.DATA_DIR / "model-idle.json", opts)
                self._options, self._config_error, self._notice = opts, False, None
                self._revision = secrets.token_hex(8)
                self.timer = Timer()
                self._blocked("模型已卸载，API 保持在线" if action == "game" else "设置已保存，将从下次核实空闲时开始计时")
            elif (set(body) != {"ticket"} or not body["ticket"] or body["ticket"] != self.view().get("ticket")
                  or not self.view()["actions"]):
                raise Refused("服务或请求状态已变化，请刷新后重试")
            elif action in ("skip", "defer") and self.view().get("next"):
                if action == "skip":
                    self.timer.skipped.update(("sleep", "unload"))
                else:
                    deadline = self.timer.since + self._options[self.view()["next"]] * 60
                    self.timer.defer = max(self.clock(), self.timer.defer, deadline) + 900
                    self.timer.warned.clear()
                self.timer.ticket = secrets.token_hex(12)
                self._notice = None
                self._publish("本轮已取消" if action == "skip" else "已推迟 15 分钟")
            elif action in ROUTES:
                self._manual(action, body["ticket"])
            else:
                raise ValueError("该调度操作不可用")
            return self.view()
        finally:
            self._lock.release()

    def _manual(self, action, ticket):
        try:
            self._execute(action, ticket)
        except _ERRORS as exc:
            message = str(exc) if isinstance(exc, Refused) else "操作结果未确认，请核对模型状态"
            self._blocked(message)
            raise Refused(message) from None

    def run(self):
        while not self._quit.wait(POLL):
            self.tick()

    def start(self):
        self.load()
        threading.Thread(target=self.run, daemon=True, name="model-idle").start()

    def close(self):
        self._quit.set()


controller = Controller(engine.manager)
