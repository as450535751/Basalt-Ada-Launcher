"""启动参数：启动器默认值 → 同路径的本地部署 → 按模型保存的用户改动。"""
from __future__ import annotations

import os
import re
import shlex
import struct
from functools import lru_cache
from pathlib import Path

from . import deployment, gpu_policy, packinfo


NUMBERS = {
    "max_context": (1, 2147483647), "spec": (0, 16),
    "kv_resident": (0, 1048576), "resident_budget_gib": (0, 2147483647),
    "vram_reserve_mib": (0, 2147483647), "ram_reserve_mib": (0, 2147483647),
    "peer_reserve_mib": (0, 2147483647), "checkpoint_pool_mib": (0, 2147483647),
}
OPTIONS = {
    "kv": ("", "fp16", "fp8", "nvfp4", "int8", "q4_0", "k8v4", "k8v5", "zha"),
    "vision": ("off", "dynamic", "cpu"), "ple_io": ("", "direct", "ram"),
}
SWITCHES = {"fit_max_tokens", "resident_experts"}
FIELDS = set(NUMBERS) | set(OPTIONS) | SWITCHES | gpu_policy.FIELDS | {
    "alias", "expert_cache", "extra_args", "kv_pool",
}
OPTIONAL = {"vram_reserve_mib", "ram_reserve_mib", "checkpoint_pool_mib", "kv_resident",
            "resident_budget_gib", "peer_reserve_mib", "spec", "kv_pool", "resident_experts"}


def identity(path: str) -> str:
    return os.path.normcase(os.path.abspath(path)) if path else ""


def _family(text):
    name = re.sub("[^a-z0-9]", "", str(text).lower())
    if "museglimmer" in name or re.match(r"^muse(?:[-_ .]|$)", str(text), re.I):
        return "muse"
    if "qwen4" in name:
        return "qwen4"
    return ""


@lru_cache(maxsize=128)
def _pack_family(path, stamp, size):
    # 不按可编辑的服务别名推断；只读包头及有界的 meta 节。
    head = packinfo.read_head(path)
    meta = next((s for s in head["sections"] if s["name"] == "meta"), None)
    if meta and 0 < meta["size"] <= 8 << 20:
        parts = [Path(p) for p in head["part_paths"]]
        data = packinfo._read_section(parts, meta, head["version"])
        if isinstance(data, dict):
            kv = data.get("gguf_kv")
            arch = kv.get("general.architecture") if isinstance(kv, dict) else None
            if arch == "qwen4exp":
                # Flash-Next 也使用该架构；不执行模型自带的聊天模板。
                protocol = kv.get("tokenizer.chat_protocol") or kv.get("tokenizer.ggml.pre")
                return "qwen4" if protocol == "qwen4" else "qwen4exp"
            if arch:
                return _family(arch) or "unknown"
            return _family(data.get("architecture")) or _family(data.get("name"))
    return ""


def model_family(path):
    if path and path.lower().endswith(".basalt"):
        try:
            stat = Path(path).stat()
            family = _pack_family(path, stat.st_mtime_ns, stat.st_size)
            if family:
                return family, "metadata"
        except struct.error:
            return "unknown", "truncated"
        except (OSError, ValueError, IndexError, RecursionError, OverflowError):
            pass
    family = _family(Path(path).stem)
    return (family, "filename") if family else ("unknown", "unknown")


def number(value, name: str, low: int, high: int) -> int:
    if not re.fullmatch(r"[0-9]{1,10}", str(value)) or not low <= int(value) <= high:
        raise ValueError(f"{name} 需要 {low}–{high} 之间的整数")
    return int(value)


def extra_tokens(text: str) -> list[str]:
    try:
        args = shlex.split(text, posix=False)
    except ValueError as exc:
        raise ValueError("附加参数引号不完整") from exc
    reserved = {k.replace("_", "-") for k in FIELDS} | {
        "model", "config", "python", "host", "port", "api-key", "api-key-file", "allowed-host",
        "listen-fd", "engine-bin", "gpu-plan", "mock-engine",
    }
    for token in args:
        flag = token.strip('"\'').split("=", 1)[0].lower().replace("_", "-")
        if flag.startswith("--") and (flag[2:] in reserved or flag[2:].removeprefix("no-") in reserved):
            raise ValueError(f"{flag} 请通过对应设置修改，避免覆盖启动配置")
    return args


