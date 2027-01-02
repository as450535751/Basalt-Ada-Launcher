"""Offline Windows archive/runtime regression. Uses only generated files and fake releases."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from email.message import Message
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, engines, engine_runtime as rt, fixers, gpu_plan, pyenv, settings as cfg

VERSION = "0.12.0-ada.4"
PROJECT = '[project]\nrequires-python = ">=3.12, <3.16"\ndependencies = ["pyyaml==6.0.5"]\n'
LOCK = 'requires-python = ">=3.12, <3.16"\n[[package]]\nname = "pyyaml"\nversion = "6.0.5"\n'
FILES = {"bin/basalt.exe": "fixture", "bin/basalt": "fixture", "pyproject.toml": PROJECT,
         "uv.lock": LOCK, "docs/configuration/doctor-json.md": "fixture"}


def response(python="ok", cuda="ok", *, code=0):
    checks = [dict(id="python", status=python), dict(id="cublas", status=cuda), dict(id="video", status="warn")]
    return subprocess.CompletedProcess([], code, json.dumps(dict(checks=checks)).encode(), b"")


class Runtime(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "app"
        self.old = self.root / "engines/basalt-v0.12.0-ada.3-windows-x64"
        self.new = self.root / "engines/basalt-v0.12.0-ada.4-windows-x64"
        self.make_engine(self.old)
        self.make_engine(self.new)
        self.data = self.root / "data"
        self.enterContext(patch.multiple(cfg, APP_DIR=self.root, DATA_DIR=self.data, LOG_DIR=self.data / "logs",
                                         RUN_DIR=self.data / "runs", SETTINGS_FILE=self.data / "settings.json",
                                         MODELS_FILE=self.data / "models.json", _PREVIEW={}))
        self.enterContext(patch.multiple(engines, REGISTRY=self.data / "registry.json", _CACHE={},
                                         DOWNLOAD_DIR=self.data / "downloads", arch=lambda: "x64",
                                         STATE=dict(engines.STATE, running=False, cancel=False, phase="")))
        self.enterContext(patch.multiple(rt, _results={}, _verified={}, _lock=threading.Lock(), _preparing=None))
        self.enterContext(patch.multiple(fixers, STATE=dict(fixers.STATE, running=False), CUDA_ROOT=self.root / "cuda"))
        self.enterContext(patch.object(engines, "_run_version", return_value="v0.12.0"))
        self.enterContext(patch.object(engine, "manager", engine.EngineManager()))
        self.enterContext(patch.dict(os.environ, PATH="", CUDA_PATH="", SystemRoot=str(self.root)))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.settings = dict(engine_dir=str(self.old), engine_root=str(self.old.parent), models_dirs=[str(self.root)])
        cfg.save(self.settings)
        self.addCleanup(pyenv.invalidate)

    @staticmethod
    def make_engine(folder):
        for name, content in FILES.items():
            dest = folder / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_text(content, encoding="utf-8")

    @staticmethod
    def pair(folder, machine=0x8664):
        folder.mkdir(exist_ok=True, parents=True)
        for filename in rt.DLLS:
            data = b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\0\0" + machine.to_bytes(2, "little")
            (folder / filename).write_bytes(data)

    def cache(self):
        archive = self.root / f"basalt-v{VERSION}-windows-x64.zip"
        with zipfile.ZipFile(archive, "w") as out:
            for name, text in FILES.items():
                out.writestr(archive.stem + "/" + name, text)
        asset = dict(name=archive.name, size=archive.stat().st_size, url=archive.as_uri(),
                     digest="sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest())
        return dict(latest=dict(version=VERSION, tag="v" + VERSION), assets=[asset])

    def download(self, cache, local=True):
        engines._set_state(running=True, phase="resolve")
        with patch.object(engines, "check_update", return_value=cache):
            engines._download_worker(self.settings, VERSION, local)
        return engines.download_status()

    def post(self, folder, local=True, *, target="runtime"):
        handler = object.__new__(api.Handler)
        handler.server = Mock(server_address=("127.0.0.1", 8799))
        handler.headers = Message()
        handler.headers["Host"] = "127.0.0.1:8799"
        handler._remote = lambda: not local
        replies = []
        handler._json = lambda data, code=200: replies.append((code, data))
        handler._post("/api/fix/run", dict(target=target, engine_dir=str(folder)))
        return replies[0]

    def test_download_after_digest_preserves_selected_version(self):
        selected = cfg.SETTINGS_FILE.read_bytes()
        with patch.object(rt, "prepare") as prepare:
            result = self.download(self.cache())
        self.assertEqual(result["phase"], "done")
        self.assertEqual(prepare.call_args.args[0], Path(result["path"]))
        self.assertNotEqual(Path(result["path"]), self.new)
        self.assertEqual(selected, cfg.SETTINGS_FILE.read_bytes())
        self.assertEqual((self.new / "uv.lock").read_text(), LOCK)

    def test_bad_digest_never_installs_or_prepares(self):
        cache = self.cache()
        cache["assets"][0]["digest"] = "sha256:" + "0" * 64
        with patch.object(rt, "prepare") as prepare:
            self.assertEqual(self.download(cache)["phase"], "error")
        prepare.assert_not_called()
        self.assertFalse(list(engines.DOWNLOAD_DIR.iterdir()))
        self.assertFalse(engines.REGISTRY.exists())

    def test_nonlocal_download_does_not_prepare(self):
        with patch.object(rt, "prepare") as prepare:
            self.assertEqual(self.download(self.cache(), local=False)["phase"], "done")
        prepare.assert_not_called()

    def test_download_without_cuda_retains_install_and_reason(self):
        with patch.object(rt, "_prepare_python") as python:
            result = self.download(self.cache())
        python.assert_not_called()
        self.assertEqual(result["phase"], "incomplete")
        installed = Path(result["path"])
        self.assertEqual(rt.details(installed), ("incomplete", rt.NO_CUDA))
        self.assertEqual(cfg.resolve_engine_dir(cfg.load()), self.old)
        row = next(row for row in engines.scan(cfg.load()) if Path(row["path"]) == installed)
        self.assertEqual(row["runtime_error"], result["error"])
        engines.runtime_repaired(self.old)
        self.assertEqual(engines.download_status()["phase"], "incomplete")
        engines.runtime_repaired(installed)
        self.assertEqual(engines.download_status()["phase"], "done")
        self.assertEqual(engines.download_status()["error"], "")

    def test_concurrent_imports_publish_distinct_versions(self):
        name = self.cache()["assets"][0]["name"]
        cfg._write_json(cfg.SETTINGS_FILE, dict(engine_dir=str(self.old.parent), extra_setting="fixture"))
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(lambda _: engines.import_zip(self.settings, str(self.root / name)), range(2)))
        self.assertTrue(all(row[0] for row in rows))
        self.assertEqual(len({row[2]["path"] for row in rows}), 2)
        self.assertEqual(len(engines._load_registry()["items"]), 2)
        self.assertEqual(cfg.read_stored(), dict(engine_dir=str(self.new), extra_setting="fixture"))
        self.assertFalse(list(self.new.parent.glob(".install-*")))

    def test_manual_rejects_stale_remote_running(self):
        with patch.object(fixers, "start") as start:
            self.assertEqual(self.post(self.new)[0], 409)
            self.assertEqual(self.post(self.old, local=False)[0], 403)
            with patch.object(engine.manager, "running", return_value=True):
                self.assertEqual(self.post(self.old)[0], 409)
        start.assert_not_called()

    def test_manual_reserves_before_return_and_blocks_races(self):
        with patch.object(threading.Thread, "start", autospec=True) as start:
            code, data = self.post(self.old)
            self.assertEqual(code, 200)
            self.assertEqual(fixers.status()["job"], data["job"])
            self.assertEqual(rt.status(self.old), "preparing")
            self.assertFalse(cfg.engine_ready(self.settings)[0])
            self.assertEqual(self.post(self.old)[0], 409)
            self.assertIsNone(api._commit_engine_switch(str(self.old), str(self.new))[0])
            self.assertFalse(engines.remove(self.settings, str(self.old), True)[0])
            with self.assertRaises(rt.NotReady):
                rt.prepare(self.new, self.settings, Mock())
            with patch.object(rt, "prepare_reserved") as prepare:
                start.call_args.args[0].run()
                self.assertEqual(prepare.call_args.args[0], self.old)
        self.assertEqual(fixers.status()["phase"], "done")
        self.assertFalse(rt.busy(self.old))
        self.assertEqual(cfg.resolve_engine_dir(cfg.load()), self.old)

    def test_failed_worker_start_releases_reservation(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError):
            self.assertFalse(fixers.start("runtime", self.settings)[0])
        self.assertFalse(fixers.status()["running"] or rt.busy(self.old))

    def test_offline_uv_failure_removes_only_new_environment(self):
        old = self.old / ".venv"
        old.mkdir()
        (old / "keep").touch()
        with patch.object(fixers, "_find_uv", return_value="uv"), patch.dict(os.environ, VIRTUAL_ENV=str(old),
                UV_PROJECT_ENVIRONMENT=str(old), UV_OFFLINE="1"), patch.object(subprocess, "run", return_value=response(code=1)) as run:
            with self.assertRaisesRegex(rt.NotReady, "Python"):
                rt._prepare_python(self.new)
        self.assertEqual(run.call_args.kwargs["cwd"], self.new)
        env = run.call_args.kwargs["env"]
        self.assertNotIn("VIRTUAL_ENV", env)
        self.assertEqual(env["UV_PROJECT_ENVIRONMENT"], str(self.new / ".venv"))
        self.assertEqual(env["UV_OFFLINE"], "1")
        self.assertIn("--locked", run.call_args.args[0])
        self.assertIn("--no-build", run.call_args.args[0])
        self.assertFalse((self.new / ".venv").exists())
        self.assertTrue((old / "keep").exists())

    def test_existing_wrong_python_not_modified(self):
        exe = self.new / ".venv/Scripts/python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"old")
        with patch.object(pyenv, "inspect", return_value=dict(deps_ok=False)), patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(rt.NotReady, "不匹配"):
                rt._prepare_python(self.new)
        run.assert_not_called()
        self.assertEqual(exe.read_bytes(), b"old")

    def mock_repair(self, *, code=0, healthy=True):
        """Emulate a sync that writes files even if it eventually fails."""
        def sync(cmd, **kwargs):
            exe = Path(kwargs["env"]["UV_PROJECT_ENVIRONMENT"]) / "Scripts/python.exe"
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_bytes(b"new")
            return subprocess.CompletedProcess(cmd, code, "", "")

        def inspect(path, folder, force):
            return dict(deps_ok=healthy and Path(path).read_bytes() == b"new", missing="fixture")

        self.enterContext(patch.object(fixers, "_find_uv", return_value="uv"))
        self.enterContext(patch.object(pyenv, "resolve", return_value={}))
        self.enterContext(patch.object(pyenv, "inspect", side_effect=inspect))
        return self.enterContext(patch.object(subprocess, "run", side_effect=sync))

    def test_explicit_repair_preserves_old_environment_and_other_versions(self):
        exe = self.new / ".venv/Scripts/python.exe"
        other = self.old / ".venv/Scripts/python.exe"
        for path in (exe, other):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"original")
        settings = cfg.SETTINGS_FILE.read_bytes()
        run = self.mock_repair()
        with patch.dict(os.environ, UV_PROJECT_ENVIRONMENT=str(other.parents[1]), VIRTUAL_ENV=str(other.parents[1])):
            fixers._fix_python(dict(engine_dir=str(self.new)))
        run.assert_called_once()
        self.assertIn("--locked", run.call_args.args[0])
        self.assertIn("--no-build", run.call_args.args[0])
        env = run.call_args.kwargs["env"]
        self.assertEqual(Path(env["UV_PROJECT_ENVIRONMENT"]), self.new / ".venv")
        self.assertNotIn("VIRTUAL_ENV", env)
        self.assertEqual(exe.read_bytes(), b"new")
        self.assertEqual([p.read_bytes() for p in self.new.rglob("python.exe") if p != exe], [b"original"])
        self.assertEqual(other.read_bytes(), b"original")
        self.assertEqual(cfg.SETTINGS_FILE.read_bytes(), settings)

    def test_explicit_repair_rolls_back_failed_sync(self):
        exe = self.old / ".venv/Scripts/python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"original")
        before = set(self.old.iterdir())
        self.mock_repair(code=1)
        with self.assertRaises(RuntimeError):
            fixers._fix_python(self.settings)
        self.assertEqual(exe.read_bytes(), b"original")
        self.assertEqual(set(self.old.iterdir()), before)

    def test_legacy_locked_partial_environment_restored_on_bad_dependencies(self):
        (self.old / "docs/configuration/doctor-json.md").unlink()
        venv = self.old / ".venv"
        venv.mkdir()
        (venv / "keep").touch()
        self.mock_repair(healthy=False)
        with self.assertRaises(RuntimeError):
            fixers._fix_python(self.settings)
        self.assertEqual(list(venv.iterdir()), [venv / "keep"])

    def test_explicit_repair_does_not_resync_healthy_venv(self):
        exe = self.old / ".venv/Scripts/python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"new")
        run = self.mock_repair()
        fixers._fix_python(self.settings)
        run.assert_not_called()
        self.assertEqual(list(self.old.rglob("python.exe")), [exe])

    def test_missing_uv_or_legacy_lock_never_repairs_in_place(self):
        (self.old / "docs/configuration/doctor-json.md").unlink()
        exe = self.old / ".venv/Scripts/python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"original")
        broken = dict(path=str(exe), deps_ok=False)
        with patch.object(fixers, "_find_uv", return_value=""), patch.object(pyenv, "inspect", return_value=broken), \
                patch.object(pyenv, "resolve", return_value=broken), patch.object(fixers, "_pip_install") as pip, \
                patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(rt.NotReady, "uv"):
                fixers._fix_python(self.settings)
            (self.old / "uv.lock").unlink()
            with self.assertRaisesRegex(rt.NotReady, "uv.lock"):
                fixers._fix_python(self.settings)
            run.assert_not_called()
            pip.assert_not_called()
        self.assertEqual(exe.read_bytes(), b"original")
        self.assertEqual(list(self.old.glob(".venv*")), [self.old / ".venv"])

    def test_repair_refuses_redirected_venv_or_interpreter(self):
        venv = self.new / ".venv"
        exe = venv / "Scripts/python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"original")
        resolve = Path.resolve
        for redirected in (venv, exe):
            def redirect(path, *args, **kwargs):
                if path == redirected:
                    return self.old / path.relative_to(self.new)
                return resolve(path, *args, **kwargs)

            with self.subTest(name=redirected.name), patch.object(Path, "resolve", redirect), \
                    patch.object(pyenv, "inspect") as inspect, patch.object(subprocess, "run") as run:
                with self.assertRaisesRegex(rt.NotReady, "其他目录"):
                    fixers._fix_python(dict(engine_dir=str(self.new)))
                inspect.assert_not_called()
                run.assert_not_called()
        self.assertEqual(exe.read_bytes(), b"original")

    def test_repair_timeout_restores_partial_venv_then_retry_succeeds(self):
        venv = self.old / ".venv"
        venv.mkdir()
        (venv / "keep").touch()
        self.mock_repair()
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("uv", 900)):
            with self.assertRaises(rt.NotReady):
                fixers._fix_python(self.settings)
        self.assertEqual(list(venv.iterdir()), [venv / "keep"])
        fixers._fix_python(self.settings)
        self.assertEqual((venv / "Scripts/python.exe").read_bytes(), b"new")
        self.assertFalse((venv / "keep").exists())
        self.assertEqual(len(list(self.old.rglob("keep"))), 1)

    def test_repair_restore_conflict_keeps_original_and_reports_backup(self):
        venv = self.old / ".venv"
        venv.mkdir()
        (venv / "keep").touch()
        self.mock_repair(code=1)
        rename = Path.rename

        def conflict(path, target):
            if target == venv:
                raise PermissionError("fixture")
            return rename(path, target)

        with patch.object(Path, "rename", conflict), self.assertRaises(rt.NotReady) as error:
            fixers._fix_python(self.settings)
        backup, = self.old.glob(".venv-backup-*")
        self.assertTrue((backup / ".venv/keep").is_file())
        self.assertIn(backup.name, str(error.exception))
        self.assertNotIn(str(self.root), str(error.exception))

    def test_legacy_locked_repair_reserves_target_until_finished(self):
        (self.old / "docs/configuration/doctor-json.md").unlink()
        (self.old / ".venv").mkdir()
        sync = self.mock_repair()
        with patch.object(threading.Thread, "start", autospec=True) as start:
            self.assertEqual(self.post(self.old, target="python")[0], 200)
            try:
                self.assertTrue(rt.busy(self.old))
                self.assertFalse(engines.remove(self.settings, str(self.old), True)[0])
            finally:
                start.call_args.args[0].run()
        self.assertFalse(rt.busy(self.old))
        self.assertEqual(fixers.status()["phase"], "done")
        self.assertEqual((self.old / ".venv/Scripts/python.exe").read_bytes(), b"new")
        sync.assert_called_once()
        self.assertIn("--locked", sync.call_args.args[0])

    def test_lock_and_project_must_agree(self):
        for invalid in (LOCK.replace("6.0.5", "6.0.3"), "", LOCK.replace("3.16", "3.14"), "not toml"):
            (self.new / "uv.lock").write_text(invalid)
            with self.assertRaisesRegex(rt.NotReady, "uv.lock"):
                rt.prepare(self.new, self.settings, Mock())
            self.assertFalse(rt.busy(self.new))
        (self.new / "uv.lock").unlink()
        self.assertEqual(rt.details(self.new), ("incomplete", rt.INVALID_LOCK))
        with self.assertRaises(rt.NotReady):
            fixers._fix_python(dict(engine_dir=str(self.new)))

    def test_wrong_architecture_does_not_invoke_powershell(self):
        self.pair(self.new / "bin", 0xAA64)
        with patch.object(subprocess, "run") as run:
            self.assertFalse(rt.signed_pair(self.new / "bin"))
        run.assert_not_called()

    def test_signature_failure_and_cache_invalidation(self):
        source = self.old / "bin"
        self.pair(source)
        with patch.object(subprocess, "run", side_effect=[response(code=1), response(), response(code=1)]) as run:
            self.assertFalse(rt.signed_pair(source))
            self.assertTrue(rt.signed_pair(source))
            self.assertTrue(rt.signed_pair(source))
            with (source / rt.DLLS[0]).open("ab") as out:
                out.write(b"change")
            self.assertFalse(rt.signed_pair(source))
        self.assertEqual(run.call_count, 3)
        args = run.call_args.args[0]
        self.assertEqual(run.call_args.kwargs["env"]["PSModulePath"], str(Path(args[0]).parent / "Modules"))
        for expected in ["Get-AuthenticodeSignature", "NVIDIA Corporation", "OriginalFilename", "FileVersion", "FileDescription"]:
            self.assertIn(expected, args[-1])

    def test_changed_during_verification_is_not_trusted(self):
        folder = self.new / "bin"
        self.pair(folder)

        def changed(*args, **kwargs):
            (folder / rt.DLLS[1]).write_bytes(b"incomplete")
            return response()

        with patch.object(subprocess, "run", side_effect=changed):
            self.assertIsNone(fixers.find_cublas_dir(self.new))
        self.assertNotIn(folder, rt._verified)

    def test_local_partial_pair_always_wins_over_shared(self):
        self.pair(rt.shared_dir())
        (self.new / "bin" / rt.DLLS[0]).touch()
        with patch.object(rt, "signed_pair", side_effect=lambda p: p == rt.shared_dir()):
            self.assertIsNone(rt.shared_for(self.new))
            self.assertIsNone(fixers.find_cublas_dir(self.new))
            self.assertEqual(rt.child_env(self.new)["PATH"], "")
            with self.assertRaisesRegex(rt.NotReady, "不完整"):
                rt._prepare_cuda(self.new, self.settings)
        self.assertFalse((self.new / "bin" / rt.DLLS[1]).exists())

    def test_wrong_local_pair_never_falls_back_to_path(self):
        self.pair(self.new / "bin")
        self.pair(self.old / "bin")
        with patch.dict(os.environ, PATH=str(self.old / "bin")), patch.object(rt, "signed_pair", side_effect=lambda p: p == self.old / "bin"):
            self.assertIsNone(fixers.find_cublas_dir(self.new))
            self.assertEqual(rt.doctor(self.new, "python"), rt.INVALID)
            with self.assertRaisesRegex(rt.NotReady, "签名"):
                rt._prepare_cuda(self.new, self.settings)

    def test_legacy_discovery_verifies_bin_and_path(self):
        (self.old / "docs/configuration/doctor-json.md").unlink()
        path = self.root / "on-path"
        self.pair(path)
        with patch.dict(os.environ, PATH=str(path)), patch.object(subprocess, "run", return_value=response(code=1)) as run:
            self.assertIsNone(fixers.find_cublas_dir(self.old))
            run.assert_called_once()
            run.return_value = response()
            self.assertEqual(fixers.find_cublas_dir(self.old), path)
            local = self.old / "bin"
            (local / rt.DLLS[0]).touch()
            self.assertIsNone(fixers.find_cublas_dir(self.old))
            self.pair(local, machine=0xAA64)
            self.assertIsNone(fixers.find_cublas_dir(self.old))
            self.assertEqual(run.call_count, 2)
            self.pair(local)
            run.return_value = response(code=1)
            self.assertIsNone(fixers.find_cublas_dir(self.old))
            run.return_value = response()
            self.assertEqual(fixers.find_cublas_dir(self.old), local)
            with patch.object(fixers, "_persist_user_path") as persist:
                rt._prepare_cuda(self.old, self.settings)
                fixers._fix_cuda(self.settings)
                persist.assert_not_called()
            self.assertFalse(rt.shared_dir().exists())

    def test_first_bad_path_pair_blocks_fallback_and_doctor(self):
        first, later = self.root / "first", self.root / "later"
        first.mkdir()
        (first / rt.DLLS[0]).touch()
        self.pair(later)
        with patch.dict(os.environ, PATH=os.pathsep.join(map(str, (first, later)))), \
                patch.object(rt, "signed_pair", side_effect=lambda p: p == later or p.name == "pair"), \
                patch.object(subprocess, "run") as run:
            for partial in (True, False):
                with self.subTest(partial=partial):
                    if not partial:
                        self.pair(first)
                    self.assertIsNone(fixers.find_cublas_dir(self.new))
                    self.assertIn("cuBLAS", rt.doctor(self.new, "python"))
                    with self.assertRaisesRegex(rt.NotReady, "PATH"):
                        rt._prepare_cuda(self.new, self.settings)
                    self.assertFalse(rt.shared_dir().exists())
            run.assert_not_called()

    def test_valid_path_pair_checked_before_and_after_copy(self):
        path = self.root / "cuda bin"
        self.pair(path)
        with patch.dict(os.environ, PATH=str(path)), patch.object(subprocess, "run", return_value=response()) as run:
            rt._prepare_cuda(self.new, self.settings)
            checked = [Path(call.kwargs["env"]["BASALT_DLL_FOLDER"]) for call in run.call_args_list]
            self.assertEqual(checked[0], path)
            self.assertTrue(any(p.is_relative_to(rt.shared_dir().parent) for p in checked[1:]))
            self.assertEqual(fixers.find_cublas_dir(self.new), rt.shared_dir())
            self.assertEqual(os.environ["PATH"], str(path))

    def test_legacy_cuda_repair_never_adds_unverified_toolkit_to_path(self):
        (self.old / "docs/configuration/doctor-json.md").unlink()

        def install(*args, **kwargs):
            self.pair(fixers.CUDA_ROOT / "v13.0/bin", machine=0xAA64)
            return 0, ""

        with patch.object(fixers, "_has_winget", return_value=True), \
                patch.object(fixers, "_winget_install", side_effect=install), \
                patch.object(fixers, "_persist_user_path") as persist:
            with self.assertRaises(RuntimeError):
                fixers._fix_cuda(self.settings)
            persist.assert_not_called()

    def test_failed_copy_not_published(self):
        self.pair(self.old / "bin")
        with patch.object(rt, "signed_pair", side_effect=lambda p: p == self.old / "bin"):
            with self.assertRaisesRegex(rt.NotReady, "复制后"):
                rt._prepare_cuda(self.new, self.settings)
        self.assertFalse(rt.shared_dir().exists())
        self.assertEqual(list(rt.shared_dir().parent.iterdir()), [])

    def test_only_verified_pair_published_and_child_path_isolated(self):
        self.pair(self.old / "bin")
        with patch.object(rt, "signed_pair", return_value=True), patch.object(fixers, "_persist_user_path") as persist:
            rt._prepare_cuda(self.new, self.settings)
            self.assertEqual({p.name for p in rt.shared_dir().iterdir()}, set(rt.DLLS))
            fixers._fix_cuda(dict(engine_dir=str(self.new)))
            persist.assert_not_called()
            self.assertEqual(rt.child_env(self.new)["PATH"].split(os.pathsep)[0], str(rt.shared_dir()))
            self.assertEqual(rt.child_env(self.old)["PATH"], "")
            self.assertEqual(os.environ["PATH"], "")
            (rt.shared_dir() / "other.dll").touch()
            self.assertIsNone(rt.shared_for(self.new))

    def test_doctor_and_help_fail_closed_without_raw_output(self):
        with patch.object(rt, "_prepare_cuda"), patch.object(rt, "_prepare_python"), \
                patch.object(fixers, "find_cublas_dir", return_value=self.old), \
                patch.object(pyenv, "inspect", return_value={"deps_ok": True}):
            for proc, label in [(response("fail", code=1), "Python"), (response(cuda="fail", code=1), "cuBLAS"),
                                (subprocess.CompletedProcess([], 0, b"untrusted detail"), "自检"),
                                (response(code=2), "自检")]:
                with patch.object(subprocess, "run", return_value=proc):
                    with self.assertRaisesRegex(rt.NotReady, label):
                        rt.prepare(self.new, self.settings, Mock())
                    self.assertNotIn("untrusted", rt.details(self.new)[1])
                    self.assertEqual(rt.status(self.new), "incomplete")
            with patch.object(subprocess, "run", side_effect=[response(), response(code=1)]):
                with self.assertRaisesRegex(rt.NotReady, "serve --help"):
                    rt.prepare(self.new, self.settings, Mock())
            with patch.object(subprocess, "run", side_effect=[response(code=1), response()]):
                rt.prepare(self.new, self.settings, Mock())
            self.assertEqual(rt.status(self.new), "ready")
            (self.new / "uv.lock").write_text(LOCK + "\n")
            self.assertNotEqual(rt.status(self.new), "ready")

    def test_engine_commands_get_child_env(self):
        args = ["basalt", "serve", "--config", "demo.json", "--python", "demo-python"]
        env = {"PATH": "fixture"}
        manager = engine.EngineManager()
        with patch.object(rt, "child_env", return_value=env), patch.object(manager, "_append"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"ok":true,"errors":[]}')) as run:
            self.assertFalse(manager._check_config(args, str(self.new)))
            self.assertIs(run.call_args.kwargs["env"], env)
            with patch.object(subprocess, "Popen") as spawn, patch.object(threading.Thread, "start"):
                manager._spawn({}, self.root / "demo.basalt", {"models": [{"alias": "fixture"}]},
                               8091, {}, self.root / "demo.json", args, str(self.new))
                self.assertIs(spawn.call_args.kwargs["env"], env)
                spawn.side_effect = OSError
                with self.assertRaises(OSError):
                    gpu_plan._execute(args, self.new, 1)
                self.assertIs(spawn.call_args.kwargs["env"], env)

    def test_legacy_archive_no_new_probes(self):
        (self.old / "docs/configuration/doctor-json.md").unlink()
        with patch.object(subprocess, "run") as run:
            self.assertEqual(rt.details(self.old), ("", ""))
            self.assertEqual(rt.doctor(self.old, "python"), "")
            self.assertFalse(fixers.start("runtime", self.settings)[0])
        run.assert_not_called()

    def test_posix_probe_uses_native_executable_for_direct_and_repository_paths(self):
        root = self.new.parent
        (self.new / "bin/basalt.exe").unlink()
        (self.old / "bin/basalt").unlink()
        with patch.object(engines, "os", wraps=os) as host:
            host.name = "posix"
            found = engines.probe(root)
            self.assertTrue(found["valid"])
            self.assertEqual(Path(found["path"]), self.new)
            engines._run_version.assert_called_once_with(self.new / "bin/basalt")
            (root / "bin").mkdir()
            (root / "bin/basalt").touch()
            direct = engines.probe(root)
            self.assertTrue(direct["valid"])
            self.assertEqual(Path(direct["path"]), root)
            self.assertEqual(engines._run_version.call_args.args[0], root / "bin/basalt")

    def test_probe_rejects_foreign_or_non_file_executable(self):
        for system, name in (("posix", "basalt"), ("nt", "basalt.exe")):
            with self.subTest(system=system), patch.object(engines, "os", wraps=os) as host:
                host.name = system
                exe = self.new / "bin" / name
                exe.unlink()
                info = engines.probe(self.new)
                self.assertFalse(info["valid"])
                self.assertTrue(info["error"].endswith(name))
                exe.mkdir()
                self.assertFalse(engines.probe(self.new)["valid"])
                exe.rmdir()
                exe.touch()
        engines._run_version.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows PowerShell policy")
class SignaturePolicy(unittest.TestCase):
    def test_offline_signer_and_version_checks(self):
        # Run the production predicates on synthetic metadata, without certificate or network access.
        stubs = r"""
