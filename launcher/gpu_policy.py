"""Ordered GPU settings and server-side capability checks. No device or engine I/O.

Configuration and URLs use logical CUDA numbers. Inventory rows keep the original
nvidia-smi index as well: never feed a mapped number back through the mask.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from decimal import Decimal


FIELDS = frozenset(("gpu", "gpu_mode", "gpu_share", "max_running"))
MODES = ("peer", "split", "tensor", "pool")
VRAM_UNKNOWN = "所选 GPU 的显存容量或占用未知，无法计算可用显存。"


def capacity_mib(gpu: dict) -> int | None:
    """The byte count sent to the web client must still be an exact integer."""
    total = gpu.get("vram_total_mib")
    return total if type(total) is int and 0 < total < 2**33 else None


def free_mib(gpu: dict) -> int | None:
    """Only measured integer MiB are usable. Zero usage and zero free are both valid."""
    total = capacity_mib(gpu)
    used = gpu.get("vram_used_mib")
    if total is None or type(used) is not int or not 0 <= used <= total:
        return None
    return total - used


class GpuError(ValueError):
    """Safe for display: messages do not echo raw deployment fields or environment strings."""


def _parts(value, name, *, decimals=False):
    if ((isinstance(value, (list, tuple)) and len(value) > 64)
            or (isinstance(value, str) and value.count(",") >= 64)):
        raise GpuError(f"{name} 列表过长")
    if isinstance(value, (tuple, list)):
        allowed = (int, float) if decimals else (int,)
        if not value or not all(type(n) in allowed for n in value):
            raise GpuError(f"{name} 需要非空数字数组或逗号分隔的数字")
        # Avoid converting a small positive weight to scientific notation.
        return [format(Decimal(str(n)), "f") if type(n) is float else str(n) for n in value]
    if type(value) not in (str, int):
        raise GpuError(f"{name} 参数格式无效")
    return [p.strip() for p in str(value).split(",")]


def _ids(value) -> list[int]:
    parts = _parts(value, "GPU")
    if any(not re.fullmatch("[0-9]{1,10}", p) for p in parts):
        raise GpuError("GPU 编号须为非负整数，可用逗号分隔，或选 all")
    ids = [int(p) for p in parts]
    if len(ids) != len(set(ids)):
        raise GpuError("GPU 编号重复，请为每张卡只指定一次")
    return ids


def checked(key: str, value) -> str | int:
    """Canonical scalar/CSV, identical for deployment, UI, preview and launch."""
    if key == "gpu":
        if isinstance(value, str) and value.strip() == "all":
            return "all"
        return ",".join(map(str, _ids(value)))
    if key == "gpu_mode":
        if not isinstance(value, str) or value.strip() not in ("", *MODES):
            raise GpuError("gpu-mode 无效，请明确选择 peer、split、tensor 或 pool")
        return value.strip()
    if key == "gpu_share":
        if isinstance(value, str) and not value.strip():
            return ""
        parts = _parts(value, "gpu-share", decimals=True)
        if any(not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", p)
               or not (0 < float(p) < math.inf) for p in parts):
            raise GpuError("gpu-share 须为逗号分隔的有限正数，例如 3,1")
        return ",".join(parts)
    if key == "max_running":
        # serve/config.py accepts a number or CSV, not a JSON array here.
        if type(value) not in (str, int):
            raise GpuError("max-running 需要整数或 pool 的逗号分隔并发数")
        parts = _parts(value, "max-running")
        if any(not re.fullmatch("[0-9]{1,10}", p) or not 1 <= int(p) <= 64 for p in parts):
            raise GpuError("max-running 每项须为 1–64 的整数")
        return int(parts[0]) if len(parts) == 1 else ",".join(str(int(p)) for p in parts)
    raise KeyError(key)


def deployment(common: dict, item: dict) -> dict:
    """Merge only the four known fields. An invalid value cannot inherit a default."""
    values, errors = {}, {}
    for field in sorted(FIELDS):
        names = {field, field.replace("_", "-")}
        for source in (item, common):
            keys = names.intersection(source)
            if not keys:
                continue
            try:
                if len(keys) != 1:
                    raise GpuError(f"{field} 在同一层重复定义，请检查连字符与下划线")
                values[field] = checked(field, source[next(iter(keys))])
            except GpuError as exc:
                errors[field] = str(exc)
                values[field] = None
            break
    if errors:
        values["_gpu_errors"] = errors
    return values


def inventory(gpus: list[dict], visible: str | None) -> list[dict]:
    """Use physical numbers without a mask, otherwise positions in the ordered mask."""
    physical = {}
    for g in gpus:
        idx = g.get("index") if isinstance(g, dict) else None
        if type(idx) not in (int, str) or not re.fullmatch("[0-9]{1,10}", str(idx)):
            raise GpuError("检测到无效的物理 GPU 编号")
        idx = int(idx)
        if idx in physical:
            raise GpuError("检测到重复的物理 GPU 编号")
        physical[idx] = g
    if visible is None:
        return [dict(physical[i], logical=i, index=i) for i in sorted(physical)]
    if visible.strip() in ("", "-1"):
        raise GpuError("CUDA_VISIBLE_DEVICES 未开放任何 GPU")
    try:
        mask = _ids(visible)
    except GpuError as exc:
        raise GpuError("CUDA_VISIBLE_DEVICES 重复或无法映射，目前只支持数字编号") from exc
    if any(i not in physical for i in mask):
        raise GpuError("CUDA_VISIBLE_DEVICES 含不可用的物理 GPU，无法确认设备顺序")
    return [dict(physical[i], logical=pos, index=i) for pos, i in enumerate(mask)]


def devices(gpus: list[dict]) -> list[dict]:
    # The Windows launcher treats an empty variable as removed, as in probe.py.
    return inventory(gpus, os.environ.get("CUDA_VISIBLE_DEVICES") or None)


def device_view(gpus: list[dict]) -> dict:
    """Expose the mapping, never the raw visibility environment variable."""
    try:
        rows = devices(gpus)
        return {"devices": [{"id": g["logical"], "physical": g["index"]} for g in rows],
                "error": "" if rows else "未检测到可见 GPU，请检查硬件和可见设备"}
    except GpuError as exc:
        return {"devices": [], "error": str(exc)}


def select(gpus: list[dict], spec) -> list[dict]:
    text = checked("gpu", spec)
    by_id = {d["logical"]: d for d in devices(gpus)}
    if not by_id:
        raise GpuError("未检测到可见 GPU，无法确认所选设备")
    ids = list(by_id) if text == "all" else _ids(text)
    for i in ids:
        if i not in by_id:
            raise GpuError(f"GPU {i} 不可用，请检查编号和 CUDA_VISIBLE_DEVICES")
    return [by_id[i] for i in ids]


@dataclass(frozen=True)
class TensorSupport:
    """Trusted backend evidence for this exact pack/build. Never deserialize from UI/settings."""
    model_path: str
    engine_dir: str
    family: str
    pack_verified: bool
    build_verified: bool


def tensor_status(settings: dict, model_path: str) -> dict:
    proof = settings.get("_tensor_support")
    if (not isinstance(proof, TensorSupport) or not model_path or proof.model_path != model_path
            or not proof.engine_dir or proof.engine_dir != settings.get("engine_dir")
            or proof.family not in ("qwen4-35b-a3b", "mistral5-nano")
            or proof.pack_verified is not True or proof.build_verified is not True):
        return {"ok": False, "reason": "tensor 未开放：尚未确认当前模型包和引擎构建的双卡支持"}
    return {"ok": True, "family": proof.family, "compute": "12.0"}


@dataclass(frozen=True)
class Policy:
    gpu: str
    mode: str
    share: str
    running: int | str
    cards: tuple[dict, ...]

    def entry(self) -> dict:
        result = {"gpu": self.gpu, "max-running": self.running}
        if self.mode:
            result["gpu-mode"] = self.mode
        if self.share:
            result["gpu-share"] = self.share
        return result

    def slots(self) -> list[int]:
        return ([self.running] * len(self.cards) if isinstance(self.running, int)
                else [int(x) for x in self.running.split(",")])

    def replicas(self, entry: dict) -> list[dict]:
        """Expand a validated pool entry for separate, explicit single-card preflights."""
        if self.mode != "pool" or not self.cards:
            raise GpuError("请先确认 pool 的可见设备")
        common = {k: v for k, v in entry.items() if k.replace("-", "_") not in FIELDS}
        return [{**common, "gpu": str(g["logical"]), "max-running": slots}
                for g, slots in zip(self.cards, self.slots(), strict=True)]

    def describe(self) -> list[dict]:
        """Ordered card labels for estimates, including modes without a memory model."""
        shares = self.share.split(",") if self.share else [None] * len(self.cards)
        result = []
        for i, (g, share, slots) in enumerate(zip(self.cards, shares, self.slots(), strict=True)):
            label = "主卡" if i == 0 else self.mode
            if self.mode == "pool":
                label = ("主卡 · " if i == 0 else "") + f"完整副本 · 并发 {slots}"
            if share:
                label += f" · 份额 {share}"
            if g["index"] != g["logical"]:
                label += f" · 物理 GPU {g['index']}"
            total = capacity_mib(g)
            result.append({"index": g["logical"], "physical": g["index"], "primary": i == 0,
                           "name": str(g.get("name") or "GPU"), "role_label": label,
                           "role": "replica" if self.mode == "pool" else "main" if i == 0 else self.mode,
                           "max_running": slots, "share": share, "used_gib": None,
                           "total_gib": round(total / 1024, 1) if total is not None else None})
        return result

    def unknown_plan(self, reason: str) -> dict:
        return {"ok": False, "kind": "unknown", "error": reason, "cards": self.describe(),
                "knobs": {"gpu": self.gpu, "gpu_mode": self.mode, "gpu_share": self.share,
                          "max_running": self.running},
                "hw": {"gpu_mode": self.mode, "gpu_count": len(self.cards)}}


def resolve(settings: dict, gpus: list[dict] | None = None, model_path: str = "") -> Policy:
    """None permits syntax-only preview. Launch/plan always supply fresh physical rows."""
    if settings.get("_gpu_errors"):
        raise GpuError("；".join(settings["_gpu_errors"].values()))
    gpu = checked("gpu", settings.get("gpu", "0"))
    mode = checked("gpu_mode", settings.get("gpu_mode", ""))
    share = checked("gpu_share", settings.get("gpu_share", ""))
    running = checked("max_running", settings.get("max_running", 1))
    cards = tuple(select(gpus, gpu)) if gpus is not None else ()
    count = len(cards) if cards else (None if gpu == "all" else len(gpu.split(",")))
    if count == 1 and (mode or share):
        raise GpuError("单卡不能设置 gpu-mode 或 gpu-share")
    if count and count > 1 and not mode:
        raise GpuError("多卡必须明确选择 gpu-mode")
    if share:
        if mode not in ("peer", "split"):
            raise GpuError("gpu-share 仅支持 peer 或 split；pool 每卡运行完整副本，tensor 固定等分")
        if count and len(share.split(",")) != count:
            raise GpuError("gpu-share 需按所选 GPU 顺序每卡一个比例")
    if isinstance(running, str):
        if mode != "pool":
            raise GpuError("逐卡 max-running 只适用于 pool")
        if count and len(running.split(",")) != count:
            raise GpuError("pool 的 max-running 需按 GPU 顺序每卡一个并发数，或只填一个统一值")
    if mode == "tensor":
        if count != 2:
            raise GpuError("tensor 必须确认恰好两张可见 GPU")
        support = tensor_status(settings, model_path)
        if not support["ok"]:
            raise GpuError(support["reason"])
        if not cards or any(c.get("compute") != support["compute"] for c in cards):
            raise GpuError("tensor 需要两张已确认算力为 12.0 的显卡")
        if support["family"] == "mistral5-nano" and (
                running != 1 or settings.get("vision", "off") != "off"
                or settings.get("kv_pool") not in (None, "", False)):
            raise GpuError("Mistral 5 Nano 的 tensor 仅允许并发 1，需关闭视觉且不设置 kv-pool")
    return Policy(gpu, mode, share, running, cards)
