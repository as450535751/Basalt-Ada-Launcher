"""只读服务快照。模型目录决定路由范围，状态页仅补充同名模型的信息。"""
from __future__ import annotations

import math
import re


def _obj(value):
    return value if isinstance(value, dict) else {}


def model_id(value) -> str:
    # 使用原始 ID 精确匹配，不能截断、去掉组织前缀或折叠大小写后路由。
    if isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and value.strip() == value:
        return value
    return ""


def _status(row):
    raw = row.get("status")
    return raw.get("value", "unknown") if isinstance(raw, dict) else raw


def _held(row):
    return (row.get("external_sleep") is True or _status(row) == "external_sleep"
            or _obj(row.get("status")).get("external_sleep") is True)


def _index(rows, *, status=False):
    """服务目录只认 id；部分版本的状态列表以 model 字段或模型名为键。"""
    if status and isinstance(rows, dict):
        rows = [dict(row, id=name) for name, row in rows.items()
                if isinstance(row, dict) and row.get("id", name) == name]
    result = {}
    for row in rows if isinstance(rows, list) else ():
        row = _obj(row)
        name = model_id(row.get("id", row.get("model") if status else None))
        if status and name != row.get("model", name):
            continue
        if name:
            # 重复 ID 无法唯一定位；保留一条不可选的提示。
            result[name] = row if name not in result else {
                "status": "ambiguous", "external_sleep": _held(row) or _held(result[name])}
    return result


def _version(status, health):
    for data in (status, health):
        engine = data.get("engine")
        for value in (engine, _obj(engine).get("version"), data.get("engine_version"),
                      _obj(data.get("build")).get("version"), data.get("version")):
            if not isinstance(value, str):
                continue
            match = re.fullmatch(r"(?:basalt(?:-ada)?\s+)?v?(\d{1,6}\.\d{1,6}\.\d{1,6}(?:-[a-z0-9.]{1,24})?)"
                                 r"(?:\s+\([a-f0-9]{6,40}\))?", value.strip(), re.I)
            if match:
                version = match[1].lower()
                variant = data.get("variant", _obj(engine).get("variant"))
                if re.search(r"-ada\.\d+$", version) or value.strip().lower().startswith("basalt-ada "):
                    variant = "ada"
                # Ada 的二进制也可能只报告基础版本。
                return version, variant if variant in ("ada", "official") else "unknown"
    return "", "unknown"


def _label(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,23}", value) else None


def _labels(values):
    if not isinstance(values, list):
        return None
    valid = list(dict.fromkeys(v for v in values if _label(v)))[:32]
    return valid if valid or not values else None


def _capabilities(row, status, health):
    kv = _obj(row.get("kv"))
    current = _label(_obj(row.get("basalt")).get("kv")) or _label(row.get("kv"))
    reasoning = _obj(row.get("reasoning"))
    efforts = _labels(reasoning.get("supported_efforts"))
    default = reasoning.get("default_effort")
    inputs = _labels(_obj(row.get("architecture")).get("input_modalities"))
    if inputs is None:
        inputs = _labels(row.get("input_modalities"))
    vision = _obj(status.get("vision"))
    enabled = vision.get("enabled", health.get("images"))
    available = vision.get("available")
    context = row.get("context_length", _obj(row.get("meta")).get("n_ctx"))
    return {
        "context": context if type(context) is int and context > 0 else None,
        "kv": current, "kv_supported": _labels(kv.get("supported")),
        "kv_default": _label(kv.get("default")), "kv_experimental": _labels(kv.get("experimental")),
        "input_modalities": inputs,
        "vision_enabled": enabled if type(enabled) is bool else None,
        "vision_available": available if type(available) is bool else None,
        "efforts": efforts, "default_effort": default if default in (efforts or []) else None,
    }


def _state(row, reports, resident):
    state = _status(row)
    sources = (row, *reports)
    if any(_status(r) == "ambiguous" for r in sources):
        return "unknown"
    if any(_status(r) in ("failed", "error") for r in sources):
        return "failed"
    if any(r.get("loading") is True or _status(r) in ("starting", "loading", "unloading") for r in sources):
        return "loading"
    if any(r.get("asleep") is True or _status(r) in ("asleep", "sleeping", "external_sleep") for r in sources):
        return "asleep"
    if state not in ("loaded", "unloaded", "ready", None):
        return "unknown"
    if state == "unloaded" or row.get("loaded") is False:
        return "ready" if state == "ready" else "unloaded"
    if resident or any(r.get("loaded") is True or _status(r) == "loaded" for r in sources):
        return "loaded"
    return "ready" if state == "ready" else "unloaded"


def _swapping(report, name):
    swap = report.get("swap")
    if not swap:
        return False
    ends = (_obj(swap).get("from"), _obj(swap).get("to"))
    return not any(model_id(end) for end in ends) or name in ends


def _numbers(data, fields):
    return {k: v for k, v in _obj(data).items() if k in fields and type(v) in (int, float)
            and 0 <= v <= 2**53 and math.isfinite(v)}


