"""Offline regression for settings saves during /api/engines/activate."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, engines, settings as cfg


VERSION = "1.2.3-ada.2"


class EngineSave(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            cfg, APP_DIR=root, DATA_DIR=root, RUN_DIR=root, LOG_DIR=root,
            SETTINGS_FILE=root / "settings.json", MODELS_FILE=root / "models.json", _PREVIEW={}))
        self.enterContext(patch.multiple(engines, REGISTRY=root / "registry.json", _CACHE={}))
        self.version = self.enterContext(patch.object(engines, "_run_version", return_value=VERSION))
        self.enterContext(patch.object(api.autostart, "enabled", return_value=False))
        self.enterContext(patch.object(engine, "manager", engine.EngineManager()))
        self.old = root / "legacy" / "basalt-first"
        self.target = root / "engines" / "basalt-second"
        self.other = root / "engines" / "basalt-third"
        for folder in (self.old, self.target, self.other):
            (folder / "bin").mkdir(parents=True)
            for name in ("basalt.exe", "basalt"):
                (folder / "bin" / name).touch()
        cfg.save(dict(engine_dir=str(self.old), models_dirs=[str(root)], spec=8))

    def post(self, route, body):
        handler = object.__new__(api.Handler)
        handler.path = route
        handler._body = lambda: body
        replies = []
        handler._json = lambda data, code=200: replies.append((code, data))
        handler.do_POST()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def activate(self, folder):
        return self.post("/api/engines/activate", {"path": str(folder)})

    def save(self, **changes):
        code, data = self.post("/api/settings", {"settings": changes})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        return data["settings"]

    @contextmanager
    def probing(self, result=VERSION, *, folder=None):
        """Pause only the first probe of this folder, allowing a second request to finish."""
        folder = folder or self.target
        entered, release = threading.Event(), threading.Event()

        def version(exe):
            if exe.parent.parent == folder and not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError("settings save blocked during engine probe")
                return result
            return VERSION

        self.version.side_effect = version
        with ThreadPoolExecutor(max_workers=1) as worker:
            switch = worker.submit(self.activate, self.target)
            try:
                self.assertTrue(entered.wait(5), "activation did not reach the probe")
                yield switch
            finally:
                release.set()

    def test_preserves_save_during_probe(self):
        self.assertEqual(cfg.load()["spec"], 8)
        with self.probing() as switch:
            saved = self.save(spec=16, port=9012, theme="dark", engine_auto_check=False)
            self.assertEqual(saved["spec"], 16)
            before = json.loads(cfg.SETTINGS_FILE.read_text(encoding="utf-8"))
            self.assertEqual(before["spec"], 16)
        code, data = switch.result()
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        after = json.loads(cfg.SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(after["spec"], 16, "spec: 8 before probe, saved 16 during probe, then switched")
        self.assertEqual(after["engine_dir"], str(self.target))
        self.assertEqual(after.keys(), before.keys())
        self.assertEqual([k for k in before if before[k] != after[k]], ["engine_dir"])
        for field in ("engine_dir", "spec", "port", "theme", "engine_auto_check"):
            self.assertEqual(data["settings"][field], after[field])

    def test_preserves_new_selection_and_model_overrides(self):
        model = str(cfg.APP_DIR / "fixture.basalt")
        Path(model).touch()
        deployment = cfg.APP_DIR / "configs" / "basalt.json"
        cfg._write_json(deployment, {"version": 2, "models": [
            {"model": "../fixture.basalt", "spec": 8, "resident-experts": True, "max-context": 65536}]})
        original = deployment.read_bytes()
        with self.probing() as switch:
            self.save(last_model=model)
            self.save(spec=0, resident_experts=False, alias="Edited")
            saved = cfg.load()
            self.assertTrue(saved["model_profiles"])
        code, data = switch.result()
        self.assertEqual(code, 200)
        latest = cfg.load()
        self.assertEqual(latest["model_profiles"], saved["model_profiles"])
        self.assertEqual(latest["last_model"], model)
        self.assertEqual(data["settings"]["spec"], 0)
        self.assertIs(data["settings"]["resident_experts"], False)
        self.assertEqual(data["settings"]["alias"], "Edited")
        self.assertEqual(data["settings"]["max_context"], 65536)
        self.assertEqual(data["settings"]["preview"]["engine"]["spec"], 0)
        self.assertEqual(deployment.read_bytes(), original)

    def test_switch_does_not_persist_detected_directories(self):
        (cfg.APP_DIR / "models").mkdir()
        with self.probing() as switch:
            self.save(models_dirs=[], engine_root=str(cfg.APP_DIR / "engines"))
            before = json.loads(cfg.SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(switch.result()[0], 200)
        after = json.loads(cfg.SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertEqual([k for k in before if before[k] != after[k]], ["engine_dir"])

    def test_save_during_post_commit_scan_keeps_new_engine(self):
        with self.probing(folder=self.old) as switch:
            self.assertEqual(cfg.load()["engine_dir"], str(self.target))
            self.save(spec=16)
            stamp = cfg.settings_stamp()
        self.assertEqual(switch.result()[0], 200)
        self.assertEqual(cfg.settings_stamp(), stamp)
        latest = cfg.load()
        self.assertEqual(latest["engine_dir"], str(self.target))
        self.assertEqual(latest["spec"], 16)

    def test_late_switch_does_not_replace_newer_engine(self):
        with self.probing() as switch:
            self.assertEqual(self.activate(self.other)[0], 200)
            self.save(spec=16)
            stamp = cfg.settings_stamp()
            registry = engines.REGISTRY.read_bytes()
        code, data = switch.result()
        self.assertEqual(code, 409)
        self.assertFalse(data["ok"])
        self.assertNotIn("运行", data["error"])  # The UI offers to stop a running engine for this word.
        self.assertEqual(cfg.settings_stamp(), stamp)
        self.assertEqual(engines.REGISTRY.read_bytes(), registry)
        self.assertEqual(cfg.load()["engine_dir"], str(self.other))
        self.assertEqual(cfg.load()["spec"], 16)

    def test_manual_engine_change_conflicts_without_rewriting(self):
        for folder in (str(self.other), ""):
            with self.subTest(cleared=not folder):
                self.save(engine_dir=str(self.old))
                with self.probing() as switch:
                    self.save(engine_dir=folder, spec=16)
                    stamp = cfg.settings_stamp()
                self.assertEqual(switch.result()[0], 409)
                self.assertEqual(cfg.settings_stamp(), stamp)
                self.assertFalse(engines.REGISTRY.exists())

    def test_commit_lock_scope(self):
        # Check from a separate thread: re-acquiring either RLock here would always succeed.
        def available(lock):
            if not lock.acquire(blocking=False):
                return False
            lock.release()
            return True

        calls = []
        with ThreadPoolExecutor(max_workers=1) as peer:
            def observe(name, original):
                def checked(*args, **kwargs):
                    if name == "_read_json" and args[0] != cfg.SETTINGS_FILE:
                        return original(*args, **kwargs)
                    free = [peer.submit(available, lock).result(timeout=5)
                            for lock in (engine.manager.lifecycle, cfg.LOCK)]
                    calls.append((name, *free))
                    return original(*args, **kwargs)
                return checked

            for obj, name in ((engines, "activate"), (cfg, "_read_json"), (cfg, "_write_json"),
                              (api, "public_settings"), (engines, "scan")):
                self.enterContext(patch.object(obj, name, observe(name, getattr(obj, name))))
            self.assertEqual(self.activate(self.target)[0], 200)
        start = calls.index(("activate", True, True))
        self.assertEqual(calls[start:], [
            ("activate", True, True), ("_read_json", False, False), ("_write_json", False, False),
            ("public_settings", True, True), ("scan", True, True)])

    def test_missing_path_does_not_probe_or_save(self):
        stamp = cfg.settings_stamp()
        self.assertEqual(self.activate("  ")[0], 400)
        self.version.assert_not_called()
        self.assertEqual(cfg.settings_stamp(), stamp)

    def test_probe_failure_keeps_concurrent_save(self):
        with self.probing(result="") as switch:
            self.save(spec=16)
            stamp = cfg.settings_stamp()
        self.assertEqual(switch.result()[0], 400)
        self.assertEqual(cfg.settings_stamp(), stamp)
        self.assertFalse(engines.REGISTRY.exists())

    def test_read_failure_does_not_persist_defaults(self):
        original = Path.open

        def deny_read(path, mode="r", *args, **kwargs):
            if path == cfg.SETTINGS_FILE and mode == "r":
                raise PermissionError("fixture")
            return original(path, mode, *args, **kwargs)

        with self.probing() as switch:
            self.save(spec=16, theme="dark")
            stamp = cfg.settings_stamp()
            self.enterContext(patch.object(Path, "open", deny_read))
        code, data = switch.result()
        self.assertEqual(cfg.settings_stamp(), stamp)
        self.assertEqual(code, 500)
        self.assertFalse(data["ok"])
        self.assertFalse(engines.REGISTRY.exists())

    def test_write_failure_keeps_concurrent_save(self):
        with self.probing() as switch:
            self.save(spec=16)
            stamp = cfg.settings_stamp()
            self.enterContext(patch.object(cfg, "_write_json", side_effect=PermissionError("fixture")))
        code, data = switch.result()
        self.assertEqual(code, 500)
        self.assertFalse(data["ok"])
        self.assertNotIn("fixture", data["error"])
        self.assertEqual(cfg.settings_stamp(), stamp)
        self.assertEqual(cfg.load()["spec"], 16)
        self.assertEqual(cfg.load()["engine_dir"], str(self.old))

    def test_running_after_probe_keeps_concurrent_save(self):
        with patch.object(engine.manager, "running", return_value=False) as running:
            with self.probing() as switch:
                self.save(spec=16)
                stamp = cfg.settings_stamp()
                running.return_value = True
            code, data = switch.result()
        self.assertEqual(code, 409)
        self.assertIn("运行", data["error"])
        self.assertEqual(cfg.settings_stamp(), stamp)
        self.assertFalse(engines.REGISTRY.exists())

    def test_normal_switch_registers_resolved_previous_engine(self):
        self.save(engine_dir=str(self.old.parent))
        code, data = self.activate(self.target)
        self.assertEqual(code, 200)
        self.assertEqual(data["version"], VERSION)
        self.assertEqual(cfg.resolve_engine_dir(cfg.load()), self.target)
        active = [Path(row["path"]) for row in data["engines"] if row["active"]]
        self.assertEqual(active, [self.target])
        self.assertIn(str(self.old), [row["path"] for row in engines._load_registry()["items"]])

    def test_first_activation_with_no_settings_file(self):
        cfg.SETTINGS_FILE.unlink()
        self.assertEqual(self.activate(self.target)[0], 200)
        self.assertEqual(cfg.load()["engine_dir"], str(self.target))


if __name__ == "__main__":
    unittest.main()