def panel_options(settings: dict, ui_port=None) -> dict:
    """解析实际命令中的网页选项。独立监听默认只在本机，不能继承 API 的 LAN 开关。"""
    args = extra_tokens(settings.get("extra_args") or "")
    options = {}
    for i, arg in enumerate(args):
        name, eq, value = arg.partition("=")
        if name not in ("--web-host", "--web-port", "--no-ui"):
            continue
        if name in options:
            raise ValueError(f"{name} 不能重复")
        if name == "--no-ui":
            if eq:
                raise ValueError("--no-ui 不接受参数")
            options[name] = True
        else:
            options[name] = (value if eq else args[i+1] if i+1 < len(args) else "").strip("\"'")
    if "--no-ui" in options:
        if len(options) > 1 or "--open" in args:
            raise ValueError("--no-ui 不能与 --web-port、--web-host 或 --open 合用")
        return {"mode": "off", "port": None}
    port = number(settings.get("port", 8080), "API 端口", 1, 65535)
    if "--web-port" not in options:
        if "--web-host" in options:
            raise ValueError("--web-host 需要指定 --web-port")
        return {"mode": "shared", "port": port, "host": "0.0.0.0" if settings.get("lan") else "127.0.0.1"}
    web = number(options["--web-port"], "网页控制台端口", 1, 65535)
    if web in (port, ui_port):
        raise ValueError("独立网页控制台端口不能与 API 或启动器界面相同")
    host = options.get("--web-host", "127.0.0.1")
    if host not in ("localhost", "127.0.0.1", "0.0.0.0"):
        raise ValueError("网页控制台请使用本机回环地址或 0.0.0.0")
    return {"mode": "split", "port": web, "host": "127.0.0.1" if host == "localhost" else host}


def checked(key, value):
    if key in gpu_policy.FIELDS:
        return gpu_policy.checked(key, value)
    if key in OPTIONAL and value in (None, ""):
        return None
    if key in SWITCHES:
        if type(value) is not bool:
            raise ValueError(f"{key} 需要 true 或 false")
        return value
    if key == "kv_pool":
        if value is True or value in ("on", "full"):
            return value
        if not re.fullmatch(r"[1-9][0-9]{0,11}[kKM]?", str(value)):
            raise ValueError("kv-pool 需要 on、full 或正整数（可带 k、M）")
        return value
    if key == "kv_resident" and value in ("host", "auto"):
        return value
    if key in NUMBERS:
        return number(value, key, *NUMBERS[key])
    if key == "vision":
        mode = str(value).strip().lower()
        if mode in OPTIONS["vision"]:
            return mode
        return number(mode, "视觉 GPU 编号", 0, 2147483647)
    if not isinstance(value, str) and key != "expert_cache":
        raise ValueError(f"{key} 需要文本")
    text = str(value).strip()
    if key in OPTIONS and text not in OPTIONS[key]:
        raise ValueError(f"{key} 选项无效")
    if key == "alias" and (text.startswith("--") or re.search(r"[\x00-\x1f\ud800-\udfff]", value)):
        raise ValueError("模型别名无效")
    if key == "expert_cache" and text not in ("", "auto"):
        return number(text, "专家缓存", 0, 2147483647)
    if key == "extra_args":
        extra_tokens(text)
    return text


