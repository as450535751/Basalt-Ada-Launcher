"""Offline, full-context estimates from an existing packinfo and hardware snapshot.

Numbers are bytes. Report assumptions rather than predicting admission. See the
Ada.3 model guides for Muse rings and Qwen4-35B-A3B attention geometry.
"""
from __future__ import annotations

import math

from . import gpu_policy
from .gpu_plan import MIB, Unavailable, unknown

GIB = 1024 * MIB


def family(info: dict) -> str:
    arch = info.get("arch") or {}
    if arch.get("arch") == "museglimmer" and not arch.get("experts"):
        return "muse"
    if (arch.get("arch") == "qwen4exp" and arch.get("layers") == 40
            and arch.get("experts") == 256):
        return "qwen4"
    return ""


def _bytes(gib):
    if type(gib) not in (int, float) or not math.isfinite(gib) or not 0 < gib < 1e6:
        raise Unavailable("缺少可靠的模型分区大小。")
    return round(gib * GIB)


def _floor(pool, capacity):
    if pool == "on":
        return 0
    if pool == "full":
        return capacity
    unit = {"k": 1000, "K": 1000, "M": 1000000}.get(pool[-1])
    return int(pool[:-1]) * unit if unit else int(pool)


def _muse(info, opts, slots, notes):
    # Muse stores the text, vision and drafter tensors together in gguf.
    weights = _bytes(info.get("file_gib"))
    cell = {"fp16": 512, "int8": 272, "fp8": 256, "nvfp4": 144}.get(opts["kv"])
    resident = opts.get("kv-resident", 0)
    if cell is None or resident not in (0, "host", "auto"):
        raise Unavailable("Muse 的 KV 精度或驻留组合无法粗估。")
    if opts.get("ple-io") or opts.get("resident-experts") or opts.get("resident-budget-gib"):
        raise Unavailable("Muse 没有 PLE 或专家池，请先检查专家设置。")
    ring_cell = 512 if opts["kv"] == "nvfp4" else cell
    rings = slots * 39 * 6144 * 2 * ring_cell
    global_kv = slots * opts["max-context"] * 13 * 2 * cell
    vision = None if opts.get("vision", "off") != "off" else 0
    # Only this documented 13.86 GiB example has the following component sizes.
    if info.get("size_gib") == 13.86 and weights >= 13.8 * GIB:
        draft = round(1.74 * GIB) if opts.get("spec", 16) > 1 else 0
        weights = round(10.47 * GIB) + draft
        if opts.get("vision") == "dynamic":
            vision = round(1.65 * GIB)
        notes.append("分区按同体积的 Muse STQ 3.00 示例近似；动态视觉塔计入主存。")
    else:
        notes.append("未拆分视觉塔和草稿权重，按整个 gguf 计显存，可能高估；视觉主存未知。")
    if resident == "auto":
        notes.append("auto 的全局 KV 由引擎分配；分别显示全部留在显存与全部转入主存的边界。")
    kv = rings + (0 if resident == "host" else global_kv)
    host_kv = global_kv if resident == "host" else 0
    return dict(weights=weights, kv=kv, host_kv=host_kv, vision=vision,
                elastic=global_kv if resident == "auto" else 0,
                experts=0, host_experts=0, ple=0, disk=0)


