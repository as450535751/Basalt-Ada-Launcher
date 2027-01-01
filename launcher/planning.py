"""POST adapter for the run page. No startup, listener, telemetry poll or form handler runs a GPU plan."""
from __future__ import annotations

from pathlib import Path
import re

from . import ada_recommend, engine, engines, gpu_plan, packinfo, probe, profiles, pyenv
from . import gpu_policy, launch_config, quick_plan, settings as cfg, telemetry
from .gpu_plan import Unavailable


def _config(settings, model):
    current = profiles.select(settings, model)
    # Use the same selected-model generator as start/preview. Do not forward
    # arbitrary command-line fragments; only neutral panel options may be ignored.
    extra = (current.get("extra_args") or "").strip()
    if extra and not re.fullmatch(
            r"(?:\s*--(?:no-ui|open|web-port(?:=|\s+)[0-9]+|"
            r"web-host(?:=|\s+)(?:localhost|127\.0\.0\.1|0\.0\.0\.0))(?=\s|$))+", extra):
        raise Unavailable("附加参数可能影响占用，无法按完整配置规划。")
    payload = engine.manager.config_payload(current, model)
    return payload, gpu_plan.options(payload, model)


def _validate(settings, model):
    return _config(settings, model)[1]


def _device(opts, hw):
    rows = hw.get("gpus") or []
    selected = probe.selected_gpus({"gpu": str(opts["gpu"])}, rows)
    if (len(selected) != 1 or len({g["index"] for g in rows}) != len(rows)
            or type(selected[0].get("index")) is not int or selected[0]["index"] < 0):
        raise Unavailable("所选 GPU 不可用或编号不明确。")
    return selected[0]


