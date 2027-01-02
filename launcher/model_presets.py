"""Named, per-model snapshots of the editable launch fields, without network or CLI settings."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time

from . import launch_config, profiles, settings as cfg
from .timings import number, request_timings


FIELDS = (*launch_config.MODEL, *launch_config.ENGINE)
FORMAT = "basalt-launcher/model-preset/1"
LAST = "last-good"
MAX_PRESETS = 32
MAX_IMPORT = 16384


class Changed(ValueError):
    """The client has to inspect the new selection before writing again."""


def _digest(value):
    # JSON also distinguishes the two forms of kv_pool (true and 1).
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _file(path):
    return cfg.DATA_DIR / "model-presets" / (_digest(profiles.identity(path)) + ".json")


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 48 or not value.isprintable():
        raise ValueError("方案名须为 1 至 48 个可显示字符")
    return value.strip()


def _values(raw):
    if not isinstance(raw, dict) or raw.keys() - set(FIELDS):
        raise ValueError("方案包含不允许的参数")
    out = {}
    for key, value in raw.items():
        if (type(value) not in (str, bool, int, type(None)) or
                isinstance(value, str) and (len(value) > 512 or not value.isprintable()) or
                (value is None and key not in profiles.OPTIONAL) or
                (type(value) is bool and key not in (*profiles.SWITCHES, "kv_pool"))):
            raise ValueError("方案参数类型或长度无效")
        out[key] = profiles.checked(key, value)
    return out


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("方案文件包含重复字段")
        result[key] = value
    return result


def _import(text):
    if not isinstance(text, str) or len(text.encode('utf-8')) > MAX_IMPORT:
        raise ValueError("方案文件不能超过 16 KiB")
    try:
        doc = json.loads(text.removeprefix('\ufeff'), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("请使用有效且无重复字段的方案 JSON") from None
    if (not isinstance(doc, dict) or set(doc) != {"format", "name", "overrides"}
            or doc["format"] != FORMAT):
        raise ValueError("无法识别方案格式或版本")
    _name(doc["name"])
    return _values(doc["overrides"])


def _export(row):
    # The native WebView disables downloads. Only write a new file in the launcher's
    # export directory. A preset name never becomes a path or a command argument.
    document = dict(format=FORMAT, name=row["name"], overrides=row["overrides"])
    content = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode('utf-8')
    if len(content) > MAX_IMPORT:
        raise ValueError("方案文件不能超过 16 KiB")
    folder = cfg.DATA_DIR / 'preset-exports'
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve() != cfg.DATA_DIR.resolve() / folder.name:
        raise OSError("invalid export directory")
    name = f"basalt-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}.json"
    path = folder / name
    with path.open('xb') as out:
        out.write(content)
    return {"file": name}


def _read(path):
    try:
        file = _file(path)
        if file.stat().st_size > 2 << 20:
            raise ValueError
        data = json.loads(file.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
        if (not isinstance(data, dict) or set(data) != {"version", "items", "good", "samples"}
                or data["version"] != 1 or not isinstance(data["items"], list)
                or len(data["items"]) > MAX_PRESETS or not isinstance(data["samples"], list)):
            raise ValueError
        ids, names = set(), set()
        for row in data["items"]:
            if (set(row) != {"id", "name", "overrides"} or not re.fullmatch(r"[0-9a-f]{16}", row["id"])
                    or row["id"] in ids or _name(row["name"]).casefold() in names):
                raise ValueError
            ids.add(row["id"])
            names.add(row["name"].casefold())
            row["overrides"] = _values(row["overrides"])
        good = data["good"]
        if good is not None:
            if set(good) != {"overrides", "values", "at"} or not number(good["at"]):
                raise ValueError
            good["overrides"] = _values(good["overrides"])
            good["values"] = _values(good["values"])
            if set(good["values"]) != set(FIELDS):
                raise ValueError
        for sample in data["samples"]:
            if (not isinstance(sample, dict) or set(sample) != {"signature", "at", "engine", "decode_tps",
                    "prompt_tps", "ttft_ms", "input_tokens", "decode_tokens"} or
                    not re.fullmatch(r"[0-9a-f]{64}", sample["signature"]) or
                    not re.fullmatch(r"[a-zA-Z0-9_.+ -]{0,64}", sample["engine"]) or
                    any(v is not None and number(v) is None for k, v in sample.items()
                        if k not in ("signature", "engine"))):
                raise ValueError
        return data
    except FileNotFoundError:
        return {"version": 1, "items": [], "good": None, "samples": []}
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("方案库损坏或版本不兼容，已保留原文件") from None


def _revision(data):
    # Performance updates do not invalidate a form waiting for confirmation.
    return _digest([data["items"], data["good"]])


def _signature(values, selected):
    return _digest([values, selected.get("extra_args", ""), selected.get("engine_dir", "")])


def capture(selected):
    """Freeze what actually started, before the user can edit the next run."""
    path = selected["last_model"]
    values = _values({k: selected.get(k) for k in FIELDS})
    overrides = {k: values[k] for k in selected.get("_overrides", ()) if k in FIELDS}
    return {"path": path, "overrides": overrides, "values": values, "signature": _signature(values, selected)}


def record(launch, status, *, ready):
    """Caller has matched the listener, instance and loaded alias. Never persist request bodies."""
    path = launch["path"]
    with cfg.LOCK:
        data = _read(path)
        if ready:
            data["good"] = dict(values=launch["values"], overrides=launch["overrides"], at=int(time.time()))
        raw = status.get("last_timings")
        sample = None
        if isinstance(raw, dict) and raw.get("model", status["model"]) == status["model"]:
            timings = request_timings(raw, origin="last_timings")
            activity = status.get("activity")
            at = timings["at"] or (number(activity.get("last_request_at")) if isinstance(activity, dict) else None)
            if at and any(timings[k] is not None for k in ("decode_tps", "prompt_tps", "ttft_ms")):
                version = status.get("engine")
                sample = {k: timings[k] for k in ("decode_tps", "prompt_tps", "ttft_ms", "input_tokens", "decode_tokens")}
                sample.update(signature=launch["signature"], at=at,
                              engine=version if isinstance(version, str) and re.fullmatch(r"[a-zA-Z0-9_.+ -]{1,64}", version) else "")
        if sample and sample not in data["samples"]:
            # One busy configuration must not immediately evict every other scheme's measurements.
            recent = [s for s in data["samples"] if s["signature"] == sample["signature"]]
            if len(recent) >= 5:
                data["samples"].remove(recent[-1])
            data["samples"] = [sample, *data["samples"][:159]]
        elif not ready:
            return
        cfg._write_json(_file(path), data)


def _replace(settings, overrides):
    key = profiles.identity(settings["last_model"])
    items = dict(settings["model_profiles"])
    # Commands stay local to the model. Resetting a preset must not drop its separate web port.
    saved = items.get(key, {})
    items[key] = {**{k: v for k, v in saved.items() if k not in FIELDS}, **overrides}
    return dict(settings, model_profiles=items)


def _apply(settings, overrides):
    """Write only the model settings and any required legacy migration, retaining unknown keys."""
    stored = cfg.read_stored() if cfg.SETTINGS_FILE.exists() else {}
    if cfg.settings_stamp() != settings["_settings_stamp"]:
        raise Changed("模型参数或方案已变化，请刷新后重试")
    if "model_profiles" not in stored or "fit_max_tokens" not in stored:
        # cfg.load already moved old form values into the original model's overrides and
        # converted the legacy empty-zero sentinels. Don't perform that migration twice.
        for key in profiles.FIELDS.intersection(stored) | {"fit_max_tokens"}:
            stored[key] = settings[key]
    stored.update(model_profiles=_replace(settings, overrides)["model_profiles"],
                  last_model=settings["last_model"], deployed_models=settings["deployed_models"])
    cfg._write_json(cfg.SETTINGS_FILE, stored)


def _last(settings, good):
    # Preserve inheritance while the deployment is unchanged. If the base has drifted,
    # restore the exact previously working values and make the resulting overrides visible.
    base = profiles.select(settings, deployed=True)
    return {k: v for k, v in good["values"].items() if k in good["overrides"] or
            type(base.get(k)) is not type(v) or base.get(k) != v or k in base["_gpu_errors"]}


def _report(settings, values, gpus):
    candidate = profiles.select(_replace(settings, values))
    review = launch_config.review(candidate, candidate["last_model"], gpus=gpus)
    return candidate, review


def _validate(report):
    problems = report["errors"] + report["launch_blockers"]
    if problems:
        raise ValueError("；".join(problems[:3]))


def snapshot(settings, gpus):
    path = settings.get("last_model")
    if not path:
        raise ValueError("请先选择模型")
    with cfg.LOCK:
        data = _read(path)
    current = profiles.select(settings)
    active = launch_config.review(current, path, gpus=gpus)
    rows = []
    items = list(data["items"])
    if data["good"]:
        items.append(dict(id=LAST, name="上次成功启动", overrides=_last(settings, data["good"]), at=data["good"]["at"]))
    for item in items:
        candidate, review = _report(settings, item["overrides"], gpus)
        problems = review["errors"] + review["launch_blockers"]
        fields = [r for r in review["rows"] if r["field"] in FIELDS]
        signature = _signature({r["field"]: r["value"] for r in fields}, candidate)
        history = [{k: v for k, v in s.items() if k != "signature"} for s in data["samples"]
                   if not problems and s["signature"] == signature]
        rows.append({"name": item["name"], "id": item["id"], "at": item.get("at"),
                     "same": not problems and review["revision"] == active["revision"],
                     "fields": [[r["field"], r["value"], r["source"]] for r in fields],
                     "errors": problems, "history": history})
    return dict(path=path, revision=_revision(data), profile_revision=active["revision"], items=rows)


def change(action, body, gpus):
    """Atomically change either the library OR the next-start profile, never the process."""
    required = {"create": {"name"}, "rename": {"id", "name"}, "overwrite": {"id"}, "delete": {"id"},
                "import": {"name", "document"}, "export": {"id"}, "apply": {"id"}}
    if action not in required or set(body) != required[action] | {"path", "revision", "profile_revision"}:
        raise ValueError("方案操作参数无效")
    with cfg.LOCK:
        if cfg.SETTINGS_FILE.exists():
            cfg.read_stored()  # do not overwrite unreadable settings with defaults
        settings = cfg.load()
        path = settings.get("last_model")
        if not path or path != body["path"]:
            raise Changed("所选模型已改变，请刷新后重试")
        data = _read(path)
        current = profiles.select(settings)
        active = launch_config.review(current, path, gpus=gpus)
        if _revision(data) != body["revision"] or active["revision"] != body["profile_revision"]:
            raise Changed("模型参数或方案已变化，请刷新后重试")
        rows = data["items"]
        row = next((item for item in rows if item["id"] == body.get("id")), None)
        if action == "apply" and body["id"] == LAST and data["good"]:
            row = {"id": LAST, "overrides": _last(settings, data["good"])}
        if "id" in body and row is None:
            raise Changed("方案不存在，请刷新后重试")
        if "name" in body:
            name = _name(body["name"])
            if any(other is not row and other["name"].casefold() == name.casefold() for other in rows):
                raise ValueError("此模型已有同名方案")
        if action == "export":
            return _export(row)
        if action == "apply":
            _validate(_report(settings, row["overrides"], gpus)[1])
            _apply(settings, row["overrides"])
            return {"id": row["id"]}
        if action == "delete":
            rows.remove(row)
        elif action == "rename":
            row["name"] = name
        else:
            if action == "import":
                values = _import(body["document"])
                _validate(_report(settings, values, gpus)[1])
            else:
                _validate(active)
                values = capture(current)["overrides"]
            if action == "overwrite":
                row["overrides"] = values
            else:
                if len(rows) >= MAX_PRESETS:
                    raise ValueError("每个模型最多保存 32 套方案")
                row = dict(id=secrets.token_hex(8), name=name, overrides=values)
                rows.append(row)
        cfg._write_json(_file(path), data)
        return {"id": row["id"] if action != "delete" else ""}