def _live(status, name):
    # /v1/status 在 Ada.3 始终返回 router.shown()，即使传了 model 参数。
    if not name or status.get("model") != name or status.get("loaded") is not True:
        return {}
    machine = _obj(status.get("machine"))
    timings = _obj(status.get("last_timings"))
    if timings.get("model", name) != name:
        timings = {}
    return {
        "state": _label(status.get("state")) or "",
        "uptime_s": _numbers(status, ("uptime_s",)).get("uptime_s"),
        "machine": {
            "gpu": _numbers(machine.get("gpu"), ("used_mib", "total_mib", "util_pct", "temp_c", "power_w")),
            "ram": _numbers(machine.get("ram"), ("used_gib", "total_gib")),
        },
        "context": _numbers(status.get("context"), ("native", "max_positions", "elastic_kv_ceiling")),
        "concurrency": _numbers(status.get("concurrency"), ("serving", "requested")),
        "vision": {k: v for k, v in _obj(status.get("vision")).items()
                   if k in ("available", "enabled") and type(v) is bool},
        "last_timings": _numbers(timings, (
            "predicted_per_second", "prompt_per_second", "prompt_ms", "prompt_n", "prompt_tokens",
            "reused", "cache_n", "predicted_n", "predicted_ms", "decode_ms", "decode_tok_s",
            "first_token_s", "first_token_ms", "ttft_s", "ttft_ms", "hit_rate",
            "draft_n", "draft_n_accepted", "drafts_offered", "drafts_accepted", "at")),
        "dialects": [d for d in status.get("dialects", []) if d in (
            "/v1/chat/completions", "/v1/messages", "/v1/responses")] if isinstance(status.get("dialects"), list) else [],
    }


def snapshot(health, rows, status, selected, target=""):
    """selected 是本地部署别名，target 是当前页面在该实例上指定的请求目标。"""
    catalog = _index(rows)
    status = _obj(status)
    if str(status.get("service", "basalt")).lower() != "basalt":
        status = {}
    version, variant = _version(status, health)
    reports = (health, status)
    # Ada 路由器有外部持有者时会拒绝所有请求（包括指向其他模型的请求）。
    detail = _index(status.get("models"), status=True)
    held = any(_held(r) for r in (*reports, *catalog.values(), *detail.values()))
    paused = any(r.get("paused") is True or _status(r) == "paused" for r in reports)
    residents = {n for r in reports if isinstance(r.get("loaded_models"), list)
                 for n in r["loaded_models"] if model_id(n)}

    def matches(report, name):
        return report.get("model") == name or (report.get("model") in (None, "") and len(catalog) == 1)

    states = {}
    load_allowed = {}
    for name, row in catalog.items():
        extra = detail.get(name, {})
        matched = [r for r in reports if matches(r, name)] + [extra]
        state = _state(row, matched, name in residents)
        if state not in ("failed", "unknown") and any(_swapping(r, name) for r in reports):
            state = "loading"
        latest = (extra, status) if matches(status, name) else (extra,)
        if state == "loaded" and any(r.get("loaded") is False or _status(r) == "unloaded" for r in latest):
            # 后读到的同名状态已卸载；不延用“已加载”时给出的发送许可。
            state = "unloaded"
        states[name] = state
        # 任一同名来源明确禁止按需加载时都要尊重。普通休眠还须有明确的自动恢复许可。
        policy = [row, *matched]
        load_allowed[name] = not any(r.get("auto_load") is False for r in policy) and (
            state != "asleep" or any(r.get("auto_load") is True and r.get("external_sleep") is False
                                     for r in policy))
    loaded = [n for n, s in states.items() if s == "loaded"]
    loading = [n for n, s in states.items() if s == "loading"]
    failed = [n for n, s in states.items() if s == "failed"]
    shown = model_id(health.get("model"))
    current = shown if shown in loaded else loaded[0] if len(loaded) == 1 else ""
    if target:
        focus = target  # 失效时保留选择，防止悄悄把待发请求转给另一模型。
    elif loaded:
        focus = selected if selected in loaded else current
    elif selected in states:
        focus = selected
    elif shown in states:
        focus = shown
    else:
        focus = next(iter(states)) if len(states) == 1 else ""

    def selectable(name, state):
        if held or paused:
            return False
        if state == "loaded":
            return True
        if loaded or state not in ("unloaded", "asleep", "ready") or (loading and state != "ready"):
            return False
        return load_allowed[name]

    models = [{"id": n, "state": s, "selectable": selectable(n, s)} for n, s in states.items()]
    available = [m["id"] for m in models if m["selectable"]]
    state = states.get(focus, "missing" if target else "choose" if states else "empty")
    if held or paused:
        state = "external_sleep" if held else "paused"
    request = focus if focus in available else ""
    active = focus if state == "loaded" else ""
    row = {**detail.get(focus, {}), **catalog[focus]} if focus in catalog else {}
    matched = status if focus and status.get("model") == focus else dict(detail.get(focus, {}), model=focus)
    caps = _capabilities(row, matched, health if shown and shown == focus else {})
    live = _live(matched, active)
    return {
        "service_version": version, "service_variant": variant,
        "model_states": models, "loaded_models": loaded, "current_model": current, "health_model": shown,
        "target_model": focus, "model_state": state, "request_model": request,
        "model": active, "loading": state == "loading", "external_sleep": held, "paused": paused,
        "available": available, "failed": failed,
        "capabilities": caps, "reported_context": caps["context"], "reported_kv": caps["kv"],
        "_live": dict(live, loaded=bool(active), model=active),
    }