def discover(rows: list, problems=None) -> dict:
    """一次扫描每份文件只读一次；跨扫描不缓存部署内容和错误。"""
    found, sources = {}, {}
    if problems is None:
        problems = {}
    for row in rows:
        path = row.get("path") if isinstance(row, dict) else None
        if not isinstance(path, str) or not path.lower().endswith(".basalt"):
            continue
        key = identity(path)
        config = Path(path).parent / "configs" / "basalt.json"
        if config not in sources:
            sources[config] = deployment.read(config, identity, FIELDS - {"extra_args"}, checked)
        entries, error = sources[config]
        if error:
            problems[key] = error
        elif key in entries:
            if entries[key] is None:
                problems[key] = "同一模型路径有多个部署条目，无法确定应继承的参数"
            elif Path(path).is_file():
                found[key] = dict(entries[key], path=path)
        elif entries:
            problems[key] = UNMATCHED
    return found


UNMATCHED = "部署中没有匹配此路径的模型，无法继承，请核对路径"
MISSING = "此前匹配的部署文件已缺失，请恢复 configs/basalt.json 后重试"


def _remember_deployments(settings):
    # 仅记已接受的本地路径。文件删除或移走后，不把丢失的参数当成全新配置。
    remembered = settings.get("deployed_models")
    if not isinstance(remembered, list):
        remembered = []
    known = {k for k in remembered if isinstance(k, str)}
    for name in ("last_model", "auto_model"):
        key = identity(settings.get(name))
        if key in settings["_local"]:
            known.add(key)
    settings["deployed_models"] = sorted(known)
    for name in ("last_model", "auto_model"):
        key = identity(settings.get(name))
        if key in known and key not in settings["_local"]:
            settings["_problems"].setdefault(key, MISSING)


def prepare(settings: dict, stored: dict, rows: list, defaults: dict, *, preview_path="") -> dict:
    previous = settings.get("last_model")
    problems = settings["_problems"] = {}
    local = settings["_local"] = discover([*rows, {"path": previous},
                                           {"path": settings.get("auto_model")}], problems)
    if not isinstance(settings.get("model_profiles"), dict):
        settings["model_profiles"] = {}
    if previous and "model_profiles" not in stored:
        # 旧版只有一份启动参数；仅把用户改过的部分留给当时选中的模型。
        custom = {k: settings[k] for k in FIELDS if settings[k] != defaults[k]}
        if custom:
            settings["model_profiles"][identity(previous)] = custom
            settings.update({k: defaults[k] for k in custom})
    if not previous and preview_path and any(isinstance(r, dict) and r.get("path") == preview_path for r in rows):
        # 尚未保存的首次选择仍在注册表中。部署移走也不能改选下一项或回退端口。
        settings["last_model"] = preview_path
    elif not previous and (local or problems):
        # 优先选择路径匹配的部署；没有可选部署时展示诊断。
        if local:
            settings["last_model"] = next(iter(local.values()))["path"]
        else:
            settings["last_model"] = next((r["path"] for r in rows if isinstance(r, dict)
                                          and isinstance(r.get("path"), str)
                                          and identity(r["path"]) in problems), "")
    _remember_deployments(settings)
    if settings.get("port_manual") is None:
        settings["port_manual"] = settings["port"] not in (None, "", 8080, "8080")
    if not settings["port_manual"]:
        settings["port"] = local.get(identity(settings["last_model"]), {}).get("port") or defaults["port"]
    return settings


def unresolved_port(settings):
    """部署无法确定端口时不连接回退端口；用户手动指定的地址仍可用。"""
    if settings.get("port_manual"):
        return False
    key = identity(settings.get("last_model"))
    entry = settings.get("_local", {}).get(key, {})
    return key in settings.get("_problems", {}) or any(k == "port" for k, _ in entry.get("errors", []))


