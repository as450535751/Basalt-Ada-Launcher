"""Single-model `basalt serve --gpu-plan`. Only the explicit POST action calls run()."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

from . import engine_runtime, privacy

MIB = 1 << 20
TIMEOUT = 30
OUTPUT_LIMIT = 1 << 20
_busy = threading.Lock()


class Unavailable(ValueError):
    """Only fixed, user-facing messages belong here."""


def unknown(reason: str, *, source="native", status="unknown") -> dict:
    return dict(source=source, status=status, reason=reason, cards=[], host=None)


def _fields(group: dict) -> dict:
    if not isinstance(group, dict):
        raise Unavailable("启动配置格式无效。")
    result = {}
    for key, value in group.items():
        if not isinstance(key, str) or key.replace("_", "-") in result:
            raise Unavailable("启动配置有重复或无效的参数名。")
        result[key.replace("_", "-")] = value
    return result


_NUMBERS = {
    "gpu": (0, 65535), "max-context": (1, 2**31 - 1), "max-running": (1, 64),
    "spec": (0, 32), "vram-reserve-mib": (0, 2**31 - 1),
    "ram-reserve-mib": (0, 2**31 - 1), "checkpoint-pool-mib": (0, 2**31 - 1),
    "resident-budget-gib": (0, 2**31 - 1), "expert-cache": (0, 2**31 - 1),
    "kv-resident": (0, 2**31 - 1),
}
_CHOICES = {
    "kv": ("fp16", "fp8", "int8", "nvfp4", "k8v4", "k8v5", "q4_0", "zha", "f32"),
    "ple-io": ("direct", "ram"), "vision": ("off", "cpu", "dynamic"),
    "kv-resident": ("host", "auto"), "expert-cache": ("auto",),
    "kv-pool": ("on", "full"),
}


def options(payload: dict, selected: str) -> dict:
    """Consume the final v2 config, never a client-supplied flag list or alias."""
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list) or len(models) != 1:
        raise Unavailable("预检要求一份只含所选模型的启动配置。")
    entry = _fields(models[0])
    if not selected or entry.get("model") != selected or Path(selected).suffix.lower() != ".basalt":
        raise Unavailable("模型与启动配置不一致，请重新选择。")
    common = _fields(payload.get("engine", {}))
    if any(k in common for k in ("model", "alias", "gpu", "fit-max-tokens")):
        raise Unavailable("模型与设备必须来自选中的模型条目。")
    values = {**common, **entry}
    for key in ("model", "alias", "fit-max-tokens"):
        values.pop(key, None)
    if values.get("gpu-mode") == "pool":
        raise Unavailable("pool 需要按副本分别规划，单模型预检不可用。")
    if "gpu-mode" in values or "gpu-share" in values:
        raise Unavailable("此预检只接受单卡配置。")
    gpu = values.get("gpu", 0)
    if isinstance(gpu, list) and len(gpu) == 1:
        gpu = gpu[0]
    if not re.fullmatch("[0-9]{1,5}", str(gpu)):
        raise Unavailable("请选择一张明确编号的显卡。")
    values["gpu"] = gpu
    if "max-context" not in values or "kv" not in values:
        raise Unavailable("缺少上下文或 KV 精度，无法按启动配置预检。")
    out = {}
    for key, value in values.items():
        if key == "resident-experts" and type(value) is bool:
            out[key] = value
        elif key == "kv-pool" and value is True:
            out[key] = "on"
        elif key == "kv-pool" and re.fullmatch("[1-9][0-9]{0,11}[kKM]?", str(value)):
            out[key] = str(value)
        elif key == "vision" and re.fullmatch("[0-9]{1,5}", str(value)):
            out[key] = str(value)
        elif key in _CHOICES and value in _CHOICES[key]:
            out[key] = value
        elif key in _NUMBERS and re.fullmatch("[0-9]{1,10}", str(value)):
            lo, hi = _NUMBERS[key]
            if not lo <= int(value) <= hi:
                raise Unavailable(f"{key} 超出预检范围。")
            out[key] = int(value)
        elif key in _NUMBERS or key in _CHOICES:
            raise Unavailable(f"{key} 不能转换为单卡规划参数。")
        else:
            raise Unavailable("配置含预检无法保留的引擎选项，请检查启动预览。")
    return out


def supported(folder: Path) -> bool:
    """Passive, fail-closed check: old servers may otherwise start a listener."""
    try:
        if not (folder / "bin/basalt.exe").is_file():
            return False
        with (folder / "serve/server.py").open(encoding="utf-8") as f:
            code = f.read(256 * 1024)
        with (folder / "data/flags.toml").open(encoding="utf-8") as f:
            table = f.read(512 * 1024)
        return (bool(re.search(r"(?m)^gpu-plan\.flag\s*=", table))
                and bool(re.search(r"""(?m)^\s*if\s+["']--gpu-plan["']\s+in\s+settings\[0\]\[3\]:\s*"""
                                   r"return\s+print_gpu_plan\(settings\)", code))
                and "def print_gpu_plan(" in code)
    except (OSError, UnicodeError):
        return False


