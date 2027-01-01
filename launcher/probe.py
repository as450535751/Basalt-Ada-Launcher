"""Basalt 启动器：环境检测（显卡、依赖、端口、模型文件、链路）。"""
from __future__ import annotations

import ctypes
import os
import platform
import re
import subprocess
from pathlib import Path

from . import engine as eng
from . import engines
from . import gpu_policy
from . import fixers
from . import models as mod
from . import pyenv
from . import releases
from . import settings as cfg
from . import telemetry

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _run(args: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, creationflags=CREATE_NO_WINDOW)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except FileNotFoundError:
        return 127, "命令不存在"
    except subprocess.TimeoutExpired:
        return 124, "超时"
    except OSError as exc:
        return 1, str(exc)


def memory_info() -> dict:
    """物理内存（不依赖 psutil）。"""
    total = available = 0
    if os.name == "nt":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            total = stat.ullTotalPhys
            available = stat.ullAvailPhys
    return {"total": total, "available": available}


def gpu_list() -> list[dict]:
    code, out = _run([
        "nvidia-smi",
        "--query-gpu=index,name,memory.total,memory.used,compute_cap,driver_version,temperature.gpu,utilization.gpu",
        "--format=csv,noheader,nounits",
    ], timeout=8)
    gpus: list[dict] = []
    if code != 0:
        return gpus
    for parts in telemetry.smi_rows(out, 8):
        try:
            gpus.append({
                "index": int(parts[0]),
                "name": parts[1],
                **telemetry.vram_fields(parts[2], parts[3]),
                "compute": parts[4],
                "driver": parts[5],
                "temp_c": int(float(parts[6])) if parts[6].isdigit() else 0,
                "util": int(float(parts[7])) if parts[7].isdigit() else 0,
            })
        except (ValueError, OverflowError):
            continue
    return gpus


def cpu_name() -> str:
    return platform.processor() or os.environ.get("PROCESSOR_IDENTIFIER", "未知 CPU")


def avx512() -> bool | None:
    """从注册表/环境推断不了，改用引擎日志里的警告判断；这里返回 None 表示未知。"""
    return None


def cuda_info(engine: Path) -> dict:
    """CUDA 环境：驱动自带的 CUDA 版本、工具包版本、运行时 DLL。"""
    result = {"driver_cuda": "", "driver": "", "toolkit": "", "runtime_dll": False,
              "cublas": False, "cublas_dir": ""}
    code, out = _run(["nvidia-smi"], timeout=10)
    if code == 0:
        # 驱动版本行有两种写法：CUDA Version: 13.5 / CUDA UMD Version: 13.5
        match = re.search(r"CUDA[^:\n]{0,24}Version:\s*([\d.]+)", out)
        if match:
            result["driver_cuda"] = match.group(1)
        match = re.search(r"(?:KMD|Driver) Version:\s*([\d.]+)", out)
        if match:
            result["driver"] = match.group(1)
    code, out = _run(["nvcc", "--version"], timeout=15)
    if code == 0:
        match = re.search(r"release ([\d.]+)", out)
        if match:
            result["toolkit"] = match.group(1)
    dll = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvcuda.dll"
    result["runtime_dll"] = dll.exists()
    try:
        found = fixers.find_cublas_dir(engine)
        result["cublas"] = bool(found)
        result["cublas_dir"] = str(found) if found else ""
    except Exception:      # noqa: BLE001
        result["cublas"] = False
        result["cublas_dir"] = ""
    return result


def _item(key: str, title: str, status: str, detail: str, hint: str = "",
          action: dict | None = None) -> dict:
    item = {"key": key, "title": title, "status": status, "detail": detail, "hint": hint}
    if action:
        item["action"] = action
    return item


def scan_paths(settings: dict) -> list:
    """扫描路径：引擎目录、自动探测到的 Python、模型目录。"""
    rows = []
    engine_dir = cfg.resolve_engine_dir(settings)
    exe = engine_dir / "bin" / "basalt.exe"
    rows.append({
        "kind": "引擎目录",
        "path": str(engine_dir),
        "exists": engine_dir.exists(),
        "ok": exe.exists(),
        "detail": "bin\\basalt.exe 存在" if exe.exists() else (
            "目录存在，但缺 bin\\basalt.exe" if engine_dir.exists() else "目录不存在"),
    })

    info = pyenv.resolve(force=True, settings=settings)
    if info.get("path"):
        detail = f"{info.get('version') or '?'} · 自动检测（{info.get('source') or '自动'}）"
        if not info.get("deps_ok"):
            detail += f" · 缺依赖：{info.get('missing', '未知')}"
        rows.append({"kind": "服务端 Python", "path": info["path"], "exists": True,
                     "ok": bool(info.get("deps_ok")), "detail": detail})
    else:
        rows.append({"kind": "服务端 Python", "path": "", "exists": False, "ok": False,
                     "detail": "没有找到可用的 Python，请在引擎目录运行 uv sync --locked"})

    for folder in settings.get("models_dirs", []):
        path = Path(folder)
        count = 0
        total = 0
        if path.exists():
            for item in path.rglob("*.basalt"):
                count += 1
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
        detail = (f"{count} 个 .basalt，共 {total / 2**30:.2f} GiB" if count
                  else ("目录存在，但没有 .basalt 文件" if path.exists() else "目录不存在"))
        rows.append({"kind": "模型目录", "path": str(path), "exists": path.exists(),
                     "ok": path.exists() and count > 0, "detail": detail})
    return rows