def select(settings: dict, path: str | None = None, *, deployed=False) -> dict:
    path = settings.get("last_model", "") if path is None else path
    key = identity(path)
    local = settings.get("_local", {}).get(key, {})
    overrides = {} if deployed else settings.get("model_profiles", {}).get(key, {})
    out = dict(settings, last_model=path)
    problem = settings.get("_problems", {}).get(key)
    out["_unmatched"] = problem in (UNMATCHED, MISSING)
    out["model_family"], out["family_source"] = model_family(path)
    if not settings.get("port_manual") and "_local" in settings:
        # 自动启动的模型可能不同于运行页选项，不能借用后者的部署端口。
        out["port"] = local.get("port") or 8080
    if local:
        # 部署没给的可选字段留给引擎；没有部署时仍用启动器的默认值。
        out.update(dict.fromkeys(OPTIONAL))
        out.update(ple_io="", expert_cache="", gpu="0", gpu_mode="", gpu_share="", vision="off",
                   fit_max_tokens=False, kv="", max_context=8192, max_running=1, alias="")
        out.update(local["values"])
    elif out["model_family"] == "muse":
        # 无部署的稠密模型不套用启动器的 MoE 默认值。显式覆盖仍参与校验。
        out.update(ple_io="", resident_experts=None)
    out["_origin"] = local.get("original", {})
    out["_errors"] = [("deployment", problem)] if problem else local.get("errors", [])
    out["_gpu_errors"] = {k: v for k, v in {**out.get("_gpu_errors", {}), **dict(out["_errors"])}.items()
                          if k in gpu_policy.FIELDS and k not in overrides}
    out["_errors"] = [(k, v) for k, v in out["_errors"] if k not in gpu_policy.FIELDS or k not in overrides]
    out["_ignored"] = local.get("ignored", 0)
    out["_overrides"] = list(overrides)
    out.update({k: v for k, v in overrides.items() if k in FIELDS})
    out["alias"] = out.get("alias") or Path(path).stem
    out["profile_source"] = "部署无法识别" if problem else "configs/basalt.json" if local else "启动器默认参数"
    out["profile_modified"] = bool(overrides)
    out["suggested_port"] = local.get("port")
    return out


def update(settings: dict, incoming: dict, ui_port: int, *, reset=False, gpus=None) -> None:
    """在原始设置上应用增量。切换模型本身不复制上一份表单。"""
    changes = {k: checked(k, incoming[k]) for k in FIELDS.intersection(incoming)}
    if gpu_policy.FIELDS.intersection(changes):
        target = str(incoming.get("last_model") or "") if "last_model" in incoming else settings["last_model"]
        proposed = select(settings, target, deployed=reset)
        proposed.update(changes)
        proposed["_gpu_errors"] = {k: v for k, v in proposed["_gpu_errors"].items() if k not in changes}
        gpu_policy.resolve(proposed, gpus, target)
    if "port" in incoming:
        port = number(incoming["port"], "API 端口", 1, 65535)
        if port == ui_port:
            raise ValueError("API 端口不能与启动器界面端口相同")
        settings.update(port=port, port_manual=True)
    if "last_model" in incoming:
        settings["last_model"] = str(incoming["last_model"] or "")
    key = identity(settings["last_model"])
    if "last_model" in incoming:
        # 模型可能刚由目录扫描发现，还没有进入注册表。
        problems = settings.setdefault("_problems", {})
        problems.pop(key, None)
        local = settings.setdefault("_local", {})
        local.pop(key, None)
        local.update(discover([{"path": settings["last_model"]}], problems))
        _remember_deployments(settings)
        if not settings.get("port_manual"):
            settings["port"] = local.get(key, {}).get("port") or 8080
    if reset:
        settings["model_profiles"].pop(key, None)
    if not key:
        settings.update(changes)
    elif changes:
        base = select(settings, deployed=True)
        profile = settings["model_profiles"].setdefault(key, {})
        for name, value in changes.items():
            if ((name not in base["_gpu_errors"] and type(value) is type(base[name]) and value == base[name])
                    or (name == "alias" and not value)):
                profile.pop(name, None)
            else:
                profile[name] = value
    if "port" in incoming or "extra_args" in incoming:
        panel_options(select(settings), ui_port)


def external_model(settings: dict, alias: str) -> str:
    """按部署别名匹配，避免用下次启动的自定义别名错配外部服务。"""
    matches = []
    for row in settings.get("_local", {}).values():
        path = row["path"]
        if (row["values"].get("alias") or Path(path).stem) == alias:
            matches.append(path)
    if not matches:
        path = settings.get("last_model", "")
        if path and Path(path).stem == alias:
            return path
    return matches[0] if len(matches) == 1 else ""
