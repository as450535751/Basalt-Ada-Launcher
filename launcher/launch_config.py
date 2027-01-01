"""将选中的模型设置解析一次，生成预览、差异和实际交给引擎的同一份配置。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import gpu_policy, profiles

KV = {
    "muse": ("fp16", "fp8", "int8", "nvfp4", "zha"),
    "qwen4": ("fp16", "int8", "nvfp4", "k8v4", "k8v5"),
}
KV["qwen4exp"] = KV["qwen4"]
MODEL = ("alias", "gpu", "gpu_mode", "gpu_share", "max_context", "max_running",
         "fit_max_tokens", "kv", "kv_pool", "vision")
ENGINE = ("kv_resident", "spec", "ple_io", "resident_experts", "resident_budget_gib",
          "expert_cache", "peer_reserve_mib", "vram_reserve_mib", "ram_reserve_mib",
          "checkpoint_pool_mib")


def _constraints(v, family, policy):
    cards = policy.cards if policy and policy.cards else v["gpu"].split(",")
    mode = v["gpu_mode"]
    counts = str(v["max_running"]).split(",")
    if mode == "tensor" and not policy and (len(cards) != 2 or family != "qwen4" or v["gpu_share"]):
        yield "gpu_mode", "此版本仅为明确识别的双卡 Qwen4 保留 tensor"
    if v["peer_reserve_mib"] is not None and mode != "peer":
        yield "peer_reserve_mib", "副卡预留仅适用于 peer，请清空或检查部署"
    kv, resident, spec = v["kv"], v["kv_resident"], v["spec"]
    if family in KV and kv and kv not in KV[family]:
        yield "kv", "此模型不支持该 KV 精度"
    if family == "muse":
        if resident not in (None, 0, "host", "auto"):
            yield "kv_resident", "Muse 只支持引擎默认、0、host 或 auto"
        if mode == "peer":
            yield "gpu_mode", "Muse 没有可分配给 peer 的专家，请明确选择 split"
        if v["vision"] not in ("off", "dynamic"):
            yield "vision", "Muse 视觉仅支持 off 或 dynamic"
        for field in ("ple_io", "resident_experts", "resident_budget_gib", "expert_cache"):
            if v[field] not in (None, "") and v[field] is not False:
                yield field, "Muse 为稠密模型，不使用专家参数"
        if kv == "zha" and (len(cards) != 1 or counts != ["1"] or spec not in (0, 1)
                            or resident not in (0, None)):
            yield "kv", "Muse zha 需单卡、单槽、关闭投机且不指定 host 或 auto"
    if family in ("muse", "qwen4") and v["max_context"] > 1048576:
        yield "max_context", "此模型最大上下文为 1048576"
    if family in ("qwen4", "qwen4exp"):
        minimum = max(20480, (spec or 0) * 2056)
        if resident not in (None, 0) and (not isinstance(resident, int) or resident < minimum):
            yield "kv_resident", f"Qwen4 允许默认、0 或至少 {minimum} cells（按 spec 计算）"
        if kv == "k8v5" and (len(cards) != 1 or resident not in (None, 0)):
            yield "kv", "k8v5 仅支持单卡且不支持流式 KV 驻留"


def _section(values, fields):
    return {key.replace("_", "-"): values[key] for key in fields if values[key] not in (None, "")}


def review(selected: dict, path: str, *, gpus=None) -> dict:
    """输入 profiles.select(...) 的结果。errors 非空时禁止生成可执行配置。"""
    family = selected.get("model_family") or profiles.model_family(path)[0]
    original = selected.get("_origin", {})
    overrides = set(selected.get("_overrides", []))
    if selected.get("port_manual"):
        overrides.add("port")
    problems = dict(selected.get("_errors", ()))
    problems.update(selected.get("_gpu_errors", {}))
    warnings, blockers = [], []
    if selected.get("family_source") == "truncated":
        problems["model"] = "模型分卷表不完整，请检查启动卷后重试"
    if selected.get("_ignored"):
        warnings.append("已排除部署中的认证、监听或命令类选项；网络与附加参数仅使用启动器设置。")
    values = {}
    for field in ("port", *MODEL, *ENGINE):
        try:
            raw = selected.get(field)
            if field == "alias":
                raw = raw or Path(path).stem
            if field == "port":
                values[field] = profiles.number(raw, "API 端口", 1, 65535)
            else:
                values[field] = profiles.checked(field, raw)
        except ValueError as exc:
            problems[field] = str(exc)
    policy = None
    if not problems:
        if values["gpu_mode"] == "tensor" and gpus is None:
            blockers.append("tensor 已保留供预览。双卡能力和模型包类型尚未验证，禁止启动或替换运行实例。")
        else:
            try:
                policy = gpu_policy.resolve({**selected, **values}, gpus, path)
            except gpu_policy.GpuError as exc:
                problems["gpu"] = str(exc)
        problems.update(_constraints(values, family, policy))
    try:
        profiles.panel_options(selected)
    except ValueError as exc:
        problems["extra_args"] = str(exc)
    if values.get("gpu_mode"):
        warnings.append("已保留卡序。引擎配置检查不验证可见设备、显卡能力和模型包是否支持该模式。")
    if family == "qwen4exp":
        warnings.append("模型元数据只确认了 qwen4exp 架构，未确认 Qwen4 协议。")
    if family == "unknown":
        warnings.append("未识别模型架构，仅检查通用字段；请核对 KV 和专家参数。")
    elif selected.get("family_source") == "filename":
        warnings.append("模型类型由文件名推断，请确认与模型包一致。")
    rows = []
    for name in dict.fromkeys(("port", *MODEL, *ENGINE, *problems)):
        source = ("unsupported" if name in problems else "override" if name in overrides
                  else "inherited" if name in original else "default")
        rows.append({"field": name, "source": source, "original": original.get(name),
                     "value": values.get(name) if source != "unsupported" else None,
                     "reason": problems.get(name, "")})
    payload = None
    if not problems:
        server = {"host": "127.0.0.1", "port": values["port"]}
        if selected.get("lan"):
            server.update({"host": "0.0.0.0", "allowed-host": ["*"]})
        payload = {"version": 2, "models": [{"model": path, **_section(values, MODEL)}],
                   "engine": _section(values, ENGINE), "server": server}
    # 确认只对当前展示的配置有效；不包括任何认证字段或文件原文。
    snapshot = [payload, rows, warnings, blockers, family, selected.get("engine_dir"), selected.get("python"),
                selected.get("extra_args")]
    revision = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return dict(preview=payload, revision=revision, rows=rows, warnings=warnings, launch_blockers=blockers,
                gpu_error="；".join(v for k, v in problems.items() if k in gpu_policy.FIELDS or
                                   (k == "deployment" and "重复" in v)),
                unmatched=bool(selected.get("_unmatched")), port_unresolved=profiles.unresolved_port(selected),
                errors=[f"{key.replace('_', '-')}：{text}" for key, text in problems.items()],
                needs_confirmation=bool(overrides or selected.get("_ignored") or values.get("gpu_mode")
                                        or selected.get("extra_args") or selected.get("lan")),
                kv_options=KV.get(family, profiles.OPTIONS["kv"][1:]))


def payload(selected, path, *, gpus=None):
    if selected.get("profile_review", {}).get("errors"):
        raise ValueError("配置预览未通过，无法生成启动文件")
    report = review(selected, path, gpus=gpus)
    if report["gpu_error"]:
        raise gpu_policy.GpuError(report["gpu_error"])
    if report["errors"]:
        raise ValueError("；".join(report["errors"]))
    return report["preview"]
