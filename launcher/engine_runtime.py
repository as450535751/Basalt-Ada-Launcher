"""Prepare the Windows runtime of a specific Basalt archive, without changing user PATH."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib

from . import pyenv, settings as cfg

DLLS = ("cublas64_13.dll", "cublasLt64_13.dll")
_lock = threading.Lock()
_preparing: Path | None = None
_verified = {}
_results = {}


class NotReady(RuntimeError):
    """Only fixed, actionable text is sent to the UI."""


def supported(folder: Path) -> bool:
    # No new command-line switches for legacy engines.
    return all((folder / item).is_file() for item in ("bin/basalt.exe", "docs/configuration/doctor-json.md"))


def busy(folder: Path) -> bool:
    return _preparing is not None and folder.resolve() == _preparing


def _stamp(folder: Path) -> tuple:
    files = [folder / name for name in ("bin/basalt.exe", "pyproject.toml", "uv.lock",
                                        ".venv/Scripts/python.exe", ".venv/Lib/site-packages")]
    files.extend(d / name for d in (folder / "bin", shared_dir()) for name in DLLS)
    stamps = []
    for path in files:
        try:
            s = path.stat()
            stamps.append((s.st_ino, s.st_size, s.st_mtime_ns))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def _record(folder: Path, error: str) -> str:
    _results[folder.resolve()] = (time.monotonic(), _stamp(folder), error)
    return error


def details(folder: Path) -> tuple[str, str]:
    """List scans only check file metadata. Never start uv, Python or doctor here."""
    if not supported(folder):
        return "", ""
    if busy(folder):
        return "preparing", ""
    if not all((folder / n).is_file() for n in ("pyproject.toml", "uv.lock")):
        return "incomplete", INVALID_LOCK
    result = _results.get(folder.resolve())
    if result:
        checked, stamp, error = result
        if stamp == _stamp(folder):
            if error:
                return "incomplete", error
            if time.monotonic() - checked < 300:
                return "ready", ""
    local = [(folder / "bin" / n).is_file() for n in DLLS]
    if any(local) and not all(local):
        return "incomplete", PARTIAL
    if not (folder / ".venv/Scripts/python.exe").is_file():
        return "unchecked", "此版本还没有独立的 Python 环境。"
    return "unchecked", ""


def status(folder: Path) -> str:
    return details(folder)[0]


def shared_dir() -> Path:
    from .engines import arch
    return cfg.APP_DIR / "runtime" / "cublas" / ("13-" + arch())


def _machine(file: Path) -> int:
    with file.open("rb") as stream:
        if stream.read(2) != b"MZ":
            return 0
        stream.seek(60)
        stream.seek(int.from_bytes(stream.read(4), "little"))
        if stream.read(4) != b"PE\0\0":
            return 0
        return int.from_bytes(stream.read(2), "little")


def _pair_stamp(files: list[Path]) -> tuple:
    return tuple((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) for s in (f.stat() for f in files))


def signed_pair(folder: Path) -> bool:
    """Never borrow arbitrary code or search paths from another engine."""
    from .engines import arch
    try:
        files = [folder / name for name in DLLS]
        if not folder.is_absolute() or not all(f.is_file() and not f.is_symlink() for f in files):
            return False
        expected = 0xAA64 if arch() == "arm64" else 0x8664
        stamp = _pair_stamp(files)
        if any(_machine(file) != expected for file in files):
            return False
        if _verified.get(folder) == (expected, stamp):
            return True
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = r"""
$ErrorActionPreference = 'Stop'
$names = @{'cublas64_13.dll'='CUBLAS.DLL'; 'cublasLt64_13.dll'='CUBLASLT.DLL'}
$versions = foreach ($name in $names.Keys) {
  $path = Join-Path $env:BASALT_DLL_FOLDER $name
  $sig = Get-AuthenticodeSignature -LiteralPath $path
  if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch '(^|, )O=NVIDIA Corporation(,|$)') { exit 1 }
  $info = (Get-Item -LiteralPath $path).VersionInfo
  if ($info.OriginalFilename -ne $names[$name] -or !$info.FileVersion) { exit 1 }
  # NVIDIA's numeric FileVersion starts with 6. The CUDA version is in FileDescription.
  if ($info.FileDescription -notmatch '\bVersion\s+(13\.\d+(?:\.\d+)+)\s*$') { exit 1 }
  $info.FileVersion + ':' + $Matches[1]
}
if ($versions.Count -ne 2 -or $versions[0] -ne $versions[1]) { exit 1 }
"""
        proc = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                              env=dict(os.environ, BASALT_DLL_FOLDER=str(folder.resolve()),
                                       PSModulePath=str(powershell.parent / "Modules")),
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode or _pair_stamp(files) != stamp:
            return False
        _verified[folder] = (expected, stamp)
        return True
    except (KeyError, OSError, subprocess.SubprocessError):
        return False


def shared_for(folder: Path) -> Path | None:
    if any(os.path.lexists(folder / "bin" / n) for n in DLLS):
        return None  # An app-local DLL would win over PATH; don't mix pairs.
    shared = shared_dir()
    try:
        if shared.resolve() != shared or {f.name.lower() for f in shared.iterdir()} != {n.lower() for n in DLLS}:
            return None
    except OSError:
        return None
    return shared if signed_pair(shared) else None


def child_env(folder: Path) -> dict:
    env = os.environ.copy()
    shared = shared_for(folder)
    if shared:
        env["PATH"] = str(shared) + os.pathsep + env.get("PATH", "")
    return env


def _sources(settings: dict):
    from . import engines
    yield cfg.resolve_engine_dir(settings).resolve() / "bin"
    for item in reversed(engines._load_registry()["items"]):
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]:
            yield Path(item["path"]) / "bin"
    yield cfg.APP_DIR.parent / "Basalt-Ada" / "bin"
    yield from (d / "bin" for d in engines.repo_root(settings).glob("basalt-v*"))


PARTIAL = "引擎 bin 内的 cuBLAS 13 不完整，请先核对两份 DLL，已保留原文件。"
INVALID = "引擎 bin 内的 cuBLAS 13 签名、架构或版本不匹配，已保留原文件。"
INVALID_LOCK = "此版本的 pyproject.toml 与 uv.lock 缺失或不匹配，请重新核对引擎安装包。"
NO_CUDA = "未找到可验证的 cuBLAS 13，请在设置中修复 CUDA 环境，或提供同版本的两份 NVIDIA DLL。"


def _local_cuda(folder: Path) -> bool:
    local = [os.path.lexists(folder / "bin" / name) for name in DLLS]
    if not any(local):
        return False
    if not all(local):
        raise NotReady(PARTIAL)
    if not signed_pair(folder / "bin"):
        raise NotReady(INVALID)
    return True


def _prepare_cuda(folder: Path, settings: dict) -> None:
    from . import fixers
    if _local_cuda(folder) or shared_for(folder):
        return
    shared = shared_dir()
    if os.path.lexists(shared) or shared.resolve() != shared:
        raise NotReady("共享 cuBLAS 13 不完整或签名、架构、版本不匹配，请检查运行库目录。")
    source = fixers._path_cublas()
    if not source:
        choices = [*_sources(settings), *fixers.toolkit_candidates()]
        source = next((p for p in dict.fromkeys(choices) if signed_pair(p)), None)
    if not source:
        raise NotReady(NO_CUDA)
    shared.parent.mkdir(parents=True, exist_ok=True)
    # Publish both files together. Never overwrite a pre-existing directory.
    with tempfile.TemporaryDirectory(dir=shared.parent) as staging:
        pair = Path(staging) / "pair"
        pair.mkdir()
        for name in DLLS:
            shutil.copyfile(source / name, pair / name)
        if not signed_pair(pair):
            raise NotReady("复制后的 cuBLAS 13 校验未通过，请检查运行库。")
        pair.rename(shared)


def validate_lock(folder: Path) -> None:
    """Require every direct pin to agree with the lock, including for an existing venv."""
    try:
        project = tomllib.loads((folder / "pyproject.toml").read_text("utf-8"))["project"]
        lock = tomllib.loads((folder / "uv.lock").read_text("utf-8"))
        spec, pins = pyenv.requirements(folder)
        locked = {(p["name"], p["version"]) for p in lock["package"]}
        if (spec and pins and spec == project["requires-python"] == lock["requires-python"]
                and len(pins) == len(project["dependencies"])
                and all((name.lower().replace("_", "-"), version) in locked for name, version in pins.items())):
            return
    except (OSError, ValueError, TypeError, KeyError):
        pass
    raise NotReady(INVALID_LOCK)


def uv_env(venv: Path) -> dict:
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(venv.resolve()), UV_NO_PROGRESS="1")
    for key in ("VIRTUAL_ENV", "CONDA_PREFIX", "UV_PROJECT", "UV_WORKING_DIRECTORY", "UV_PYTHON", "UV_ACTIVE"):
        env.pop(key, None)
    return env


def _prepare_python(folder: Path, *, repair: bool = False) -> Path | None:
    """Only an explicit dependency repair may replace an existing, unhealthy environment."""
    from . import fixers
    folder = folder.resolve()
    validate_lock(folder)
    venv = folder / ".venv"
    python = venv / "Scripts/python.exe"
    existing = os.path.lexists(venv)
    if venv.resolve() != venv or python.resolve() != python or (existing and not venv.is_dir()):
        raise NotReady("此版本的 Python 环境指向其他目录，已停止修复。")
    if python.is_file() and pyenv.inspect(str(python), folder, force=True)["deps_ok"]:
        return None
    if existing and not repair:
        raise NotReady("已有 Python 环境与此版本不匹配，请在设置中修复引擎依赖。已有环境未改动。")
    uv = fixers._find_uv(folder)
    if not uv:
        if existing:
            raise NotReady("重建已有 Python 环境需要 uv，请将 uv.exe 放入启动器的 uv 目录。已有环境未改动。")
        raise NotReady("未找到 uv，请在设置中修复引擎依赖，或将 uv.exe 放入启动器的 uv 目录。")
    # Scripts may embed absolute paths. Build at the final path, keeping the old tree intact.
    backup = None
    if existing:
        backup = Path(tempfile.mkdtemp(dir=folder, prefix=".venv-backup-")) / ".venv"
        try:
            venv.rename(backup)
        except OSError as exc:
            backup.parent.rmdir()
            raise NotReady("无法备份已有 Python 环境，请关闭占用它的程序后重试。已有环境未改动。") from exc
    created = ready = False
    try:
        venv.mkdir()
        created = True
        env = uv_env(venv)
        command = [uv, "sync", "--locked", "--no-config", "--no-dev", "--no-install-project", "--no-build"]
        proc = subprocess.run(command, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if (proc.returncode or not python.is_file() or python.resolve() != python
                or not pyenv.inspect(str(python), folder, force=True)["deps_ok"]):
            raise NotReady("Python 依赖未就绪，请检查网络、uv 和该版本的锁文件，再重试准备。")
        ready = True
        return backup
    except (OSError, subprocess.SubprocessError) as exc:
        raise NotReady("Python 环境创建失败，请检查目录权限、磁盘空间和 uv 后重试。") from exc
    finally:
        pyenv.invalidate()
        if not ready and backup:
            try:
                if os.path.lexists(venv):
                    if not created:
                        raise FileExistsError
                    venv.rename(backup.parent / "failed")
                backup.rename(venv)
            except OSError as exc:
                raise NotReady(f"无法自动还原，原 Python 环境已保留在引擎目录的 {backup.parent.name}/.venv。") from exc
            shutil.rmtree(backup.parent, ignore_errors=True)
        elif not ready and created:
            shutil.rmtree(venv, ignore_errors=True)


def doctor(folder: Path, python: str) -> str:
    """Only gate on dependencies. Ports, selected GPUs and models are checked separately."""
    if not supported(folder):
        return ""
    from . import fixers
    folder = folder.resolve()
    try:
        validate_lock(folder)
        if not _local_cuda(folder) and not fixers.find_cublas_dir(folder):
            return _record(folder, "cuBLAS 13 未就绪，请到「引擎管理」点击「准备运行环境」。")
        if not python or not pyenv.inspect(python, folder, force=True)["deps_ok"]:
            return _record(folder, "Python 依赖未就绪，请到「引擎管理」点击「准备运行环境」。")
        proc = subprocess.run([str((folder / "bin/basalt.exe").resolve()), "doctor", "--json", "--python", python],
                              cwd=folder, env=child_env(folder), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(proc.stdout)
        checks = {c["id"]: c["status"] for c in data["checks"]}
        if proc.returncode not in (0, 1) or not {"python", "cublas"} <= checks.keys():
            raise ValueError
    except NotReady as exc:
        return _record(folder, str(exc))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return _record(folder, "引擎运行环境自检未完成，请检查引擎版本和 Python 环境。")
    missing = [label for key, label in (("python", "Python 依赖"), ("cublas", "cuBLAS 13"))
               if checks[key] != "ok"]
    reason = "、".join(missing) + (" " if "cuBLAS 13" in missing else "")
    return _record(folder, reason + "未就绪，请到「引擎管理」点击「准备运行环境」。" if missing else "")


def reserve(folder: Path) -> None:
    """Reserve before returning a job ID, so start/switch cannot slip ahead of the worker."""
    global _preparing
    folder = folder.resolve()
    if not _lock.acquire(blocking=False):
        raise NotReady("已有引擎正在准备运行环境，请稍后重试。")
    _preparing = folder
    _results.pop(folder, None)


def release() -> None:
    global _preparing
    _preparing = None
    _lock.release()


def prepare(folder: Path, settings: dict, progress) -> None:
    reserve(folder)
    try:
        prepare_reserved(folder, settings, progress)
    finally:
        release()


def prepare_reserved(folder: Path, settings: dict, progress) -> None:
    folder = folder.resolve()
    if not supported(folder) or not busy(folder):
        raise NotReady("此版本缺少锁文件或运行环境自检支持，请到设置中检查依赖。")
    try:
        validate_lock(folder)
        progress(15, "检查并复用 cuBLAS 13")
        _prepare_cuda(folder, settings)
        progress(45, "按引擎锁文件准备 Python 依赖")
        _prepare_python(folder)
        progress(90, "正在运行引擎自检")
        python = str(folder / ".venv/Scripts/python.exe")
        error = doctor(folder, python)
        if error:
            raise NotReady(error)
        proc = subprocess.run([str(folder / "bin/basalt.exe"), "serve", "--help", "--python", python],
                              cwd=folder, env=child_env(folder), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode:
            raise NotReady("服务端 serve --help 检查失败，请核对引擎文件和 Python 环境。")
    except NotReady as exc:
        _record(folder, str(exc))
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise NotReady(_record(folder, "运行环境准备失败，请检查磁盘空间、目录权限及网络后重试。")) from exc
