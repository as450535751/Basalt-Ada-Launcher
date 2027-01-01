"""Basalt 启动器：硬件与引擎遥测（CPU / 内存 / 磁盘 / GPU / 引擎指标）。"""
from __future__ import annotations

from pathlib import Path

import json
import re
import shutil
import subprocess
import threading
import time

from . import gpu_policy
from .timings import count, number, percent, request_timings

try:
    import psutil
except Exception:      # noqa: BLE001 - 没有 psutil 时退回 ctypes
    psutil = None

CREATE_NO_WINDOW = 0x08000000

_lock = threading.Lock()
_state: dict = {
    "cpu_at": 0.0,
    "disk_at": 0.0,
    "disk_io": None,
    "cpu_pct": 0.0,
    "cpu_freq": 0.0,
    "mem_modules": None,
    "mem_modules_at": 0.0,
    "net_at": 0.0,
    "net_io": None,
}


def _run(args: list[str], timeout: float = 8.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, encoding="mbcs",
                              errors="replace", timeout=timeout, creationflags=CREATE_NO_WINDOW)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:      # noqa: BLE001
        return 1, str(exc)


# ---------- CPU ----------
def _cpu() -> dict:
    cores = psutil.cpu_count(logical=False) if psutil else None
    threads = psutil.cpu_count(logical=True) if psutil else None
    usage = 0.0
    freq = 0.0
    if psutil:
        if _state["cpu_at"] == 0.0:
            usage = float(psutil.cpu_percent(interval=0.12))     # 首次要有个采样窗口
            _state["cpu_at"] = time.time()
        else:
            usage = float(psutil.cpu_percent(interval=None))
        try:
            f = psutil.cpu_freq()
            freq = float(f.current) if f else 0.0
        except Exception:      # noqa: BLE001
            freq = 0.0
    import os
    return {
        "name": os.environ.get("PROCESSOR_IDENTIFIER", "CPU"),
        "cores": cores or (os.cpu_count() or 0),
        "threads": threads or (os.cpu_count() or 0),
        "usage": round(usage, 1),
        "freq_mhz": round(freq),
    }


# ---------- 内存 ----------
def _memory_modules() -> list:
    """内存条信息（WMI，缓存 5 分钟，放后台线程避免卡住轮询）。"""
    now = time.time()
    if _state["mem_modules"] is not None and now - _state["mem_modules_at"] < 300:
        return _state["mem_modules"]
    if _state["mem_modules"] is None and now - _state["mem_modules_at"] < 30:
        return []          # 后台还在查

    def worker():
        script = ("Get-CimInstance Win32_PhysicalMemory | "
                  "Select-Object Capacity,Speed,ConfiguredClockSpeed,Manufacturer,PartNumber | "
                  "ConvertTo-Json -Compress")
        code, out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=20)
        modules = []
        if code == 0 and out.strip():
            try:
                data = json.loads(out.strip())
                if isinstance(data, dict):
                    data = [data]
                for item in data:
                    modules.append({
                        "size_gib": round((item.get("Capacity") or 0) / 1024 ** 3, 0),
                        "speed": item.get("ConfiguredClockSpeed") or item.get("Speed") or 0,
                        "rated": item.get("Speed") or 0,
                        "manufacturer": (item.get("Manufacturer") or "").strip(),
                    })
            except Exception:      # noqa: BLE001
                modules = []
        with _lock:
            _state["mem_modules"] = modules
            _state["mem_modules_at"] = time.time()

    _state["mem_modules_at"] = now
    threading.Thread(target=worker, daemon=True).start()
    return []