def command(folder: Path, python: Path, selected: str, payload: dict) -> list[str]:
    opts = options(payload, selected)
    args = [str(folder.resolve() / "bin/basalt.exe"), "serve", "--model",
            str(Path(selected).resolve()), "--gpu-plan", "--python", str(python.resolve())]
    for key, value in opts.items():
        # The engine config reader emits no word for a false switch.
        if value is not False:
            args.append("--" + key)
            if value is not True:
                args.append(str(value))
    return args


def _stop_tree(proc):
    # serve launches a Python child which in turn calls the native planner.
    try:
        if os.name == "nt":
            taskkill = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
            subprocess.run([str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=3)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, KeyError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=2)


def _execute(args: list[str], folder: Path, timeout: float) -> tuple[int, bytes, bytes]:
    """Bound the time and the buffered output, including on malformed responses."""
    proc = subprocess.Popen(args, cwd=str(folder), env=engine_runtime.child_env(folder),
                            stdin=subprocess.DEVNULL, shell=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            start_new_session=os.name != "nt")
    buffers = [bytearray(), bytearray()]

    def drain(stream, buf):
        with stream:
            while chunk := stream.read(64 * 1024):
                if len(buf) <= OUTPUT_LIMIT:
                    buf.extend(chunk[:OUTPUT_LIMIT + 1 - len(buf)])

    readers = [threading.Thread(target=drain, args=pair, daemon=True)
               for pair in zip((proc.stdout, proc.stderr), buffers)]
    for thread in readers:
        thread.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_tree(proc)
        raise
    finally:
        for thread in readers:
            thread.join(timeout=1)
    if any(t.is_alive() for t in readers) or any(len(buf) > OUTPUT_LIMIT for buf in buffers):
        raise Unavailable("引擎规划输出过大或不完整。")
    return code, bytes(buffers[0]), bytes(buffers[1])


def _reason(text, fallback: str) -> str:
    if not isinstance(text, str) or not text.strip():
        return fallback
    text = privacy.console_line(text.strip())
    if (text == privacy.HIDDEN or re.search(r"[/\\@\x00-\x1f]|[A-Za-z0-9_]{36,}|\d{11,}", text)):
        return fallback
    return text[:320]