def _same_file(a: str, b: str) -> bool:
    """两个模型路径是否指向同一个文件（相对路径、大小写都不敏感）。"""
    if not a or not b:
        return False
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a.strip().lower() == b.strip().lower()


def memory_verdict(
    model_size: int,
    vram_free: int,
    ram_free: int,
    *,
    running: bool,
    running_model: str,
    model_path: str,
    vram_used: int = 0,
    vram_total: int = 0,
) -> tuple[str, str, str]:
    """「显存 + 内存」这项检查的判定逻辑，抽出来方便单独测试。

    关键点：引擎已经在跑的时候，显存和内存本来就被它占着，不能再拿「空闲量」
    去和模型体积比，否则一定会判成放不下。
    """
    gib = 2 ** 30
    if not model_size:
        return ("info", f"显存空闲 {vram_free / gib:.1f} GiB · 内存可用 {ram_free / gib:.1f} GiB", "")
    size = model_size / gib
    if running:
        if not running_model or _same_file(running_model, model_path):
            detail = f"模型 {size:.1f} GiB，已经在运行，权重常驻显存与内存"
            if vram_total:
                detail += f"（显存 {vram_used / gib:.1f} / {vram_total / gib:.1f} GiB）"
            return ("ok", detail + "，空闲值偏低属正常", "")
        name = Path(running_model).name
        return ("warn",
                f"引擎正在运行另一个模型（{name}），当前模型 {size:.1f} GiB 需要先停引擎",
                "先在相应服务中释放当前模型，再启动所选模型")
    budget = vram_free + ram_free
    ratio = model_size / budget if budget else 9
    status = "ok" if ratio <= 0.92 else ("warn" if ratio <= 1.05 else "fail")
    detail = f"模型 {size:.1f} GiB，可用显存 {vram_free / gib:.1f} GiB + 内存 {ram_free / gib:.1f} GiB"
    hint = "" if status == "ok" else "内存紧张时先把其它占显存/内存的程序关掉，或调低常驻专家预算"
    return status, detail, hint


def selected_gpus(settings: dict, gpus: list[dict]) -> list[dict]:
    """Compatibility wrapper. detect() uses the strict validator for diagnostics."""
    try:
        return gpu_policy.select(gpus, settings.get("gpu", "0"))
    except gpu_policy.GpuError:
        return []


def gpu_check(selected: list[dict], ada: bool | None) -> dict:
    need = "本地引擎分支未确认，请核对构建的显卡要求" if ada is None else \
        "Basalt-Ada 主卡需要 Ada Lovelace（算力 8.9 / sm_89）" if ada else \
        "Basalt 主卡需要 Blackwell（算力 12.0/12.1）"
    if not selected:
        return _item("gpu", "显卡", "fail", "未找到所选 GPU，请检查显卡编号、可见设备和 nvidia-smi", need)
    g = selected[0]
    cc = g["compute"]
    ok = cc == "8.9" if ada else cc in ("12.0", "12.1")
    logical = g.get("logical", g["index"])
    label = f"主卡 GPU {logical}" + (f"（物理 GPU {g['index']}）" if logical != g["index"] else "")
    total = gpu_policy.capacity_mib(g)
    capacity = f"{total} MiB" if total is not None else "未知"
    detail = (f"{label} · {g['name']} · 显存 {capacity} · "
              f"算力 {cc} · 驱动 {g['driver']} · {g['temp_c']}°C")
    if ada is None:
        return _item("gpu", "显卡", "warn", detail, need)
    if ada and ok and any(peer["compute"] != cc for peer in selected[1:]):
        return _item("gpu", "显卡", "warn", detail, "副卡算力不同，请确认模型、并行模式及当前构建支持该架构")
    return _item("gpu", "显卡", "ok" if ok else "fail", detail, "" if ok else need)


