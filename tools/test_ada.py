"""离线回归：python tools/test_ada.py"""
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from launcher import engine, engine_runtime, engines, fixers, probe, pyenv, releases, settings as cfg


def release(tag, **fields):
    return dict(tag_name=tag, assets=[
        {"name": f"basalt-{tag}-linux-x64.tar.gz"},
        {"name": f"basalt-{tag}-windows-arm64.zip"},
        {"name": f"basalt-{tag}-windows-x64.zip"},
    ], **fields)


class Compatibility(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = dict(cfg.DEFAULTS, engine_root=str(self.root / "engines"))
        for obj, name, value in (
            (cfg, "DATA_DIR", self.root / "data"), (cfg, "APP_DIR", self.root),
            (cfg, "SETTINGS_FILE", self.root / "data" / "settings.json"),
            (cfg, "ensure_dirs", lambda: None), (engines, "REGISTRY", self.root / "registry.json"),
            (engines, "DOWNLOAD_DIR", self.root / "downloads"), (engines, "arch", lambda: "x64"),
        ):
            mock = patch.object(obj, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        engines._CACHE.clear()
        pyenv.invalidate()

    def test_sort(self):
        key = releases.version_key
        self.assertGreater(key("basalt-v0.12.0-ada.10-windows-x64"), key("0.12.0-ada.9"))
        self.assertGreater(key("v0.12.1-ada.1"), key("0.12.0-ada.99"))
        self.assertEqual(key("0.12.0 (f0a841c90b)"), key("v0.12.0-windows-x64"))

    def test_update_sources_and_previews(self):
        cfg._write_json(cfg.DATA_DIR / "engine_update.json", {"latest": {"version": "9.9.9"}})
        ada = self.settings
        official = dict(ada, engine_source="official")
        pre = dict(ada, engine_include_prerelease=True)
        with patch.object(engines, "_fetch_json", side_effect=[
            (200, release("v0.12.0-ada.3"), "ada"),
            (200, [{"name": "v0.12.0-ada.3", "commit": {"sha": "f0a841c90b123"}}], ""),
            (200, release("v0.12.0"), "official"),
            (200, [release("v0.12.0-ada.9"), release("v0.12.0-ada.10", prerelease=True),
                   release("v0.13.0-ada.1", draft=True)], "preview"),
            (200, [], ""),
        ]) as fetch:
            self.assertEqual(engines.cached_update(ada), {})
            cache = engines.check_update(ada)
            self.assertEqual(engines._pick_asset(cache)["name"], "basalt-v0.12.0-ada.3-windows-x64.zip")
            self.assertEqual(engines._ada_tag("v0.12.0 (f0a841c90b)"), "0.12.0-ada.3")
            self.assertEqual(engines.check_update(official)["latest"]["version"], "0.12.0")
            self.assertEqual(engines.check_update(pre)["latest"]["version"], "0.12.0-ada.10")
            self.assertEqual(engines.check_update(ada)["etag"], "ada")
            self.assertEqual(fetch.call_count, 5)
            self.assertIn("KurrynDev13/Basalt-Ada/releases/latest", fetch.call_args_list[0].args[0])
            self.assertIn("jesdga95/basalt/releases/latest", fetch.call_args_list[2].args[0])
            self.assertIn("releases?per_page=", fetch.call_args_list[3].args[0])
        with patch.object(engines, "_fetch_json", side_effect=[(403, {}, "ada"), (304, {}, "ada")]):
            self.assertTrue(engines.check_update(ada, True)["error"])
            self.assertFalse(engines.check_update(ada, True)["error"])
        rows = [dict(valid=True, source="official", version="1.0.0"),
                dict(valid=True, source="ada", version="0.12.0-ada.2")]
        self.assertTrue(engines.update_view(ada, rows)["newer"])
        rows[-1]["version"] = "0.12.0-ada.3"
        self.assertFalse(engines.update_view(ada, rows)["newer"])

    def test_auto_check_toggle(self):
        for enabled in (False, True):
            stop = threading.Event()
            def load():
                stop.set()
                return {"engine_auto_check": enabled}
            with patch.object(cfg, "load", load), patch.object(engines, "check_update") as check:
                engines.auto_check(stop)
                self.assertEqual(check.called, enabled)

    def test_install_retains_revision_and_explicit_selection(self):
        with patch.object(engines, "_run_version", return_value="v0.12.0 (abc1234567)"):
            for rev in (2, 10):
                name = f"basalt-v0.12.0-ada.{rev}-windows-x64"
                archive = self.root / f"{name}.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr(f"{name}/bin/basalt.exe", b"test")
                info = engines._install_zip(archive, releases.version(name), self.settings)
                self.assertEqual(info["version"], f"0.12.0-ada.{rev}")
                if rev == 2:
                    self.settings["engine_dir"] = info["path"]
                    cfg.save(self.settings)
            self.assertEqual(cfg.resolve_engine_dir(cfg.load()), Path(self.settings["engine_dir"]))
            self.assertEqual(cfg.resolve_engine_dir({"engine_dir": str(self.root / "engines")}).name, name)

    def test_renamed_directory_with_two_archives(self):
        (self.root / "bin").mkdir()
        (self.root / "bin" / "basalt.exe").write_bytes(b"installed")
        for rev, contents in ((2, b"installed"), (3, b"different")):
            name = f"basalt-v0.12.0-ada.{rev}-windows-x64"
            with zipfile.ZipFile(self.root / (name + ".zip"), "w") as zf:
                zf.writestr(f"{name}/bin/basalt.exe", contents)
        self.assertEqual(releases.local_version(self.root, "v0.12.0"), "0.12.0-ada.2")

    def test_driver_and_cublas(self):
        folder = self.root.resolve() / "bin"
        folder.mkdir()
        # 仅写 x64 PE 头；保留 signed_pair 的实际检查，模拟外部验签结果。
        image = struct.pack("<2s58xI4sH", b"MZ", 64, b"PE\0\0", 0x8664)
        with patch.dict(os.environ, PATH="", SystemRoot=str(self.root)), \
                patch.object(engine_runtime, "_verified", {}), patch("subprocess.run") as verify:
            (folder / fixers.CUDA_DLLS[0]).write_bytes(image)
            self.assertIsNone(fixers.find_cublas_dir(self.root))
            verify.assert_not_called()
            (folder / fixers.CUDA_DLLS[1]).write_bytes(image)
            verify.return_value.returncode = 1
            self.assertIsNone(fixers.find_cublas_dir(self.root))
            verify.assert_called_once()
            verify.return_value.returncode = 0
            self.assertEqual(fixers.find_cublas_dir(self.root), folder)
            with patch.object(fixers, "_persist_user_path") as persist:
                fixers._fix_cuda(dict(engine_dir=str(self.root)))
                persist.assert_not_called()
        cuda = dict(driver_cuda="13.3", runtime_dll=True, cublas=True, cublas_dir=str(folder))
        self.assertEqual(probe.cuda_check(self.root, cuda, "610.88")["status"], "ok")
        self.assertEqual(probe.cuda_check(self.root, cuda, "579.99")["status"], "fail")

    def test_status_without_ready_log(self):
        mgr = type(engine.manager)()
        mgr.phase = "starting"
        mgr.port, mgr.model_name = 8092, "Demo"
        with patch.object(mgr, "running", return_value=True), \
                patch.object(engine.listeners, "lookup", return_value=None), \
                patch.object(engine, "port_free", return_value=False), \
                patch.object(engine, "http_json", side_effect=[
                    {"service": "basalt", "loaded": True, "model": "Demo"},
                    {"data": [{"id": "Demo", "status": {"value": "loaded"}}]},
                    {"loaded": True, "model": "Demo"}]):
            self.assertEqual(mgr.status({})["phase"], "loaded")
            mgr.phase = "stopping"
            self.assertEqual(mgr.status({})["phase"], "stopping")

    def test_gpu_selection(self):
        gpus = [dict(index=i, name="GPU", vram_total_mib=16376, compute=cc, driver="610.88", temp_c=40)
                for i, cc in enumerate(["12.0", "8.9"])]
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=""):
            self.assertEqual(probe.gpu_check(probe.selected_gpus({"gpu": "1"}, gpus), True)["status"], "ok")
            self.assertEqual(probe.gpu_check(gpus, True)["status"], "fail")
            self.assertEqual(probe.gpu_check(gpus, False)["status"], "ok")
            self.assertFalse(probe.selected_gpus({"gpu": "2"}, gpus))
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="1,0"):
            self.assertEqual(probe.selected_gpus({"gpu": "0"}, gpus)[0]["index"], 1)

    def test_python_range_and_engine_switch(self):
        spec = ">=3.12, <3.15"
        for ver, ok in [("3.11.9", False), ("3.12.0", True), ("3.14.2", True), ("3.15.0", False)]:
            self.assertEqual(pyenv.supported(ver, spec), ok)
        for i in (1, 2):
            folder = self.root / f"engine{i}"
            executable = folder / ".venv" / "Scripts" / "python.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            (folder / "pyproject.toml").write_text(
                f'[project]\nrequires-python = "{spec}"\ndependencies = ["numpy==2.5.3"]\n'
                '[dependency-groups]\ntest = ["pytest==1"]')
            self.assertEqual(pyenv.requirements(folder), (spec, {"numpy": "2.5.3"}))
            with patch.object(pyenv, "_run", return_value=(0, json.dumps(["3.13.18", []]))):
                settings = dict(engine_dir=str(folder), python=sys.executable)
                self.assertEqual(pyenv.resolve(settings=settings)["path"], str(executable))
                self.assertEqual(pyenv.effective(settings), str(executable))
        with patch.object(pyenv, "_run", return_value=(0, json.dumps(["3.15.3", []]))):
            self.assertFalse(pyenv.resolve(force=True, settings=settings)["deps_ok"])


if __name__ == "__main__":
    unittest.main()
