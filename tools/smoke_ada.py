"""Windows 实机集成测试：使用临时仓库，不切换用户的引擎，不加载模型。

python tools/smoke_ada.py --engine <现有 Ada 引擎> [--zip <本地发布包>]
未指定 --zip 时将联网下载最新包。需要 uv 和已安装的 cuBLAS 13。
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from launcher import engine, engines, fixers, probe, pyenv, settings as cfg


def smoke(base: Path, previous: Path, archive: str) -> None:
    cfg.APP_DIR = base
    cfg.DATA_DIR = base / "data"
    cfg.RUN_DIR = cfg.DATA_DIR / "runs"
    cfg.LOG_DIR = cfg.DATA_DIR / "logs"
    cfg.SETTINGS_FILE = cfg.DATA_DIR / "settings.json"
    engines.REGISTRY = cfg.DATA_DIR / "engines.json"
    engines.DOWNLOAD_DIR = cfg.DATA_DIR / "downloads"
    cfg.ensure_dirs()
    settings = cfg.save({"engine_dir": str(previous), "port": 38261})
    engines.register(previous, "local")
    if archive:
        ok, msg, installed = engines.import_zip(settings, archive)
        assert ok, msg
        folder = Path(installed["path"])
    else:
        engines._download_worker(settings, "")
        result = engines.download_status()
        assert result["phase"] == "done", result["error"]
        folder = Path(result["path"])
        assert engines.probe(folder)["version"] == engines.cached_update(settings)["latest"]["version"]
    assert folder.is_relative_to(base)
    assert cfg.resolve_engine_dir(cfg.load()) == previous
    assert "-ada." in folder.name
    print("Installed:", folder.name, flush=True)
    settings["engine_dir"] = str(folder)
    cfg.save(settings)
    assert cfg.resolve_engine_dir(cfg.load()) == folder
    if not fixers.find_cublas_dir(folder):
        fixers._copy_cublas(folder)
    fixers._fix_python(settings)
    assert pyenv.resolve(settings=settings)["deps_ok"]
    assert Path(pyenv.effective(settings)).is_relative_to(folder)
    checks = {i["key"]: i["status"] for i in probe.detect(settings)["items"]}
    for key in ("engine", "python", "gpu", "cuda"):
        assert checks[key] == "ok", (key, checks[key])
    print("Self-check:", checks)
    args = engine.manager.command(settings, cfg.RUN_DIR / "unused.config.json")
    assert args[1] == "serve" and args[-1] == pyenv.effective(settings)
    subprocess.run([args[0], "doctor", "--python", args[-1], "--gpu", "0", "--no-ui",
                    "--port", str(settings["port"])], cwd=folder, timeout=60, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", required=True, type=Path)
    parser.add_argument("--zip", default="")
    args = parser.parse_args()
    previous = args.engine.resolve()
    assert (previous / "bin" / "basalt.exe").is_file()
    uv = fixers._find_uv(previous)
    if uv:
        os.environ["PATH"] = str(Path(uv).parent) + os.pathsep + os.environ.get("PATH", "")
    os.environ.pop("UV_PROJECT_ENVIRONMENT", None)
    with tempfile.TemporaryDirectory() as tmp:
        smoke(Path(tmp), previous, args.zip)
    print("PASS")
