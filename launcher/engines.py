"""引擎管理：发现、探测、切换、检查更新、下载安装。"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import releases
from . import settings as cfg
from .releases import version_key as version_tuple

REGISTRY = cfg.DATA_DIR / "engines.json"
DOWNLOAD_DIR = cfg.DATA_DIR / "downloads"
_UPDATE_LOCK = threading.Lock()
_BADGE: dict = {}

# 国内可用的 GitHub 加速前缀；下载时拼在完整 URL 前面
MIRRORS = [
    {"id": "direct", "label": "GitHub 直连", "prefix": ""},
    {"id": "ghproxy", "label": "ghproxy.net", "prefix": "https://ghproxy.net/"},
    {"id": "ghfast", "label": "ghfast.top", "prefix": "https://ghfast.top/"},
    {"id": "gitmirror", "label": "hub.gitmirror.com", "prefix": "https://hub.gitmirror.com/"},
    {"id": "ghproxy-com", "label": "gh-proxy.com", "prefix": "https://gh-proxy.com/"},
]

_CACHE: dict[str, dict] = {}
STATE: dict = {
    "running": False, "phase": "", "version": "", "done": 0, "total": 0,
    "speed": 0.0, "error": "", "message": "", "path": "", "cancel": False,
}
_LOCK = threading.Lock()
_ACTIVE: dict = {"resp": None}


def arch() -> str:
    machine = platform.machine().lower()
    return "arm64" if machine in ("arm64", "aarch64") else "x64"


def repo_root(settings: dict) -> Path:
    """引擎仓库位置：留空 = 启动器工作区的 engines（运行时拼装，不写死绝对路径）。

    配置里也可以写相对路径（如 `engines`、`..\\basalt-engines`），按启动器目录解析。
    """
    raw = str((settings or {}).get("engine_root") or "").strip()
    if not raw:
        return cfg.APP_DIR / "engines"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = cfg.APP_DIR / path
    try:
        return path.resolve()
    except OSError:
        return path


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:      # noqa: BLE001
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _dir_size(path: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(base) / name).stat().st_size
            except OSError:
                pass
    return total


def _run_version(exe: Path) -> str:
    try:
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=12, creationflags=flags)
        return (out.stdout or out.stderr or "").strip() if out.returncode == 0 else ""
    except Exception:      # noqa: BLE001
        return ""


def _ada_tag(reported: str) -> str:
    # 已重命名且未保留 ZIP 的部署：用 --version 的提交号前缀匹配 GitHub tag。
    commit = re.search(r"\(([0-9a-f]{7,40})\)", reported, re.I)
    if not commit:
        return ""
    tags = _read_json(cfg.DATA_DIR / "ada_tags.json", {})
    if not isinstance(tags, dict):
        return ""
    matches = {v for sha, v in tags.items() if sha.startswith(commit[1].lower())
               and v.startswith(releases.version(reported) + "-ada.")}
    return matches.pop() if len(matches) == 1 else ""


def _refresh_tags(repo: str) -> None:
    status, tags, _ = _fetch_json(f"https://api.github.com/repos/{repo}/tags?per_page=100")
    if status != 200 or not isinstance(tags, list):
        return
    path = cfg.DATA_DIR / "ada_tags.json"
    known = _read_json(path, {})
    if not isinstance(known, dict):
        known = {}
    for tag in tags:
        ver = releases.version(tag.get("name"))
        sha = (tag.get("commit") or {}).get("sha") or ""
        if "-ada." in ver and sha:
            known[sha] = ver
    cfg._write_json(path, known)
    _CACHE.clear()


def probe(path: str | Path, use_cache: bool = True) -> dict:
    p = Path(path)
    if not (p / "bin" / "basalt.exe").is_file():
        # 允许传仓库根：自动解析到里面版本号最大的引擎
        try:
            children = [c for c in p.glob("basalt*")
                        if (c / "bin" / "basalt.exe").is_file()]
            if children:
                children.sort(key=lambda c: version_tuple(c.name), reverse=True)
                p = children[0]
        except OSError:
            pass
    exe = p / "bin" / ("basalt.exe" if os.name == "nt" else "basalt")
    try:
        stamp = f"{p.resolve()}:{p.stat().st_mtime_ns}:{exe.stat().st_mtime_ns}"
    except OSError:
        stamp = ""
    if use_cache and stamp and stamp in _CACHE:
        return dict(_CACHE[stamp])

    info = {"path": str(p), "name": p.name, "valid": False, "version": "",
            "size_mb": 0, "error": ""}
    if not p.is_dir():
        info["error"] = "目录不存在"
        return info
    if not exe.exists():
        info["error"] = "缺少 bin\\basalt.exe"
        return info
    info["size_mb"] = round(_dir_size(p) / 2 ** 20)
    reported = _run_version(exe)
    version = _ada_tag(reported) or releases.local_version(p, reported)
    info["reported"] = reported[:120]
    info["source"] = releases.variant(p, version, "unknown")
    if version:
        info["version"] = version
        info["valid"] = True
    else:
        info["error"] = "读不到版本号"
    if stamp:
        _CACHE[stamp] = dict(info)
    return info


def _load_registry() -> dict:
    data = _read_json(REGISTRY, {})
    if isinstance(data, list):
        data = {"items": data, "hidden": []}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("items", [])
    data.setdefault("hidden", [])
    return data


def _save_registry(data: dict) -> None:
    _write_json(REGISTRY, data)


def register(path: str | Path, source: str = "download") -> None:
    data = _load_registry()
    target = str(Path(path))
    for item in data["items"]:
        if item.get("path") == target:
            item["source"] = item.get("source") or source
            _save_registry(data)
            return
    data["items"].append({"path": target, "source": source,
                          "added_at": time.strftime("%Y-%m-%d %H:%M")})
    _save_registry(data)


def unregister(path: str | Path) -> None:
    data = _load_registry()
    target = str(Path(path))
    data["items"] = [i for i in data["items"] if i.get("path") != target]
    _save_registry(data)


def hide(path: str | Path) -> None:
    """从列表移除后别让扫描再把它捡回来。"""
    data = _load_registry()
    target = str(Path(path)).lower()
    if target not in [h.lower() for h in data["hidden"]]:
        data["hidden"].append(target)
        _save_registry(data)


def clear_hidden() -> int:
    data = _load_registry()
    count = len(data["hidden"])
    data["hidden"] = []
    _save_registry(data)
    return count


def is_hidden(path: str | Path) -> bool:
    target = str(Path(path)).lower()
    return target in [h.lower() for h in _load_registry()["hidden"]]


def scan(settings: dict) -> list[dict]:
    """仓库目录 + 旧布局（启动器同级）+ 手工登记，全部列出来。"""
    root = repo_root(settings)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    # 隐藏列表里已经不存在的目录顺手清掉
    registry = _load_registry()
    alive = [h for h in registry["hidden"] if Path(h).exists()]
    if alive != registry["hidden"]:
        registry["hidden"] = alive
        _save_registry(registry)
    # 列表来源：引擎仓库 + 当前引擎所在目录。
    # 换了引擎目录后，旧目录里的引擎就不该再出现；没设引擎目录时才回退到启动器同级。
    active_dir = str((settings or {}).get("engine_dir") or "").strip()
    if active_dir:
        try:
            active_parent = Path(active_dir).expanduser().resolve().parent
        except OSError:
            active_parent = cfg.APP_DIR.parent
    else:
        active_parent = cfg.APP_DIR.parent
    roots = [root, active_parent]
    found: dict[str, Path] = {}
    for base in roots:
        try:
            if not base.is_dir():
                continue
            for child in base.iterdir():
                if not (child.is_dir() and child.name.lower().startswith("basalt")):
                    continue
                if not (child / "bin").is_dir():
                    continue          # basalt_model 之类的数据目录
                if is_hidden(child):
                    continue
                found[str(child.resolve())] = child
        except OSError:
            continue
    for item in _load_registry()["items"]:
        p = Path(item.get("path") or "")
        if p.is_dir() and not is_hidden(p):
            found.setdefault(str(p.resolve()), p)

    active = str((settings or {}).get("engine_dir") or "")
    if active:
        try:
            folder = cfg.resolve_engine_dir(settings).resolve()
            active = str(folder)
            if (folder / "bin" / "basalt.exe").is_file():
                found.setdefault(active, folder)
        except OSError:
            pass

    out = []
    for path, folder in found.items():
        info = probe(folder)
        try:
            in_repo = folder.resolve().is_relative_to(root.resolve())
        except (OSError, ValueError):
            in_repo = False
        info["in_repo"] = in_repo
        info["active"] = str(Path(info["path"]).resolve()) == active
        info["newest"] = False
        out.append(info)
    out.sort(key=lambda x: version_tuple(x.get("version")), reverse=True)
    for row in out:
        if row["valid"] and row.get("source") == releases.source(settings):
            row["newest"] = True
            break
    return out


def active_engine(settings: dict) -> dict:
    path = str((settings or {}).get("engine_dir") or "")
    if not path:
        return {}
    return probe(cfg.resolve_engine_dir(settings))


def activate(settings: dict, path: str) -> tuple[bool, str]:
    info = probe(path, use_cache=False)
    if not info["valid"]:
        return False, f"这个目录不是可用的引擎：{info.get('error') or '校验失败'}"
    return True, info["version"]


def remove(settings: dict, path: str, delete_files: bool) -> tuple[bool, str]:
    p = Path(path)
    root = repo_root(settings)
    target = p.resolve()
    allowed = False
    for base in (root, cfg.APP_DIR.parent):
        try:
            allowed = allowed or target.is_relative_to(base.resolve())
        except (OSError, ValueError):
            pass
    if not allowed or not (target / "bin").is_dir() or not target.name.lower().startswith("basalt"):
        return False, "拒绝删除：不是一个引擎目录"
    unregister(p)
    hide(p)
    if delete_files:
        try:
            shutil.rmtree(p)
        except OSError as exc:
            return False, f"删除失败：{exc}"
        return True, "已删除引擎文件"
    return True, "已从列表移除（文件保留）"


def _asset_platform(name: str) -> str:
    low = name.lower()
    if "windows" in low:
        bit = "arm64" if "arm64" in low else "x64"
        return f"windows-{bit}"
    if "linux" in low:
        bit = "arm64" if "arm64" in low else "x64"
        return f"linux-{bit}"
    return "other"


def _mirror_prefix(settings: dict) -> str:
    wanted = str((settings or {}).get("engine_mirror") or "").strip()
    for item in MIRRORS:
        if item["id"] == wanted:
            return item["prefix"]
    return ""


def _fetch_json(url: str, etag: str = "") -> tuple[int, dict | list, str]:
    headers = {"User-Agent": "basalt-launcher", "Accept": "application/vnd.github+json"}
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), resp.headers.get("ETag", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return 304, {}, etag
        return exc.code, {}, etag
    except Exception:      # noqa: BLE001 -- 网络不可用 / 超时
        return 0, {}, etag


def _update_file(settings: dict) -> Path:
    # 旧版 engine_update.json 没有仓库标识，不能将它的 ETag 或资产用于新源。
    channel = "all" if settings.get("engine_include_prerelease") else "stable"
    return cfg.DATA_DIR / f"engine_update-{releases.source(settings)}-{channel}.json"


def cached_update(settings: dict) -> dict:
    data = _read_json(_update_file(settings), {})
    if isinstance(data, dict) and data.get("repo") == releases.REPOS[releases.source(settings)]:
        return data
    return {}


def update_view(settings: dict, rows: list[dict]) -> dict:
    source = releases.source(settings)
    update = cached_update(settings)
    latest = (update.get("latest") or {}).get("version")
    installed = [r["version"] for r in rows if r.get("valid") and r.get("source") == source]
    highest = max(installed, key=version_tuple, default="")
    unknown = source == "ada" and bool(highest) and "-ada." not in highest
    available = bool(_pick_asset(update))
    newer = bool(latest and version_tuple(latest) > version_tuple(highest))
    _BADGE.update(key=_badge_key(settings, update),
                  show=available and newer and not unknown and not update.get("error"))
    return {**update, "source": source, "installed": highest,
            "revision_unknown": unknown, "compatible_asset": available, "newer": newer}


def _badge_key(settings: dict, update: dict) -> tuple:
    return (_update_file(settings), update.get("checked_ts"), settings.get("engine_dir"),
            settings.get("engine_root"))


def update_badge(settings: dict, update: dict) -> bool:
    if not update.get("latest"):
        return False
    if _BADGE.get("key") != _badge_key(settings, update):
        update_view(settings, scan(settings))
    return bool(_BADGE.get("show"))


def auto_check(stop: threading.Event) -> None:
    """无需打开前端页面。设置在下一轮生效，后台只检查，不下载、不切换。"""
    while not stop.is_set():
        try:
            settings = cfg.load()
            if settings.get("engine_auto_check"):
                check_update(settings)
        except (OSError, ValueError, TypeError):
            pass
        stop.wait(60)


def check_update(settings: dict, force: bool = False) -> dict:
    with _UPDATE_LOCK:
        return _check_update(settings, force)


def _check_update(settings: dict, force: bool) -> dict:
    source = releases.source(settings)
    repo = releases.REPOS[source]
    cache = cached_update(settings)
    hours = max(1, float(settings.get("engine_check_hours") or 6))
    age = time.time() - float(cache.get("checked_ts") or 0)
    if cache and not force and 0 <= age < (900 if cache.get("error") else hours * 3600):
        return cache

    include_pre = bool(settings.get("engine_include_prerelease"))
    endpoint = "releases?per_page=20" if include_pre else "releases/latest"
    url = f"https://api.github.com/repos/{repo}/{endpoint}"
    status, data, etag = _fetch_json(url, cache.get("etag") or "")
    cache.update(repo=repo, checked_ts=time.time(), checked_at=time.strftime("%Y-%m-%d %H:%M"))

    if status == 304:
        cache["error"] = ""
        cfg._write_json(_update_file(settings), cache)
        return cache
    if status != 200:
        cache["error"] = ("GitHub 接口限流，请稍后再试" if status in (403, 429)
                          else "检查失败（网络不可用）" if status == 0
                          else f"检查失败（HTTP {status}）")
        cfg._write_json(_update_file(settings), cache)
        return cache

    candidates = data if isinstance(data, list) else [data]
    candidates = [r for r in candidates if isinstance(r, dict) and not r.get("draft")
                  and (include_pre or not r.get("prerelease"))
                  and releases.VERSION.search(r.get("tag_name") or "")]
    if not candidates:
        cache["error"] = "没有可用的发布版本"
        cfg._write_json(_update_file(settings), cache)
        return cache
    release = max(candidates, key=lambda r: version_tuple(r["tag_name"]))

    assets = []
    for asset in release.get("assets") or []:
        name = asset.get("name") or ""
        if not name.lower().endswith((".zip", ".tar.gz")):
            continue
        assets.append({
            "name": name,
            "platform": _asset_platform(name),
            "size": asset.get("size") or 0,
            "digest": asset.get("digest") or "",
            "url": asset.get("browser_download_url") or "",
        })

    tag = release.get("tag_name") or ""
    cache.update({
        "etag": etag,
        "error": "",
        "latest": {
            "version": tag.lstrip("v"),
            "tag": tag,
            "published_at": release.get("published_at") or "",
            "prerelease": bool(release.get("prerelease")),
            "html_url": release.get("html_url") or f"https://github.com/{repo}/releases",
            "notes": (release.get("body") or "")[:1200],
        },
        "assets": assets,
    })
    if source == "ada":
        _refresh_tags(repo)
    cfg._write_json(_update_file(settings), cache)
    return cache


def _pick_asset(cache: dict) -> dict | None:
    tag = (cache.get("latest") or {}).get("tag")
    want = f"basalt-{tag}-windows-{arch()}.zip"
    for asset in cache.get("assets") or []:
        if asset.get("name") == want:
            return asset
    return None


def cancel_download() -> tuple[bool, str]:
    with _LOCK:
        if not STATE["running"]:
            return False, "没有正在进行的下载"
        STATE["cancel"] = True
        STATE["phase"] = "cancelling"
        resp = _ACTIVE.get("resp")
    try:
        if resp is not None:
            resp.close()
    except Exception:      # noqa: BLE001
        pass
    return True, "正在取消"


def download_status() -> dict:
    with _LOCK:
        return dict(STATE)


def start_download(settings: dict, version: str = "") -> tuple[bool, str]:
    with _LOCK:
        if STATE["running"]:
            return False, "已有下载任务在进行"
        STATE.update({"running": True, "phase": "resolve", "version": version,
                      "done": 0, "total": 0, "speed": 0.0, "error": "", "message": "",
                      "path": "", "cancel": False})
    threading.Thread(target=_download_worker, args=(dict(settings), version), daemon=True).start()
    return True, "已开始下载"


def _set_state(**kwargs) -> None:
    with _LOCK:
        STATE.update(kwargs)


def _download_worker(settings: dict, version: str) -> None:
    try:
        cache = check_update(settings)
        if STATE.get("cancel"):
            raise RuntimeError("已取消")
        latest = cache.get("latest") or {}
        if cache.get("error"):
            raise RuntimeError(cache["error"])
        if version and version != latest.get("version"):
            raise RuntimeError("发布版本已变化，请重新检查后下载")
        version = latest.get("version") or ""
        _set_state(version=version)
        asset = _pick_asset(cache)
        if not asset:
            _set_state(running=False, phase="error", error="这个版本没有 Windows 安装包")
            return
        expected = (asset.get("digest") or "").removeprefix("sha256:")
        if not re.fullmatch("[0-9a-f]{64}", expected):
            raise RuntimeError("GitHub 未提供安装包 SHA-256，已停止自动安装")
        url = _mirror_prefix(settings) + asset["url"]
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        for leftover in DOWNLOAD_DIR.glob("*.part"):
            leftover.unlink(missing_ok=True)
        name = Path(asset["name"]).name
        target = DOWNLOAD_DIR / (name + ".part")
        _set_state(phase="download", total=asset.get("size") or 0, message="下载中")
        started = time.time()
        done = 0
        digest = hashlib.sha256()
        req = urllib.request.Request(url, headers={"User-Agent": "basalt-launcher"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(target, "wb") as fh:
            _ACTIVE["resp"] = resp
            try:
                total = int(resp.headers.get("Content-Length") or asset.get("size") or 0)
                _set_state(total=total)
                while True:
                    if STATE.get("cancel"):
                        raise RuntimeError("已取消")
                    reader = getattr(resp, "read1", resp.read)
                    chunk = reader(1024 * 256)
                    if not chunk:
                        break
                    fh.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    elapsed = max(0.001, time.time() - started)
                    _set_state(done=done, speed=done / elapsed)
            finally:
                _ACTIVE["resp"] = None
        if STATE.get("cancel"):
            raise RuntimeError("已取消")
        final = DOWNLOAD_DIR / name
        target.replace(final)
        target = final
        if digest.hexdigest() != expected:
            target.unlink(missing_ok=True)
            _set_state(running=False, phase="error", error="下载校验失败（哈希不一致），已删除")
            return

        _set_state(phase="install", message="解压中")
        installed = _install_zip(target, version, settings)
        target.unlink(missing_ok=True)
        if not installed:
            _set_state(running=False, phase="error", error="解压后校验失败")
            return
        register(installed["path"], "download")
        _ACTIVE["resp"] = None
        adopted = adopt_if_empty(settings, installed["path"])
        _set_state(running=False, phase="done", path=installed["path"],
                   message=(f"已安装 v{installed['version']}，并设为当前引擎" if adopted
                            else f"已安装 v{installed['version']}"))
    except Exception as exc:      # noqa: BLE001
        _ACTIVE["resp"] = None
        for leftover in DOWNLOAD_DIR.glob("*.part"):
            leftover.unlink(missing_ok=True)
        if STATE.get("cancel") or "已取消" in str(exc):
            _set_state(running=False, phase="cancelled", error="", message="已取消")
        else:
            _set_state(running=False, phase="error", error=f"下载失败：{exc}")


def adopt_if_empty(settings: dict, installed_path: str | Path) -> bool:
    """首次安装时固定到具体版本。已有引擎留给用户自行切换。"""
    try:
        installed = Path(installed_path).expanduser().resolve()
        fresh = cfg.load()
        current = cfg.resolve_engine_dir(fresh)
        if (current / "bin" / "basalt.exe").is_file() and current.resolve() != installed:
            return False
        fresh["engine_dir"] = str(installed)
        cfg.save(fresh)
        return True
    except Exception:      # noqa: BLE001
        return False


def _install_zip(zip_path: Path, version: str, settings: dict) -> dict | None:
    root = repo_root(settings)
    root.mkdir(parents=True, exist_ok=True)
    version = releases.version(version) or "unknown"
    staging = DOWNLOAD_DIR / f"staging-{version}-{time.time_ns()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    target = None
    try:
        with zipfile.ZipFile(zip_path) as zf:
            stage_root = staging.resolve()
            for info in zf.infolist():
                try:
                    dest = (staging / info.filename).resolve()
                except OSError:
                    return None
                if not dest.is_relative_to(stage_root):
                    return None       # 压缩包里有 .. / 绝对路径，拒绝解压
            zf.extractall(staging)
        entries = [p for p in staging.iterdir()]
        base = entries[0] if len(entries) == 1 and entries[0].is_dir() else staging
        if not (base / "bin" / "basalt.exe").is_file():
            return None
        inner = probe(base, use_cache=False)
        if inner.get("valid"):
            actual = inner["version"]
            if version != "unknown" and version.split("-")[0] != actual.split("-")[0]:
                return None
            if not version.startswith(actual + "-ada."):
                version = actual
        target = root / f"basalt-v{version}-windows-{arch()}"
        suffix = 2
        while target.exists():
            target = root / f"basalt-v{version}-windows-{arch()}-{suffix}"
            suffix += 1
        # 旧配置可能指向仓库根。写入新版前固定当前引擎，避免下载就切换（尤其是跨源）。
        current = cfg.resolve_engine_dir(settings)
        if current.parent.resolve() == root.resolve() and (current / "bin" / "basalt.exe").is_file():
            fresh = cfg.load()
            if Path(fresh.get("engine_dir") or "").resolve() == root.resolve():
                cfg.save(dict(fresh, engine_dir=str(current)))
        shutil.move(str(base), str(target))
    except Exception:      # noqa: BLE001 -- 损坏的 zip 等
        if target is not None and target.exists() and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        return None
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    info = probe(target, use_cache=False)
    if not info["valid"]:
        shutil.rmtree(target, ignore_errors=True)
        return None
    return info


def import_zip(settings: dict, zip_path: str) -> tuple[bool, str, dict | None]:
    path = Path(zip_path)
    if not path.is_file():
        return False, "文件不存在", None
    version = releases.version(path.name)
    installed = _install_zip(path, version or "unknown", settings)
    if not installed:
        return False, "压缩包里没有找到可用的引擎", None
    register(installed["path"], "import")
    adopted = adopt_if_empty(settings, installed["path"])
    suffix = "，并设为当前引擎" if adopted else ""
    return True, f"已安装 v{installed['version']}{suffix}", installed