function Get-AuthenticodeSignature($LiteralPath) {
  $status = 'Valid'
  $subject = 'O=NVIDIA Corporation'
  if ($env:FIXTURE -eq 'unsigned') { $status = 'NotSigned' }
  if ($env:FIXTURE -eq 'other-signer') { $subject = 'O=Example' }
  @{Status=$status; SignerCertificate=@{Subject=$subject}}
}
function Get-Item($LiteralPath) {
  $info = @{OriginalFilename='CUBLAS.DLL'; FileVersion='6.1.2'; FileDescription='cuBLAS Version 13.1.2'}
  if ($LiteralPath.EndsWith('cublasLt64_13.dll')) {
    $info.OriginalFilename = 'CUBLASLT.DLL'
    if ($env:FIXTURE -eq 'wrong-file') { $info.OriginalFilename = 'CUBLAS.DLL' }
    if ($env:FIXTURE -eq 'numeric-mismatch') { $info.FileVersion = '6.1.3' }
    if ($env:FIXTURE -eq 'description-mismatch') { $info.FileDescription = 'cuBLAS Version 13.2.3' }
    if ($env:FIXTURE -eq 'missing-version') { $info.FileVersion = '' }
  }
  if ($env:FIXTURE -eq 'wrong-major') { $info.FileDescription = 'cuBLAS Version 12.1.2' }
  @{VersionInfo=$info}
}
"""
        run = subprocess.run

        def verify(cmd, **kwargs):
            self.assertEqual(cmd[1:4], ["-NoProfile", "-NonInteractive", "-Command"])
            return run([*cmd[:-1], stubs + cmd[-1]], **kwargs)

        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "fixture"
        Runtime.pair(folder / "bin")
        with patch.object(engines, "arch", return_value="x64"), patch.object(subprocess, "run", side_effect=verify):
            for case in ("valid", "unsigned", "other-signer", "wrong-file", "wrong-major",
                         "numeric-mismatch", "description-mismatch", "missing-version"):
                with self.subTest(case=case), patch.dict(os.environ, FIXTURE=case), patch.object(rt, "_verified", {}):
                    expected = folder / "bin" if case == "valid" else None
                    self.assertEqual(fixers.find_cublas_dir(folder), expected)


if __name__ == "__main__":
    unittest.main()