def _qwen(info, opts, slots, room, notes):
    # 10 QSA layers, 2 KV heads of 256; K+V per position per layer.
    bpc = {"fp16": 2048, "int8": 1056, "nvfp4": 576, "k8v4": 816, "k8v5": 928}.get(opts["kv"])
    resident = opts.get("kv-resident", 0)
    ctx = opts["max-context"]
    spec = opts.get("spec", 8)
    if (not bpc or type(resident) is not int or (resident and
            (resident < max(20480, spec * 2056) or opts["kv"] == "k8v5"))):
        raise Unavailable("Qwen4 的 KV 精度、驻留长度或投机窗口无法粗估。")
    weights = _bytes(info.get("fixed_gib"))
    sections = {s["name"]: s["gib"] for s in info.get("sections", [])}
    if spec <= 1:
        for name in ("dflash2", "mtp/dense", "mtp/experts"):
            if sections.get(name):
                weights -= _bytes(sections[name])
        if weights <= 0:
            raise Unavailable("无法区分模型和草稿权重。")
    kv = min(resident or ctx, ctx) * slots * 10 * bpc
    host_kv = ctx * slots * 10 * bpc if 0 < resident < ctx else 0
    experts = _bytes(info.get("experts_gib"))
    cache = opts.get("expert-cache", "auto")
    if cache == "auto":
        cached = min(experts, max(0, room - weights - kv))
    else:
        if cache > 40 * 256:
            raise Unavailable("指定的专家数超过模型专家总数。")
        cached = round(experts * cache / (40 * 256))
        notes.append("指定缓存按专家平均大小计算，实际大小及对齐由引擎决定。")
    table = _bytes(info.get("file_gib"))
    ple = table if opts.get("ple-io", "direct") == "ram" else 0
    notes.append("PLE 按 gguf 大小近似。主存按整套专家副本预估，驻留预算、映射及回退读盘以引擎为准。")
    if opts.get("vision") == "dynamic":
        notes.append("动态视觉临时借用专家缓存，图像处理峰值未知。")
    return dict(weights=weights, kv=kv, host_kv=host_kv, vision=0 if opts.get("vision", "off") == "off" else None,
                elastic=0,
                experts=cached, host_experts=experts, ple=ple, disk=table - ple)


def estimate(info: dict, opts: dict, gpu: dict, memory: dict) -> dict:
    """No process launch, engine status lookup or assumed reclaim of running services."""
    try:
        model = family(info) if info.get("ok") else ""
        if not model:
            return unknown("此模型缺少可用的粗估规则，请手动预检。", source="quick")
        free_mib = gpu_policy.free_mib(gpu)
        if free_mib is None:
            raise Unavailable(gpu_policy.VRAM_UNKNOWN)
        free = free_mib * MIB
        available = memory.get("available")
        if type(available) is not int or not memory.get("total") or not 0 <= available <= memory["total"]:
            raise Unavailable("可用主存未知。")
        slots, pool = opts.get("max-running", 1), opts.get("kv-pool", "on")
        capacity = slots * opts["max-context"]
        floor = _floor(pool, capacity)
        if floor > capacity:
            raise Unavailable("KV 池预分配超过所有槽位的上下文总量。")
        # A budgeting allowance, not a measurement of the actual graph or scratch.
        scratch = 1536 * MIB
        reserve = opts.get("vram-reserve-mib", 1024 if model == "muse" else 700) * MIB
        ram_reserve = opts.get("ram-reserve-mib", 2048) * MIB
        checkpoint = opts.get("checkpoint-pool-mib", 4096) * MIB
        notes = [f"按 {slots} 槽全部用满估算，KV 池启动下限 {floor:,} token。检查点池计上限。",
                 "计算图和工作区暂按 1536 MiB；投机窗口、并发缓冲、驱动预留下限及额外开销须预检。"]
        if opts.get("vision") not in (None, "dynamic", "off"):
            notes.append("未计独立视觉进程，额外用量未知。")
        parts = (_muse(info, opts, slots, notes) if model == "muse" else
                 _qwen(info, opts, slots, free - reserve - scratch, notes))
        device = parts["weights"] + parts["experts"] + parts["kv"] + scratch
        host = parts["host_experts"] + parts["host_kv"] + parts["ple"] + (parts["vision"] or 0) + checkpoint
        return dict(source="quick", status="estimate", reason="", notes=notes,
                    cards=[dict(index=gpu["index"], free=free, used=device, reserve=reserve,
                                headroom=free - reserve - device)],
                    host=dict(required=host, available=available, reserve=ram_reserve, ple=parts["ple"]),
                    parts=dict(parts, scratch=scratch, checkpoint=checkpoint, floor_tokens=floor))
    except Unavailable as exc:
        return unknown(str(exc), source="quick")
    except (TypeError, KeyError, ValueError, OverflowError, AttributeError):
        return unknown("模型分区或硬件数据不足，无法粗估。", source="quick")