def cuda_check(engine: Path, cuda: dict, driver: str) -> dict:
    cuda_version = cuda["driver_cuda"]
    driver = driver or cuda["driver"]
    detail = f"驱动 {driver or '?'} · CUDA {cuda_version or '?'}"
    if not (driver.split(".")[0].isdigit() and cuda_version.split(".")[0].isdigit() and cuda["runtime_dll"]):
        return _item("cuda", "CUDA 环境", "fail", detail + " · 驱动信息不完整或缺少 nvcuda.dll",
                     "请检查 NVIDIA 驱动和 nvidia-smi")
    if int(driver.split(".")[0]) < 580 or int(cuda_version.split(".")[0]) < 13:
        return _item("cuda", "CUDA 环境", "fail", detail, "请升级到支持 CUDA 13 的 NVIDIA R580 或更新驱动")
    if cuda["cublas"]:
        return _item("cuda", "CUDA 环境", "ok", detail + " · cuBLAS 13 已就绪 · " + cuda["cublas_dir"])
    detail += " · 未找到完整的 cuBLAS 13"
    hint = "将 cublas64_13.dll 和 cublasLt64_13.dll 放入引擎 bin，或把它们所在的目录加入 PATH"
    previous = fixers.previous_cublas(engine)
    if previous:
        return _item("cuda", "CUDA 环境", "fail", detail, f"可从 {previous} 复制两个 DLL 到当前引擎 bin",
                     {"kind": "fix", "target": "cublas", "label": "复制已有运行库"})
    return _item("cuda", "CUDA 环境", "fail", detail, hint,
                 {"kind": "fix", "target": "cuda", "label": "安装/修复 CUDA"})