def _memory() -> dict:
    total = used = available = 0
    if psutil:
        vm = psutil.virtual_memory()
        total, used, available = vm.total, vm.total - vm.available, vm.available
    else:
        import ctypes

        class MEMSTATUS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        stat = MEMSTATUS()
        stat.dwLength = ctypes.sizeof(MEMSTATUS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        total, available = stat.ullTotalPhys, stat.ullAvailPhys
        used = total - available
    return {
        "total": total,
        "used": used,
        "available": available,
        "percent": round((used / total) * 100, 1) if total else 0,
        "modules": _memory_modules(),
    }


# ---------- 磁盘 ----------
def _disk() -> dict:
    drive = (Path(__file__).resolve().parent.parent.drive or "C:") + "\\"
    total, used, free = shutil.disk_usage(drive)
    read_mb = write_mb = 0.0
    if psutil:
        try:
            io = psutil.disk_io_counters()
            now = time.time()
            with _lock:
                prev = _state["disk_io"]
                prev_at = _state["disk_at"]
                _state["disk_io"] = (io.read_bytes, io.write_bytes)
                _state["disk_at"] = now
            if prev and now - prev_at > 0.2:
                dt = now - prev_at
                read_mb = (io.read_bytes - prev[0]) / dt / 1024 ** 2
                write_mb = (io.write_bytes - prev[1]) / dt / 1024 ** 2
        except Exception:      # noqa: BLE001
            pass
    return {
        "drive": "C:",
        "total": total,
        "used": used,
        "free": free,
        "percent": round((used / total) * 100, 1) if total else 0,
        "read_mbps": round(max(read_mb, 0.0), 1),
        "write_mbps": round(max(write_mb, 0.0), 1),
    }


# ---------- GPU ----------
def smi_rows(output: str, columns: int):
    """Keep physical IDs even when a short row cannot contribute to a budget."""
    for line in output.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3 or not re.fullmatch("[0-9]{1,10}", parts[0]):
            continue
        # Older ten-column telemetry ends in integer fan speed, not a compute
        # capability like 8.9. A lost column can shift utilization into memory.used.
        if columns == 11 and len(parts) == 10 and re.fullmatch(r"[0-9]{1,2}|100", parts[-1]):
            parts.append("")
        if len(parts) != columns:
            parts[3:] = [""] * (columns - 3)
        yield parts


def vram_fields(total: str, used: str) -> dict:
    """Parse nvidia-smi whole MiB without converting a failed or fractional read to zero."""
    def mib(text):
        match = re.fullmatch(r"([0-9]{1,10})(?:\.0+)?", text)
        return int(match[1]) if match else None

    gpu = {"vram_total_mib": mib(total), "vram_used_mib": mib(used)}
    gpu["vram_total_mib"] = gpu_policy.capacity_mib(gpu)
    if gpu_policy.free_mib(gpu) is None:
        gpu["vram_used_mib"] = None
    return gpu


def _gpu() -> list:
    code, out = _run([
        "nvidia-smi",
        "--query-gpu=index,name,memory.total,memory.used,utilization.gpu,temperature.gpu,"
        "power.draw,power.limit,clocks.sm,fan.speed,compute_cap",
        "--format=csv,noheader,nounits",
    ], timeout=6)
    gpus = []
    if code != 0:
        return gpus
    for parts in smi_rows(out, 11):
        def num(i, cast=float):
            try:
                value = number(float(parts[i]))
                return cast(value) if value is not None else 0
            except (ValueError, OverflowError):
                return 0
        gpus.append({
            "index": int(parts[0]),
            "compute": parts[10],
            "name": parts[1],
            **vram_fields(parts[2], parts[3]),
            "util": num(4, int),
            "temp_c": num(5, int),
            "power_w": num(6),
            "power_limit_w": num(7),
            "clock_mhz": num(8, int),
            "fan_pct": num(9, int),
        })
    return gpus


# ---------- 网络 ----------
def _network() -> dict:
    """网卡吞吐（累计值与实时速率，psutil 不在时返回 0）。"""
    down = up = 0.0
    total_down = total_up = 0
    if psutil:
        try:
            io = psutil.net_io_counters()
            now = time.time()
            with _lock:
                prev = _state["net_io"]
                prev_at = _state["net_at"]
                _state["net_io"] = (io.bytes_recv, io.bytes_sent)
                _state["net_at"] = now
            total_down, total_up = io.bytes_recv, io.bytes_sent
            if prev and now - prev_at > 0.2:
                dt = now - prev_at
                down = max((io.bytes_recv - prev[0]) / dt / 1024 ** 2, 0.0)
                up = max((io.bytes_sent - prev[1]) / dt / 1024 ** 2, 0.0)
        except Exception:      # noqa: BLE001
            pass
    return {
        "down_mbps": round(down, 2),
        "up_mbps": round(up, 2),
        "total_down": total_down,
        "total_up": total_up,
        "available": bool(psutil),
    }


def snapshot() -> dict:
    """一次硬件快照（前端每 2 秒拉一次）。"""
    return {
        "at": time.time(),
        "cpu": _cpu(),
        "memory": _memory(),
        "disk": _disk(),
        "net": _network(),
        "gpus": _gpu(),
        "psutil": bool(psutil),
    }


# ---------- 引擎指标 ----------
def _parse_prometheus(text: str, model: str | None = None) -> dict:
    """把 /metrics 的文本指标收成 {name: sum}；直方图的 bucket 不收。"""
    out: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Optional millisecond timestamps come after the gauge, not in place of it.
        match = re.fullmatch(r"(basalt_\w+)(\{.*\})?\s+(\S+)(?:\s+-?\d+)?", line)
        if not match:
            continue
        name, labels, value = match.groups()
        if name.endswith("_bucket"):
            continue
        try:
            label = re.search(r'(?:\{|,)\s*model\s*=\s*("(?:[^"\\]|\\.)*")', labels or "")
            if model is not None and label and json.loads(label[1]) != model:
                continue
            measurement = number(float(value))
            if measurement is not None:
                out[name] = out.get(name, 0.0) + measurement
        except ValueError:
            continue
    return out


def engine_metrics(base_url: str, key: str, state: dict) -> dict:
    """引擎自带的监测数据：/v1/status + /metrics。

    0.7.1 的 /metrics 返回的是 JSON（老版本是 Prometheus 文本），两种都认。
    JSON 形态里还带 experts_map（每个专家住在哪一层），监测页的专家图用它。
    """
    import urllib.request
    import urllib.parse

    from .engine import _local_http

    status = state.get("live") or {}
    model = state.get("model")
    if not model or not state.get("loaded") or state.get("loading") or status.get("model") != model:
        return {}
    result: dict = {"status": status}

    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
        headers["x-api-key"] = key
    raw_text = ""
    try:
        query = urllib.parse.urlencode({"model": model})
        req = urllib.request.Request(f"{base_url}/metrics?{query}", headers=headers)
        with _local_http.open(req, timeout=2) as resp:
            raw_text = resp.read(4 * 1024 * 1024).decode("utf-8", "replace")
    except Exception:      # noqa: BLE001
        raw_text = ""

    try:
        return _model_metrics(raw_text, model, state, status)
    except (AttributeError, TypeError, ValueError, OverflowError, IndexError, KeyError):
        return result


def _last_metrics(last):
    """Only completed-request values. Never substitute them for a live gauge."""
    return {
        "last_decode_tps": last.get("decode_tps"),
        "prefill_tps": last.get("prompt_tps"),
        "prefill_ms": last.get("prefill_ms"),
        "prompt_tokens": last.get("prompt_tokens"),
        "reused_tokens": last.get("reused_tokens"),
        "input_tokens": last.get("input_tokens"),
        "ttft_ms": last.get("ttft_ms"),
        "ttft_source": last.get("ttft_source"),
        "draft_ok": last.get("drafts_ok"),
        "draft_total": last.get("drafts"),
        "prefix_hit": last.get("prefix_hit"),
        "expert_hit": last.get("expert_hit"),
    }


def _live_decode(gauge, phase, running, waiting):
    # Old versions can supply a gauge without phase or slots. Explicitly idle,
    # queued or reading snapshots must not contribute even a nonzero stale gauge.
    if running == 0 or (running is None and waiting and not phase):
        return None
    if phase not in ("", "generating", "decoding", "writing", "decode", "generate", "tg", "running"):
        return None
    value = number(gauge)
    return round(value, 1) if value is not None else None


def _model_metrics(raw_text, model, state, status):
    result = {"status": status}
    if (not model or state.get("loading") or state.get("loaded") is False
            or state.get("model", model) != model or status.get("model", model) != model):
        return result
    if raw_text.lstrip().startswith("{"):
        data = json.loads(raw_text)
        live = data.get("live") or {}
        totals = data.get("totals") or {}
        engine = data.get("engine") or {}
        phase = str(live.get("state") or status.get("state") or "").strip().lower()
        if (engine.get("model") != model or live.get("model", model) != model
                or phase in ("unloaded", "loading", "unloading", "failed", "sleeping")):
            return result
        slots = live.get("slots") or {}
        running = count(slots.get("active"))
        waiting = count(slots.get("queue_depth", live.get("queued")))
        reqs = data.get("requests") or []
        row = reqs[0] if isinstance(reqs, list) and reqs else {}
        if not isinstance(row, dict) or row.get("model", model) != model:
            row = {}
        last = request_timings(row, origin="requests[0]")
        result["experts_map"] = data["experts_map"] if isinstance(data.get("experts_map"), dict) else {}
        result["metrics"] = {
            **_last_metrics(last),
            "decode_tps": _live_decode(live.get("tok_s"), phase, running, waiting),
            "running": running, "waiting": waiting,
            "requests_total": count(totals.get("requests")),
            "gen_tokens_total": count(totals.get("written")),
            "expert_slots": count(engine.get("expert_slots")),
            "expert_total": count(engine.get("expert_total")),
            "max_context": count(engine.get("max_context")),
            "state": phase,
        }
        return result

    metrics = _parse_prometheus(raw_text, model)
    if not metrics or len(state.get("available", [])) > 1:
        return result

    def g(name):
        return number(metrics.get(f"basalt_{name}"))

    requests = count(g("request_duration_seconds_count"))
    latency_sum = g("request_duration_seconds_sum")
    running, waiting = count(g("requests_running")), count(g("requests_waiting"))
    prefill = g("prefill_tokens_per_second")
    phase = str(status.get("state") or "").strip().lower()
    if not phase and running == 1 and prefill:
        phase = "prefill"
    result["metrics"] = {
        **_last_metrics(status.get("last") or {}),
        "decode_tps": _live_decode(g("decode_tokens_per_second"), phase, running, waiting),
        "live_prefill_tps": prefill if running != 0 and phase not in ("idle", "queued", "waiting") else None,
        "idle": running == 0,
        "running": running, "waiting": waiting,
        "requests_total": requests,
        "avg_latency_s": round(latency_sum / requests, 2) if requests and latency_sum is not None else None,
        "cumulative": True,  # 草稿和前缀计数是累计值
        "draft_total": count(g("draft_tokens_total")),
        "draft_ok": count(g("draft_tokens_accepted_total")),
        "prefix_hit": percent(count(g("prefix_cache_hit_tokens_total")), count(g("prefix_cache_query_tokens_total"))),
        "gen_tokens_total": count(g("generated_tokens_total")),
        "expert_slots": count(g("expert_slots")),
        "max_context": (status.get("context") or {}).get("max_positions"),
        "state": phase,
    }
    return result