def _amount(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def parse(data, opts: dict, physical: int) -> dict:
    """The native protocol reports bytes. Missing data and zero have distinct meanings."""
    if not isinstance(data, dict):
        return unknown("引擎规划格式无效。")
    if data.get("error"):
        return unknown(_reason(data["error"], "引擎拒绝规划。"), status="error")
    memory = data.get("memory")
    if not isinstance(memory, dict):
        return unknown(_reason(data.get("memory_reason"), "引擎未提供此模型的内存规划。"))
    if memory.get("kv", opts["kv"]) != opts["kv"] or memory.get("context", opts["max-context"]) != opts["max-context"]:
        return unknown("引擎返回的上下文或 KV 精度不匹配。", status="expired")
    verdict = memory.get("verdict")
    if verdict not in ("fits", "ram", "no"):
        return unknown("引擎未提供可识别的规划结论。")
    cards = memory.get("cards")
    if not isinstance(cards, list) or len(cards) != 1 or not isinstance(cards[0], dict):
        if verdict == "no":
            return unknown(_reason(memory.get("why"), "引擎拒绝启动。"), status="no")
        return unknown("引擎未提供单卡显存明细。")
    raw = cards[0]
    selection = data.get("cards")
    if selection is not None:
        if not isinstance(selection, list) or len(selection) != 1 or not isinstance(selection[0], dict):
            return unknown("引擎选卡信息不完整。")
        smi = selection[0].get("smi")
        if smi is not None and (type(smi) is not int or smi not in (-1, physical)):
            return unknown("引擎返回的显卡已变化。", status="expired")
    if (raw.get("device", 0) != 0 or raw.get("role", "main") != "main"
            or raw.get("visible", opts["gpu"]) != opts["gpu"]):
        return unknown("引擎返回的主卡不匹配。", status="expired")
    free, total, used, reserve = (_amount(raw.get(k)) for k in ("free", "total", "used", "reserve"))
    headroom = None
    if None not in (free, used, reserve) and ("total" not in raw or (total and free <= total)):
        headroom = free - used - reserve
    host = memory.get("host")
    host = host if isinstance(host, dict) else {}
    required, available = _amount(host.get("total")), _amount(host.get("available"))
    reason = _reason(memory.get("why"), "引擎拒绝启动。" if verdict == "no" else "")
    if verdict != "no" and (headroom is None or required is None or available is None):
        verdict, reason = "unknown", "引擎返回的显存或主存数据不完整。"
    notes = ["按当前空闲显存规划，未假设运行中的服务会释放显存。"]
    if opts.get("vision") not in (None, "dynamic", "off"):
        notes.append("视觉独立进程的额外占用未知。")
    return dict(source="native", status=verdict, reason=reason, notes=notes,
                cards=[dict(index=physical, free=free, used=used, reserve=reserve, headroom=headroom)],
                host=dict(required=required, available=available, ple=_amount(host.get("ple"))))


def run(folder: Path, python: Path, selected: str, payload: dict, physical: int, *, manual=False) -> dict:
    if manual is not True:
        return unknown("请手动点击引擎预检。")
    if not _busy.acquire(blocking=False):
        return unknown("另一项预检仍在运行，请稍后重试。", status="busy")
    try:
        if engine_runtime.busy(folder):
            return unknown("正在准备引擎运行环境，完成后请重试。", status="busy")
        if not supported(folder):
            return unknown("无法确认此引擎支持 serve --gpu-plan。")
        if not Path(selected).is_file() or not python.is_file():
            return unknown("所选模型或服务端 Python 不可用。")
        args = command(folder, python, selected, payload)
        code, out, err = _execute(args, folder, TIMEOUT)
        try:
            text = out.decode("utf-8-sig").strip()
            try:
                data = json.loads(text)
            except ValueError:
                data = json.loads(text.splitlines()[-1])
        except (ValueError, IndexError, RecursionError):
            data = None
        if code:
            reason = data.get("error") if isinstance(data, dict) else None
            for line in reversed(err.decode("utf-8", "replace").splitlines()):
                if "error: " in line:
                    reason = reason or line.split("error: ", 1)[1]
                    break
            return unknown(_reason(reason, f"引擎预检失败（退出码 {code}）。"), status="error")
        return parse(data, options(payload, selected), physical)
    except Unavailable as exc:
        return unknown(str(exc))
    except subprocess.TimeoutExpired:
        return unknown(f"引擎预检超时（{TIMEOUT} 秒）。", status="timeout")
    except (OSError, subprocess.SubprocessError, ValueError):
        return unknown("无法执行引擎预检，请检查本地引擎和 Python。", status="error")
    finally:
        _busy.release()
