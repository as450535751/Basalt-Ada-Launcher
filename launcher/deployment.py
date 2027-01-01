"""只从同路径的 v2 部署提取启动字段；错误不携带文件内容或未知键名。"""
from __future__ import annotations

import json
from pathlib import Path

LIMIT = 1 << 20
EXCLUDED = {"host", "allowed_host", "web_host", "web_port", "lan", "listen_fd", "api_key",
            "api_key_file", "extra_args", "args", "command", "python", "engine_bin", "vision_exe",
            "password", "token", "secret", "auth", "credentials"}


class Invalid(ValueError):
    pass


def _uncomment(text):
    """引擎只认字符串外的 // 行注释。"""
    if "//" not in text:
        return text
    quoted = escaped = False
    parts = []
    for line in text.split("\n"):
        for i, char in enumerate(line):
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted and line.startswith("//", i):
                line = line[:i]
                break
        parts.append(line)
    return "\n".join(parts)


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Invalid("部署存在重复字段，请消除歧义")
    return result


def _section(raw, allowed):
    if not isinstance(raw, dict):
        raise Invalid("部署中的 server、engine 和模型条目必须是对象")
    values, seen = {}, set()
    ignored = unknown = 0
    for key, value in raw.items():
        name = key.strip().lower().replace("_", "-").removeprefix("--").replace("-", "_")
        if name in seen:
            raise Invalid("部署字段规范化后重复，请检查连字符和下划线")
        seen.add(name)
        if name in allowed:
            values[name] = value
        elif name in EXCLUDED:
            ignored += 1
        else:
            unknown += 1
    return values, ignored, unknown


def _extract(path, data, identity, fields, checked):
    if not isinstance(data, dict) or set(data) - {"version", "server", "engine", "models"}:
        raise Invalid("部署顶层字段不符合 v2 格式")
    version = data.get("version", 2)
    if type(version) is not int or version != 2:
        raise Invalid("仅支持版本 2 或省略版本的 v2 部署")
    models = data.get("models")
    if not isinstance(models, list) or not models:
        raise Invalid("部署缺少有效的 models 列表")
    server, excluded, unknown = _section(data.get("server", {}), {"port"})
    common, skipped, other = _section(data.get("engine", {}), fields - {"alias"})
    result = {}
    for item in models:
        if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not item["model"].strip():
            raise Invalid("部署中的模型路径缺失或条目不受支持")
        key = identity(str(path.parent / Path(item["model"]).expanduser()))
        if key in result:
            result[key] = None
            continue
        own, ignored, extra = _section(item, fields | {"model"})
        own.pop("model")
        errors, values, original = [], {}, {}
        if unknown + other + extra:
            errors.append(("deployment", f"有 {unknown + other + extra} 项不在支持列表中或位置错误，无法安全替换部署"))
        port = None
        if "port" in server:
            raw = server["port"]
            if str(raw).isascii() and str(raw).isdigit() and len(str(raw)) <= 5 and 1 <= int(raw) <= 65535:
                port = int(raw)
                original["port"] = raw
            else:
                if type(raw) in (int, bool):
                    original["port"] = raw
                errors.append(("port", "部署的 API 端口无效"))
        for name, raw in (common | own).items():
            if raw is None and name == "vision":
                raw = "off"
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                errors.append((name, "部署值为空"))
                continue
            try:
                values[name] = checked(name, raw)
                original[name] = raw
            except ValueError as exc:
                if type(raw) in (int, bool) or (isinstance(raw, list) and len(raw) <= 64
                                                and all(type(v) is int for v in raw)):
                    original[name] = raw
                errors.append((name, str(exc)))
        result[key] = dict(values=values, original=original, port=port, errors=errors,
                           ignored=excluded + skipped + ignored)
    return result


def read(path: Path, identity, fields, checked):
    try:
        with path.open("rb") as fh:
            raw = fh.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise Invalid("部署超过 1 MiB 读取上限")
        data = json.loads(_uncomment(raw.decode("utf-8-sig")), object_pairs_hook=_object)
        return _extract(path, data, identity, fields, checked), ""
    except FileNotFoundError:
        return {}, ""
    except Invalid as exc:
        return {}, str(exc)
    except (ValueError, OSError, RecursionError, RuntimeError):
        return {}, "部署无法读取或 JSON 格式错误，请检查 configs/basalt.json"