def _stamp(path: Path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def _snapshot(settings, model, hw):
    payload, opts = _config(settings, model)
    gpu = _device(opts, hw)
    folder = cfg.resolve_engine_dir(settings).resolve()
    signature = (model, _stamp(Path(model)), folder, _stamp(folder / "bin/basalt.exe"),
                 _stamp(folder / "serve/server.py"), _stamp(folder / "data/flags.toml"),
                 settings.get("python"), opts, gpu["index"], gpu.get("name"), gpu.get("compute"),
                 gpu_policy.capacity_mib(gpu), gpu_policy.free_mib(gpu))
    return payload, opts, gpu, folder, signature


class Planning:
    """One instance per launcher. The route must run after normal authorization."""
    def __init__(self):
        self.changes = ada_recommend.Changes()

    def post(self, action, body, *, local=False, ui_port=0):
        if local is not True or not isinstance(body, dict):
            return dict(ok=False, error="请在本机启动器使用规划功能。")
        model = body.get("model")
        if not isinstance(model, str) or not model:
            return dict(ok=False, error="请先选择模型。")
        if action not in ("quick", "native", "preview", "cancel", "apply", "undo"):
            return dict(ok=False, error="未知规划操作。")
        if action == "native" and body.get("manual") is not True:
            return dict(ok=False, error="仅支持手动引擎预检。")
        if action in ("apply", "undo") and body.get("confirmed") is not True:
            return dict(ok=False, error="请明确确认参数变更。")
        if action in ("apply", "undo", "cancel") and type(body.get("revision")) is not int:
            return dict(ok=False, error="请重新预览。")
        try:
            return self._post(action, model, body.get("revision"), ui_port)
        except Unavailable as exc:
            reason = str(exc)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError, RecursionError):
            reason = "无法读取模型、有效配置或设备信息，或保存未成功。"
        if action in ("native", "quick"):
            return dict(ok=True, plan=gpu_plan.unknown(reason, source=action))
        return dict(ok=False, error=reason)

    def _post(self, action, model, revision, ui_port):
        if action == "cancel":
            with cfg.LOCK:
                return self.changes.cancel(model, revision)
        if action == "undo":
            with cfg.LOCK:
                return self.changes.restore(self._current(model), model, revision, _validate, cfg.save)
        settings = self._current(model)
        hw = telemetry.snapshot()
        selected = profiles.select(settings, model)
        if selected.get("gpu_mode") or selected.get("gpu") == "all" or "," in str(selected.get("gpu")):
            report = launch_config.review(selected, model, gpus=hw.get("gpus") or [])
            if report["errors"] or report["launch_blockers"]:
                raise Unavailable("当前设备或配置无法通过校验，请核对运行页。")
            policy = gpu_policy.resolve(selected, hw.get("gpus") or [], model)
            reason = ("pool 每张卡独立加载完整模型和 KV，不能合并显存。"
                      if policy.mode == "pool" else "当前策略的逐卡分配未知。")
            if action not in ("quick", "native"):
                raise Unavailable("参数推荐仅支持明确指定的单卡。")
            return dict(ok=True, plan=dict(gpu_plan.unknown(reason + " 引擎预检仅支持明确指定的单卡。",
                                                             source=action), cards=policy.describe()))
        payload, opts, gpu, folder, signature = _snapshot(settings, model, hw)
        if gpu_policy.free_mib(gpu) is None:
            # A missing reading cannot validate a preview or a native plan's freshness.
            if action == "preview":
                with cfg.LOCK:
                    return dict(self.changes.preview(model, signature, None), message=gpu_policy.VRAM_UNKNOWN)
            if action == "apply":
                with cfg.LOCK:
                    self.changes.cancel(model, revision)
            raise Unavailable(gpu_policy.VRAM_UNKNOWN)
        if action == "quick":
            plan = quick_plan.estimate(packinfo.load(model), opts, gpu, hw.get("memory") or {})
            return dict(ok=True, plan=dict(plan, options=opts))
        if action == "native":
            if not gpu_plan.supported(folder):
                return dict(ok=True, plan=gpu_plan.unknown("此引擎未确认支持 serve --gpu-plan。"))
            python = Path(pyenv.effective(settings))
            # Python selection can take time. Refuse obsolete input even before launch.
            if signature != _snapshot(self._current(model), model, hw)[-1]:
                return dict(ok=True, plan=gpu_plan.unknown("预检前配置已改变。", status="expired"))
            plan = gpu_plan.run(folder, python, model, payload, gpu["index"], manual=True)
            # Never hold the settings lock across the subprocess. Re-read after it exits.
            fresh = telemetry.snapshot()
            latest = cfg.load()
            try:
                unchanged = (latest.get("last_model") == model
                             and signature == _snapshot(latest, model, fresh)[-1])
            except (KeyError, TypeError, ValueError):
                unchanged = False
            if not unchanged:
                plan = gpu_plan.unknown("预检期间模型、设备、空闲显存或配置已改变。", status="expired")
            if plan["status"] != "expired":
                plan["options"] = opts
            return dict(ok=True, plan=plan)

        info = packinfo.load(model)
        active = engines.active_engine(settings)
        proposal = ada_recommend.suggest(info, gpu, active, opts)
        with cfg.LOCK:
            current = self._current(model)
            if signature != _snapshot(current, model, hw)[-1]:
                raise Unavailable(ada_recommend.STALE)
            if action == "preview":
                return self.changes.preview(model, (signature, proposal), proposal)
            return self.changes.apply(current, model, (signature, proposal), proposal, revision,
                                      ui_port, _validate, cfg.save)

    @staticmethod
    def _current(model):
        settings = cfg.load()
        if model != settings.get("last_model"):
            raise Unavailable("所选模型已变化，请刷新后重试。")
        return settings


service = Planning()


def handle_post(handler, path, body):
    """Mount at /api/planning/ in Handler._post only. No GET or generic settings path."""
    if not handler._require_auth():
        return
    if (handler._remote() or handler.headers.get_content_type() != "application/json"
            or handler.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
        return handler._err("请从本机启动器页面操作。", 403)
    result = service.post(path.removeprefix("/api/planning/"), body, local=True,
                          ui_port=handler.server.server_address[1])
    return handler._json(result)
