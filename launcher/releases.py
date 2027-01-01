"""Basalt 与 Basalt-Ada 的发布源、版本排序及本地发行版识别。"""
from __future__ import annotations

import re
import zipfile
import zlib
from pathlib import Path

REPOS = {"ada": "KurrynDev13/Basalt-Ada", "official": "jesdga95/basalt"}
VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-ada\.(\d+))?", re.I)


def source(settings: dict) -> str:
    return "official" if settings.get("engine_source") == "official" else "ada"


def version(text: str) -> str:
    match = VERSION.search(str(text or ""))
    return match[0].lower().lstrip("v") if match else ""


def version_key(text: str) -> tuple[int, ...]:
    match = VERSION.search(str(text or ""))
    return tuple(map(int, match.groups("0"))) if match else (0, 0, 0, 0)


def variant(folder: Path, ver: str = "", fallback: str = "ada") -> str:
    """更新源只作兜底；切换检查源不能改变当前引擎的硬件要求。"""
    if "-ada." in ver.lower() or re.search(r"basalt-ada\b|-ada\.\d+", folder.name, re.I):
        return "ada"
    try:
        with (folder / "README.md").open(encoding="utf-8", errors="replace") as fh:
            header = fh.read(4096).lower()
        if "basalt-ada" in header:
            return "ada"
        if "basalt" in header:
            return "official"
    except OSError:
        pass
    return "official" if version(folder.name) else fallback


def local_version(folder: Path, reported: str) -> str:
    """Ada 的 --version 通常只有基础版本。识别保留了原目录名或原 ZIP 的部署。"""
    binary = version(reported)
    named = version(folder.name)
    if not binary or "-ada." in binary:
        return binary or named
    if named.startswith(binary + "-ada."):
        return named
    # 用户可能将多个 ZIP 放在同一目录。匹配 exe 的长度和 CRC，避免认成下载后未解压的版本。
    # 这里只识别版本；联网下载另按 GitHub 发布的 SHA-256 校验。
    exe = folder / "bin" / "basalt.exe"
    crc = None
    for archive in folder.glob(f"basalt-v{binary}-ada.*-windows-x64.zip"):
        tag = version(archive.name)
        if not tag.startswith(binary + "-ada."):
            continue
        try:
            with zipfile.ZipFile(archive) as zf:
                entry = zf.getinfo(f"{archive.stem}/bin/basalt.exe")
            if entry.file_size != exe.stat().st_size:
                continue
            if crc is None:
                crc = 0
                with exe.open("rb") as fh:
                    while block := fh.read(1024 * 1024):
                        crc = zlib.crc32(block, crc)
            if crc == entry.CRC:
                return tag
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
    return binary