def detect(settings: dict, model_path: str = "") -> dict:
    items: list[dict] = []
    gpus = gpu_list()
    mem = memory_info()

    # 1 引擎（引擎目录可能指向仓库根，解析到实际版本）
    engine_path = cfg.resolve_engine_dir(settings)
    exe = cfg.engine_bin(settings)
    active = engines.active_engine(settings)
    variant = active.get("source")
    ada = variant == "ada" if variant in releases.REPOS else None
    if exe.exists():
        name = "Basalt（分支未确认）" if ada is None else "Basalt-Ada" if ada else "Basalt"
        valid = active.get("valid") and active.get("reported")
        items.append(_item("engine", "推理引擎", "ok" if valid else "warn",
                           f"{name} v{active['version']} · {exe}" if valid else "无法运行 basalt.exe --version",
                           "" if valid else "检查引擎目录和运行库"))
    else:
        items.append(_item("engine", "推理引擎", "fail", f"找不到 {exe}",
                           "在「设置」里选择 Basalt 解压目录（含 bin\\basalt.exe）",
                           {"kind": "page", "page": "engines", "label": "去引擎管理安装"}))

    # 2 Python（服务端用，自动探测）
    info = pyenv.resolve(force=True, settings=settings)
    spec, pins = pyenv.requirements(engine_path)
    detail = f"{info['version']} · {info['path']}" if info["path"] else "没有找到可用的 Python"
    if info["deps_ok"]:
        items.append(_item("python", "引擎依赖 · Python", "ok", detail +
                           (f" · 已校验 {len(pins)} 项固定版本依赖" if pins else "")))
    else:
        hint = (f"Python {spec} · 在引擎目录运行 uv sync --locked 或点击修复"
                if (engine_path / "uv.lock").is_file() else "请先安装引擎，再修复服务端 Python 依赖")
        items.append(_item("python", "引擎依赖 · Python", "fail",
                           detail + (" · " + info["missing"] if info["missing"] else ""), hint,
                           {"kind": "fix", "target": "python", "label": "一键安装/修复"} if exe.is_file() else None))

    # 3 显卡
    try:
        policy = gpu_policy.resolve(settings, gpus, model_path)
        selected = list(policy.cards)
        items.append(gpu_check(selected, ada))
    except gpu_policy.GpuError as exc:
        selected = []
        items.append(_item("gpu", "显卡", "fail", str(exc), "请检查运行页的 GPU 顺序和并行策略"))
    items.append(cuda_check(engine_path, cuda_info(engine_path), selected[0]["driver"] if selected else ""))

    # 4 内存 / 显存 与模型体积
    state = eng.manager.status(settings, fresh=True)
    if not selected:
        status, detail, hint = "info", "设备或策略未确认，显存需求未知", ""
    elif policy.mode == "pool":
        status, detail, hint = "info", "pool 每卡加载完整副本，显存与主存需求未知", "需分别确认每张卡的容量和并发"
    elif any(gpu_policy.free_mib(g) is None for g in selected):
        status, detail, hint = "info", gpu_policy.VRAM_UNKNOWN, "请检查 nvidia-smi 的显存读数"
    else:
        vram_total = sum(g["vram_total_mib"] for g in selected) * 1024 * 1024
        vram_used = sum(g["vram_used_mib"] for g in selected) * 1024 * 1024
        model_size = Path(model_path).stat().st_size if model_path and Path(model_path).exists() else 0
        running_model = state.get("model_path", "")
        status, detail, hint = memory_verdict(
            model_size, max(vram_total - vram_used, 0), mem["available"],
            running=bool(state["loaded"] and running_model), running_model=running_model, model_path=model_path,
            vram_used=vram_used, vram_total=vram_total,
        )
    items.append(_item("memory", "显存 + 内存", status, detail, hint))

    # 5 模型文件
    if model_path:
        info = mod.file_info(Path(model_path))
        if info["valid"]:
            items.append(_item("model", "模型文件", "ok",
                               f"{Path(model_path).name} · {info['size'] / 2**30:.2f} GiB · 格式 v{info['version']}"))
        else:
            items.append(_item("model", "模型文件", "fail",
                               f"{Path(model_path).name}：{info['error']}",
                               "支持格式 v2 单文件与 v3 分卷；分卷请选择 -01.basalt 启动卷"))
    else:
        items.append(_item("model", "模型文件", "warn", "还没有选择模型", "到「模型管理」导入 .basalt 文件"))

    # 6 端口
    port = state["port"]
    where = f"{state['host']}:{port}" if state["host"] else f"端口 {port}"
    if state["running"]:
        owner = "外部 Basalt" if state["external"] else "本启动器管理"
        model = state["error"] or ("显式休眠" if state.get("external_sleep") else
                "已暂停" if state.get("paused") else "正在停止" if state["phase"] == "stopping" else
                "等待 API 就绪" if not state["online"] else "模型加载中" if state["loading"] else
                state["model"] if state["loaded"] else "模型未加载")
        detail = f"{where} · {owner} · {model}"
        if state["owned"] and int(settings["port"]) != port:
            detail += f" · 下次启动 {settings['port']}"
        items.append(_item("port", "API 端口", "warn" if state["error"] or not state["online"] else "ok", detail))
    elif state["phase"] == "idle":
        items.append(_item("port", "API 端口", "ok", f"{port} 空闲"))
    else:
        items.append(_item("port", "API 端口", "fail", f"{where} · {state['error']}",
                           "在「运行」里换一个端口"))
    panel = state["panel"]
    items.append(_item("panel", "引擎网页控制台", "ok" if panel["available"] else "info",
                       f"{panel['note']} · {panel['url']}" if panel["available"] else panel["note"]))

    # 7 开机自启
    try:
        from . import autostart as _autostart
        if _autostart.enabled():
            items.append(_item("autostart", "开机自启", "ok", "已登记到 HKCU\\...\\Run"))
        elif settings.get("autostart"):
            items.append(_item("autostart", "开机自启", "warn", "设置里开了，但注册表里没有",
                               "在「设置」里重新保存一次以写入自启项"))
        else:
            items.append(_item("autostart", "开机自启", "info", "未开启",
                               "在「设置 → 行为」里勾选「开机自启」"))
    except Exception as exc:      # noqa: BLE001
        items.append(_item("autostart", "开机自启", "info", f"读取失败：{exc}"))

    # 8 局域网访问（Web 界面）
    try:
        from . import net as _net
        ui_port = int(settings.get("ui_port") or 8799)
        if settings.get("web_lan"):
            allowed, why = _net.port_allowed(ui_port)
            items.append(_item("weblan", "局域网界面", "ok" if allowed else "warn",
                               f"启动器界面 0.0.0.0:{ui_port} · {why}",
                               "" if allowed else "以管理员身份运行一次 allow-firewall.ps1"))
        else:
            items.append(_item("weblan", "启动器界面", "info", f"127.0.0.1:{ui_port} · 仅本机可访问",
                               "在「设置 → 局域网访问（Web 界面）」里开启"))
    except Exception as exc:      # noqa: BLE001
        items.append(_item("weblan", "局域网界面", "info", f"读取失败：{exc}"))

    # 9 链路
    if state["online"]:
        names = ", ".join(state["available"]) or "暂无"
        items.append(_item("link", "接口连通", "ok", f"{state['api_url']}/models · 可用模型：{names}"))
    else:
        items.append(_item("link", "接口连通", "info", state["error"] or "API 未就绪"))

    summary = {
        "ok": sum(1 for i in items if i["status"] == "ok"),
        "warn": sum(1 for i in items if i["status"] == "warn"),
        "fail": sum(1 for i in items if i["status"] == "fail"),
    }
    return {
        "items": items,
        "summary": summary,
        "machine": {
            "cpu": cpu_name(),
            "cores": os.cpu_count(),
            "ram_total": mem["total"],
            "ram_available": mem["available"],
            "gpus": gpus,
            "gpu_view": gpu_policy.device_view(gpus),
            "platform": f"{platform.system()} {platform.release()} · Python {platform.python_version()}",
        },
    }
