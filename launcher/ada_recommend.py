"""Evidence-scoped suggestions and reversible profile changes for Ada single-card runs."""
from __future__ import annotations

import copy
import re
import time

from . import gpu_policy, profiles, quick_plan
from .gpu_plan import Unavailable

VERSION = "0.12.0-ada.3"
SOURCE = "Basalt Launcher Ada 0.3.11.2 · 历史单卡对话验收（verification/v0.3.11.2）"
HARDWARE = "RTX 4080 SUPER · 16 GiB · Windows x64"
STALE = "参数、模型或设备已变化，请重新预览。"


def suggest(info: dict, gpu: dict, engine: dict, opts: dict) -> dict | None:
    """No fallback by filename, display alias, card capacity or update channel."""
    if not info.get("ok") or not (engine.get("valid") and engine.get("reported")
                                  and engine.get("version") == VERSION and engine.get("source") == "ada"):
        return None
    if (not re.fullmatch(r"(?:(?:NVIDIA )?GeForce |NVIDIA )?RTX 4080 SUPER",
                         " ".join(str(gpu.get("name", "")).split()), re.I)
            or gpu.get("compute") not in (None, "8.9", 8.9)
            or gpu_policy.free_mib(gpu) is None
            or not 16000 <= gpu["vram_total_mib"] <= 16384):
        return None
    model = quick_plan.family(info)
    meta = info.get("meta") or {}
    size = info.get("size_gib")
    if (model == "muse" and size == 13.86 and info.get("file_gib", 0) >= 13.8
            and not opts.get("ple-io") and not opts.get("resident-experts")
            and opts.get("kv-resident", 0) in (0, "host", "auto")):
        package = "Muse Glimmer 1.5 30B · 13.86 GiB"
        target = {"max_context": 131072, "kv": "nvfp4", "spec": 16}
        note = "采用历史回退上下文。196608 曾因少 8 MiB 失败；当时显存预留为 64 MiB。"
    elif (model == "qwen4" and size == 32.02 and str(meta.get("expert_format")).lower() == "nvfp4"
          and info.get("experts_gib", 0) > 0 and info.get("file_gib", 0) > 0
          and type(opts.get("kv-resident", 0)) is int
          and (not opts.get("kv-resident") or opts["kv-resident"] >= 20480)):
        package = "Qwen4 35B A3B · NVFP4 专家 · 32.02 GiB"
        target = {"max_context": 262144, "kv": "nvfp4", "spec": 8, "ple_io": "direct"}
        note = "历史配置启用专家常驻，显存预留交给引擎。"
    else:
        return None
    changes = []
    for key, value in target.items():
        before = opts.get(key.replace("_", "-"))
        if before != value:
            changes.append(dict(field=key, before=before, after=value))
    return dict(source=SOURCE, package=package, hardware=HARDWARE, engine=VERSION,
                changes=changes, note=note + " 按架构和包特征匹配，未校验文件身份。"
                "保留当前预留、驻留和并发；请按当前负载重新预检。")


def _overrides(settings, model, keys):
    current = settings["model_profiles"].get(profiles.identity(model), {})
    return {k: current[k] for k in keys if k in current}


class Changes:
    """Called under settings.LOCK. Keep only the affected per-model overrides in memory."""
    def __init__(self):
        self.pending = None
        self.undo = {}
        self.serial = 0

    def preview(self, model, signature, proposal):
        self.pending = None
        if not proposal:
            return dict(ok=True, proposal=None, message="此模型包、硬件和引擎版本没有匹配的历史验收记录。")
        self.serial += 1
        if proposal["changes"]:
            self.pending = (self.serial, model, signature, time.monotonic() + 120)
        return dict(ok=True, proposal=proposal, revision=self.serial)

    def cancel(self, model, revision):
        if self.pending and self.pending[:2] == (revision, model):
            self.pending = None
        return dict(ok=True)

    def apply(self, settings, model, signature, proposal, revision, ui_port, validate, save):
        pending = self.pending
        if (not pending or pending[:3] != (revision, model, signature)
                or time.monotonic() >= pending[3] or not proposal or not proposal["changes"]):
            raise Unavailable(STALE)
        values = {row["field"]: row["after"] for row in proposal["changes"]}
        before = _overrides(settings, model, values)
        updated = copy.deepcopy(settings)
        profiles.update(updated, values, ui_port)
        effective = validate(updated, model)
        if any(effective.get(key.replace("_", "-")) != val for key, val in values.items()):
            raise Unavailable("推荐值与实际启动参数不一致，未保存。")
        after = _overrides(updated, model, values)
        save(updated)
        self.undo[model] = (revision, before, after, values)
        self.pending = None
        return dict(ok=True, revision=revision, message="已保存推荐差异，下次启动生效。")

    def restore(self, settings, model, revision, validate, save):
        record = self.undo.get(model)
        if not record or record[0] != revision:
            raise Unavailable("没有可撤回的推荐。")
        _, before, after, values = record
        effective = validate(settings, model)
        if (_overrides(settings, model, values) != after or
                any(effective.get(k.replace("_", "-")) != v for k, v in values.items())):
            raise Unavailable("推荐字段已另行修改，撤回会覆盖这些改动，已取消。")
        updated = copy.deepcopy(settings)
        identity = profiles.identity(model)
        profile = updated["model_profiles"].setdefault(identity, {})
        for key in values:
            profile.pop(key, None)
        profile.update(before)  # absence means inherit, even if the deployment has since changed
        if not profile:
            updated["model_profiles"].pop(identity)
        validate(updated, model)
        save(updated)
        del self.undo[model]
        self.pending = None
        return dict(ok=True, message="已撤回推荐，恢复原来的覆盖值和继承关系。")
