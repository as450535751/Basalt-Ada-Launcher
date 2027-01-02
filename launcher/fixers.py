"""自检卡片的一键修复：Python 依赖 / CUDA 运行库。"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import engine_runtime, pyenv
from . import settings as cfg

STATE: dict = {
    "running": False, "target": "", "phase": "idle", "log": [], "error": "", "done": False,
    "progress": 0, "status": "",
}
_LOCK = threading.Lock()
CUDA_ROOT = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
CUDA_DLLS = engine_runtime.DLLS


def status() -> dict:
    with _LOCK:
        return {**STATE, "log": list(STATE["log"])}


def _log(msg: str) -> None:
    with _LOCK:
        STATE["log"].append(time.strftime("%H:%M:%S ") + msg)
        STATE["log"] = STATE["log"][-60:]
    print("[fix]", msg, flush=True)


def _progress(percent: int, status: str) -> None:
    with _LOCK:
        STATE["progress"] = max(0, min(100, int(percent)))
        STATE["status"] = status
    print(f"[fix] {percent}% {status}", flush=True)


def _set(**kwargs) -> None:
    with _LOCK:
        STATE.update(kwargs)


def start(target: str, settings: dict, *, job: str = "") -> tuple[bool, str]:
    folder = cfg.resolve_engine_dir(settings).resolve()
    managed = engine_runtime.supported(folder)
    if target == "runtime" and not managed:
        return False, "此引擎不支持自动准备，请到设置中自检"
    reserved = managed or (target == "python" and (folder / "uv.lock").is_file())
    with _LOCK:
        if STATE["running"]:
            return False, "已有修复任务在运行"
        if reserved:
            try:
                engine_runtime.reserve(folder)
            except engine_runtime.NotReady as exc:
                return False, str(exc)
        STATE.update(running=True, target=target, job=job, phase="start", log=[], error="", done=False,
                     progress=0, status="准备中")
    try:
        snapshot = dict(settings, engine_dir=str(folder))
        threading.Thread(target=_worker, args=(target, snapshot, reserved), daemon=True).start()
    except RuntimeError:
        if reserved:
            engine_runtime.release()
        _set(running=False, phase="error", error="启动修复失败", done=True)
        return False, "启动修复失败"
    return True, "已开始"


def _worker(target: str, settings: dict, reserved: bool) -> None:
    error = ""
    try:
        if target == "runtime":
            folder = cfg.resolve_engine_dir(settings)
            engine_runtime.prepare_reserved(folder, settings, _progress)
            from . import engines
            engines.runtime_repaired(folder)
        elif target == "python":
            _fix_python(settings)
        elif target == "cuda":
            _fix_cuda(settings)
        elif target == "cublas":
            _copy_cublas(cfg.resolve_engine_dir(settings))
        else:
            raise RuntimeError("未知的修复项")
        _progress(100, "完成")
    except Exception as exc:      # noqa: BLE001
        error = str(exc) if target != "runtime" or isinstance(exc, engine_runtime.NotReady) else "运行环境准备失败，请重新检测。"
        _log(f"失败：{error}")
    finally:
        if reserved:
            engine_runtime.release()
        _set(running=False, phase="error" if error else "done", done=True, error=error, status=error or "完成")


def _run(cmd: list[str], timeout: float, cwd: str | None = None, env=None) -> tuple[int, str]:
    flags = 0x08000000 if os.name == "nt" else 0
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, creationflags=flags,
                              cwd=cwd, env=env)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:      # noqa: BLE001
        return 1, str(exc)


def _has_winget() -> bool:
    return bool(shutil.which("winget"))


def _winget_install(package: str, timeout: float) -> tuple[int, str]:
    return _run(["winget", "install", "--id", package, "-e", "--silent",
                 "--accept-package-agreements", "--accept-source-agreements",
                 "--disable-interactivity"], timeout)


def _tail(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text[-limit:]


# ---------------- CUDA ----------------
def cuda_candidates(*, toolkit: bool = False):
    for part in (os.environ.get("PATH") or "").split(os.pathsep):
        if part:
            yield Path(part.strip('"'))
    if toolkit:
        yield from toolkit_candidates()


def toolkit_candidates():
    env = os.environ.get("CUDA_PATH")
    if env:
        yield from (Path(env) / "bin" / "x64", Path(env) / "bin")
    if CUDA_ROOT.is_dir():
        for ver in sorted(CUDA_ROOT.glob("v13*"), reverse=True):
            yield from (ver / "bin" / "x64", ver / "bin")


def _path_cublas(*, toolkit: bool = False) -> Path | None:
    # The first occurrence of either DLL wins. Never combine directories or skip a broken pair.
    for directory in cuda_candidates(toolkit=toolkit):
        if any(os.path.lexists(directory / name) for name in CUDA_DLLS):
            if not engine_runtime.signed_pair(directory):
                raise engine_runtime.NotReady("PATH 或 CUDA 工具包中的 cuBLAS 13 不完整，或签名、架构、版本不匹配。")
            return directory
    return None


def _checked_cublas_dir(engine: Path, *, toolkit: bool) -> Path | None:
    engine = engine.resolve()
    if engine_runtime._local_cuda(engine):
        return engine / "bin"
    return engine_runtime.shared_for(engine) or _path_cublas(toolkit=toolkit)


def find_cublas_dir(engine: Path, *, toolkit: bool = False) -> Path | None:
    """Discovery reports only verified pairs, including for engines without doctor support."""
    try:
        return _checked_cublas_dir(engine, toolkit=toolkit)
    except (engine_runtime.NotReady, OSError):
        return None


def previous_cublas(engine: Path) -> Path | None:
    """只复用已登记引擎的完整 DLL 对，避免拼接来自不同版本的文件。"""
    from . import engines
    if any(os.path.lexists(engine / "bin" / name) for name in CUDA_DLLS):
        return None
    for row in reversed(engines._load_registry()["items"]):
        if not row.get("path"):
            continue
        folder = Path(row["path"]) / "bin"
        if (folder / "basalt.exe").is_file() and engine_runtime.signed_pair(folder):
            return folder
    return None


def _copy_cublas(engine: Path) -> None:
    src = previous_cublas(engine)
    if not src or not (engine / "bin" / "basalt.exe").is_file():
        raise RuntimeError("没有可复用的完整 cuBLAS 13 文件，或目标目录已有文件，请重新自检")
    _log(f"从 {src} 复制 cuBLAS 13 至 {engine / 'bin'}")
    created = []
    try:
        for i, name in enumerate(CUDA_DLLS):
            _progress(10 + 40 * i, f"复制 {name}")
            dst = engine / "bin" / name
            with (src / name).open("rb") as reader, dst.open("xb") as writer:
                created.append(dst)
                shutil.copyfileobj(reader, writer)
        if not engine_runtime.signed_pair(engine / "bin"):
            raise RuntimeError("复制后的 cuBLAS 13 校验未通过，请检查运行库。")
    except (OSError, RuntimeError):
        for dst in created:
            dst.unlink(missing_ok=True)
        raise


def _path_has(directory: Path) -> bool:
    want = str(directory).rstrip("\\").lower()
    for part in (os.environ.get("PATH") or "").split(os.pathsep):
        if part and str(Path(part)).rstrip("\\").lower() == want:
            return True
    return False


def _persist_user_path(directory: Path) -> None:
    """把目录加进当前进程和用户的 PATH（新启动的引擎就能找到 DLL）。"""
    os.environ["PATH"] = str(directory) + os.pathsep + os.environ.get("PATH", "")
    if os.name != "nt":
        return
    script = (
        "$d = $env:BASALT_FIX_DIR\n"
        "$cur = [Environment]::GetEnvironmentVariable('Path','User')\n"
        "$parts = @()\n"
        "if ($cur) { $parts = @($cur -split ';' | Where-Object { $_ }) }\n"
        "$norm = @($parts | ForEach-Object { $_.TrimEnd('\\').ToLower() })\n"
        "if ($norm -notcontains $d.TrimEnd('\\').ToLower()) {\n"
        "  $parts += $d\n"
        "  [Environment]::SetEnvironmentVariable('Path', ($parts -join ';'), 'User')\n"
        "  Write-Output 'ADDED'\n"
        "} else { Write-Output 'PRESENT' }\n"
    )
    os.environ["BASALT_FIX_DIR"] = str(directory)
    try:
        code, out = _run(["powershell", "-NoProfile", "-Command", script], 60)
    finally:
        os.environ.pop("BASALT_FIX_DIR", None)
    _log("用户 PATH：" + ("已加入" if "ADDED" in out else "已存在" if "PRESENT" in out else _tail(out, 200)))


def _fix_cuda(settings: dict) -> None:
    _progress(8, "检查 CUDA 运行库")
    _log("检查 CUDA 13 运行库（cuBLAS）…")
    engine = cfg.resolve_engine_dir(settings).resolve()
    managed = engine_runtime.supported(engine)
    if managed:
        try:
            engine_runtime._prepare_cuda(engine, settings)
            return
        except engine_runtime.NotReady as exc:
            if str(exc) != engine_runtime.NO_CUDA:
                raise
    directory = None if managed else _checked_cublas_dir(engine, toolkit=True)
    if directory:
        _log(f"已找到 {directory}")
        if directory in (engine / "bin", engine_runtime.shared_dir()):
            _log("已有可用的 cuBLAS 13 运行库，无需修改 PATH")
            return
        if not _path_has(directory):
            _progress(70, "写入 PATH")
            _log("目录不在 PATH 上，正在加入…")
            _persist_user_path(directory)
        else:
            _progress(90, "已就绪")
            _log("已经在 PATH 上，无需修复")
        _log("完成：重新启动引擎即可")
        return

    if not _has_winget():
        raise RuntimeError("没找到 winget，请手动安装 CUDA 13 工具包（需要 cublas64_13.dll）")
    _progress(20, "安装 CUDA 工具包（winget，约 3 GB）")
    _log("没有找到 CUDA 13 的 cuBLAS，开始用 winget 安装 NVIDIA CUDA Toolkit（体积较大，请耐心等待）…")
    code, out = _winget_install("Nvidia.CUDA", timeout=2400)
    _log(_tail(out, 800))
    if code != 0:
        raise RuntimeError("winget 安装失败，请手动安装 CUDA 13 工具包")
    if managed:
        engine_runtime._prepare_cuda(engine, settings)
        return
    directory = _checked_cublas_dir(engine, toolkit=True)
    if not directory:
        raise RuntimeError("安装完成但没找到 cublas64_13.dll，可能需要重启电脑后再试")
    if directory not in (engine / "bin", engine_runtime.shared_dir()) and not _path_has(directory):
        _progress(90, "写入 PATH")
        _persist_user_path(directory)
    _log("完成：CUDA 运行库已就绪，重新启动引擎即可")


# ---------------- Python ----------------
# pip 包名（和 pyenv.DEPS 的导入名不同：yaml -> pyyaml，PIL -> pillow）
PIP_DEPS = ["numpy", "jinja2", "markupsafe", "regex", "pyyaml", "tqdm",
            "pillow", "pypdf", "psutil"]


def _pip_install(python: str, settings: dict, allow_user: bool = True) -> None:
    # 引擎目录可能指向 engines 仓库根，requirements.txt 在具体版本目录里
    engine = cfg.resolve_engine_dir(settings)
    req = engine / "requirements.txt"
    base = [python, "-m", "pip", "install", "--disable-pip-version-check",
            "--upgrade", "--no-input"]
    if req.is_file():
        _log(f"安装引擎依赖：{req}")
        cmd = base + ["-r", str(req)]
    else:
        _log("引擎目录里没有 requirements.txt，改为安装：" + ", ".join(PIP_DEPS))
        cmd = base + PIP_DEPS
    code, out = _run(cmd, timeout=1800)
    if code != 0 and allow_user:
        _log("普通安装失败，改用 --user 重试…")
        code, out = _run(cmd + ["--user"], timeout=1800)
    _log(_tail(out, 800))
    if code != 0:
        text = (out or "").lower()
        if "externally-managed" in text or "managed by uv" in text:
            raise RuntimeError("这个 Python 由 uv 管理，不能直接装包")
        raise RuntimeError("pip 安装依赖失败，请检查网络或使用代理")


def _make_venv(base_python: str) -> str:
    """给引擎依赖建一个独立环境（uv 管理的 Python 不允许直接装包）。"""
    venv_dir = cfg.APP_DIR / ".venv"
    venv_python = venv_dir / "Scripts" / "python.exe"
    if venv_python.is_file():
        _log(f"复用独立环境：{venv_dir}")
        return str(venv_python)
    _log(f"创建独立 Python 环境：{venv_dir}")
    code, out = _run([base_python, "-m", "venv", str(venv_dir)], 300)
    if code != 0 or not venv_python.is_file():
        uv = shutil.which("uv")
        if uv:
            _log("python -m venv 不可用，改用 uv venv")
            code, out = _run([uv, "venv", "--python", base_python, str(venv_dir)], 300)
    if code != 0 or not venv_python.is_file():
        raise RuntimeError("创建独立 Python 环境失败：" + _tail(out, 300))
    code, out = _run([str(venv_python), "-m", "pip", "--version"], 120)
    if code != 0:
        raise RuntimeError("独立环境里没有 pip：" + _tail(out, 300))
    return str(venv_python)


def _find_uv(engine: Path, base_python: str = "") -> str:
    uv = shutil.which("uv")
    if uv:
        return uv
    for folder in (cfg.APP_DIR / "uv", cfg.APP_DIR.parent / "uv", engine.parent / "uv",
                   Path.home() / ".local" / "bin"):
        if (folder / "uv.exe").is_file():
            return str(folder / "uv.exe")
    if base_python:
        for name in ("uv.exe", "uv"):
            cand = Path(base_python).parent / name
            if cand.is_file():
                return str(cand)
    return ""


def _fix_python_uv(engine: Path, settings: dict) -> str:
    """已有环境只按锁文件重建；首次安装缺少 uv 时仍可用 pip 安装固定版本。"""
    _progress(10, "准备引擎环境")
    engine = engine.resolve()
    venv_dir = engine / ".venv"
    venv_python = venv_dir / "Scripts" / "python.exe"
    if os.path.lexists(venv_dir):
        _progress(35, "检查已有 Python 环境，按需重建")
        backup = engine_runtime._prepare_python(engine, repair=True)
        if backup:
            _log(f"原 Python 环境已备份至引擎目录的 {backup.parent.name}/.venv")
        return str(venv_python)
    engine_runtime.validate_lock(engine)
    spec, pins = pyenv.requirements(engine)
    info = pyenv.resolve(force=True, settings=settings)
    base = info.get("path") or ""
    if os.path.lexists(venv_dir) or venv_dir.resolve() != venv_dir:
        raise engine_runtime.NotReady("此版本的 Python 环境已改变，请重新检查后再修复。")
    uv = _find_uv(engine, base)
    if uv:
        _progress(35, "uv sync --locked（按 uv.lock 安装依赖）")
        _log(f"在引擎目录执行 uv sync --locked：{engine}")
        code, out = _run([uv, "sync", "--locked", "--no-config", "--no-dev", "--no-install-project", "--no-build"],
                         1800, cwd=str(engine), env=engine_runtime.uv_env(venv_dir))
        _log(_tail(out, 800))
        if code != 0 or not venv_python.is_file():
            raise RuntimeError("uv sync --locked 失败，请检查网络、Python 版本和引擎锁文件")
    else:
        _log("没有 uv，改用 pip 按 pyproject.toml 的版本安装…")
        if not info.get("runnable") or not pyenv.supported(info.get("version", ""), spec):
            raise RuntimeError(f"请安装 uv 或 Python {spec}，然后重新修复")
        if not pins:
            raise RuntimeError("引擎目录的 pyproject.toml 里读不到依赖版本")
        if not venv_python.is_file():
            _log(f"创建引擎环境：{venv_dir}")
            code, out = _run([base, "-m", "venv", str(venv_dir)], 300)
            if code != 0 or not venv_python.is_file():
                raise RuntimeError("创建引擎环境失败：" + _tail(out, 300))
        code, out = _run([str(venv_python), "-m", "pip", "--version"], 60)
        if code != 0:
            _run([str(venv_python), "-m", "ensurepip", "--upgrade"], 300)
        _progress(55, "pip 安装引擎锁定版本")
        _log("安装：" + "，".join(f"{k}=={v}" for k, v in sorted(pins.items())))
        code, out = _run([str(venv_python), "-m", "pip", "install",
                          "--disable-pip-version-check",
                          *[f"{k}=={v}" for k, v in sorted(pins.items())]], 1800)
        _log(_tail(out, 800))
        if code != 0:
            raise RuntimeError("pip 安装引擎依赖失败，请检查网络后重试")
    _progress(85, "校验依赖")
    verified = pyenv.inspect(str(venv_python), engine, force=True)
    if not verified["deps_ok"]:
        raise RuntimeError("引擎环境依赖仍不完整：" + verified["missing"])
    return str(venv_python)


def _fix_python(settings: dict) -> None:
    engine = cfg.resolve_engine_dir(settings)
    if engine_runtime.supported(engine) or (engine / "uv.lock").is_file() or os.path.lexists(engine / ".venv"):
        _progress(8, "检查引擎环境")
        _log(f"检查引擎锁文件和独立环境：{engine}")
        _fix_python_uv(engine, settings)
        pyenv.invalidate()
        _progress(95, "依赖已齐全")
        _log("完成：已校验引擎 .venv 的 Python 和项目依赖")
        return
    _progress(8, "查找 Python")
    _log("正在查找可用的 Python…")
    info = pyenv.resolve(force=True)
    if info.get("path") and info.get("deps_ok"):
        _progress(95, "依赖已齐全")
        _log(f"已就绪：{info.get('version')} · {info['path']}")
        if not str(settings.get("python") or "").strip():
            merged = cfg.load()
            merged["python"] = info["path"]
            cfg.save(merged)
            _log("已把该 Python 写入设置")
        return

    if not info.get("path"):
        if not _has_winget():
            raise RuntimeError("没找到可用的 Python，也没找到 winget；请手动安装 Python 3.12+")
        _progress(25, "安装 Python 3.12（winget）")
        _log("没有找到 Python，开始用 winget 安装 Python 3.12…")
        code, out = _winget_install("Python.Python.3.12", timeout=1800)
        _log(_tail(out, 800))
        if code != 0:
            raise RuntimeError("winget 安装 Python 失败，请手动安装 Python 3.12+")
        pyenv.invalidate()
        info = pyenv.resolve(force=True)
        if not info.get("path"):
            raise RuntimeError("Python 安装完成，但当前进程还看不到它；请重启启动器后再点一次")
        _log(f"已安装：{info.get('version')} · {info['path']}")

    python = info["path"]
    if not info.get("deps_ok"):
        _progress(55, "安装引擎依赖（pip）")
        _log(f"缺少依赖：{info.get('missing') or '未知'}，开始安装…")
        try:
            _pip_install(python, settings, allow_user=True)
        except RuntimeError as exc:
            _log(f"直接安装失败：{exc}")
            _progress(62, "创建独立 Python 环境（venv）")
            try:
                python = _make_venv(python)
            except RuntimeError as venv_exc:
                raise RuntimeError(f"{exc}；自动建独立环境也失败：{venv_exc}") from venv_exc
            _progress(72, "在独立环境中安装依赖")
            _pip_install(python, settings, allow_user=False)
        pyenv.invalidate()
        _progress(85, "校验依赖")
        info = pyenv.resolve(force=True)
        if not info.get("deps_ok"):
            # resolve 可能还没拿到新 venv，直接用它校验一次
            code, out = _run([python, "-c", "import numpy, jinja2, yaml, regex, tqdm, PIL, pypdf, psutil"],
                             120)
            if code != 0:
                raise RuntimeError(f"依赖仍未装齐：{_tail(out, 300)}")
            info = {"path": python, "deps_ok": True, "version": "venv"}

    merged = cfg.load()
    if str(merged.get("python") or "") != python:
        merged["python"] = python
        cfg.save(merged)
        _log("已把 Python 路径写入设置")
    _log("完成：Python 依赖已齐全")
