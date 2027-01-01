"""Offline stop/restart races: real request handlers and locks, synthetic processes only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, packinfo, settings as cfg


STOP = "/api/engine/stop"


@dataclass
class Process:
    pid: int
    returncode: int | None = None
    stdout = None

    def poll(self):
        return self.returncode


class StopGuard(unittest.TestCase):
    def setUp(self):
        self.m = engine.EngineManager()
        self.old, self.new = Process(21), Process(22)
        self.m.proc, self.m._instance, self.m.phase = self.old, "old", "loaded"
        self.killed = []
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        model = root / "demo.basalt"
        size = packinfo.HEADER_BYTES
        header = packinfo.LEGACY_HEADER.pack(packinfo.MAGIC, 2, 1, size + 2, b"")
        entry = packinfo.LEGACY_ENTRY.pack(b"meta", size, 2, b"", b"")
        model.write_bytes((header + entry).ljust(size, b"\0") + b"{}")
        card = dict(index=0, name="Demo", compute="8.9", vram_total_mib=8192, driver="600", temp_c=30)
        self.settings = dict(cfg.DEFAULTS, last_model=str(model), engine_dir=str(root))
        self.enterContext(patch.object(engine, "manager", self.m))
        self.enterContext(patch.multiple(cfg, RUN_DIR=root / "runs", LOG_DIR=root / "logs"))
        self.load = self.enterContext(patch.object(cfg, "load", return_value=self.settings))
        self.enterContext(patch.object(cfg, "engine_ready", return_value=(True, "")))
        self.enterContext(patch.object(engine.pyenv, "effective", return_value="demo-python"))
        self.enterContext(patch.object(api.engm, "active_engine", return_value={"source": "ada"}))
        self.enterContext(patch.object(api.probe, "gpu_list", return_value=[card]))
        self.enterContext(patch.object(engine.gpu_policy, "devices", return_value=[dict(card, logical=0)]))
        self.enterContext(patch.object(engine, "port_free", return_value=True))
        self.enterContext(patch.object(engine.listeners, "lookup", return_value=None))
        self.check = self.enterContext(patch.object(self.m, "_check_config", return_value=""))
        self.spawn = self.enterContext(patch.object(engine.subprocess, "Popen", return_value=self.new))
        self.enterContext(patch.object(engine.subprocess, "run", side_effect=self.kill))

    def kill(self, args, **kwargs):
        proc = self.m.proc
        self.assertEqual(args, ["taskkill", "/PID", str(proc.pid), "/T", "/F"])
        self.killed.append("old" if proc is self.old else "new")
        proc.returncode = 0

    def start(self, restart=True):
        path = self.settings["last_model"]
        report = engine.launch_config.review(engine.profiles.select(self.settings), path)
        return self.m.start(self.settings, path, restart=restart, instance=self.m._instance,
                            confirmed_revision=report["revision"])

    def launch(self, restart=True):
        ok, message = self.start(restart)
        self.assertTrue(ok, message)
        self.m._reader.join(5)
        self.assertFalse(self.m._reader.is_alive())
        self.assertIs(self.m.proc, self.new)

    def replace(self):
        with self.m.lock:
            self.m.proc, self.m._instance = self.new, "new"
        return self.settings

    def request(self, body=None, *, direct=False, path=STOP, on_read=None):
        handler = object.__new__(api.Handler)
        handler.path = path
        replies = []
        handler._json = lambda data, code=200: replies.append((code, data))
        if direct:
            handler._post(path, body or {})
        else:
            raw = json.dumps(body or {}).encode()
            handler.headers = {"Content-Length": str(len(raw))}
            handler.rfile = BytesIO(raw)
            if on_read:
                def read(size):
                    on_read()
                    return raw[:size]
                handler.rfile.read = read
            handler.do_POST()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def queued(self, stop, change):
        """Let stop reach the real lifecycle lock, then complete change as its owner."""
        lock, entered = self.m.lifecycle, threading.Event()

        class ObservedLock:
            def __enter__(self):
                entered.set()
                return lock.__enter__()

            def __exit__(self, *args):
                return lock.__exit__(*args)

        with patch.object(self.m, "lifecycle", ObservedLock()), ThreadPoolExecutor(1) as pool:
            with lock:
                future = pool.submit(stop)
                self.assertTrue(entered.wait(5), "stop did not reach lifecycle")
                self.assertTrue(self.m.lock.acquire(timeout=5), "stop held the state lock while waiting")
                self.m.lock.release()
                change()
            return future.result(timeout=5)

    def assertConflict(self, reply):
        status, data = reply
        self.assertEqual(self.killed, [])
        self.assertEqual(status, 409)
        self.assertIs(data["ok"], False)
        self.assertIn("实例", data["error"])
        self.assertEqual(data["message"], data["error"])
        self.assertTrue(self.m.running())
        self.assertEqual(self.m.phase, "loaded")
        self.assertFalse(self.m.log)

    def test_queued_stop_cannot_kill_restarted_process(self):
        ok, message = self.queued(self.m.stop, self.launch)
        self.assertEqual(self.killed, ["old"])
        self.assertFalse(ok)
        self.assertIn("实例", message)
        self.assertIs(self.m.proc, self.new)
        self.assertEqual(self.m.phase, "starting")
        self.assertTrue(self.m._run_file.is_file())
        self.assertIsNotNone(self.m.active_config)
        self.assertEqual([line["kind"] for line in self.m.log], ["cmd"])

    def test_http_stop_queued_during_restart_reports_conflict_and_new_state(self):
        status, data = self.queued(lambda: self.request({"instance": "old"}), self.launch)
        self.assertEqual(self.killed, ["old"])
        self.assertEqual((status, data["ok"]), (409, False))
        self.assertIn("实例", data["error"])
        state = self.m.status(self.settings)
        self.assertTrue(state["running"] and state["owned"])
        self.assertEqual((state["pid"], state["phase"]), (self.new.pid, "starting"))
        self.assertNotEqual(state["instance"], "old")
        self.assertEqual(state["active_config"]["models"][0]["model"], self.settings["last_model"])

    def test_http_captures_before_path_settings_load(self):
        self.load.side_effect = self.replace
        self.assertConflict(self.request(path=STOP + "?from=overview"))

    def test_prefixed_http_captures_before_body_and_cannot_be_retargeted(self):
        with patch.object(api.Handler, "_code_prefix", return_value="/demo"):
            self.assertConflict(self.request({"instance": "new"}, path="/demo" + STOP, on_read=self.replace))

    def test_direct_post_captures_before_settings_load(self):
        self.load.side_effect = self.replace
        self.assertConflict(self.request({"path": "demo.basalt"}, direct=True))

    def test_dispatch_gap_before_engine_stop(self):
        stop = self.m.stop

        def delayed(*args, **kwargs):
            self.replace()
            return stop(*args, **kwargs)

        with patch.object(self.m, "stop", side_effect=delayed):
            self.assertConflict(self.request())

    def test_reused_pid_and_instance_still_require_same_process_object(self):
        self.new.pid = self.old.pid
        self.assertEqual(self.old, self.new)  # Deliberately equal, but not identical.
        reply = self.queued(self.request, lambda: setattr(self.m, "proc", self.new))
        self.assertConflict(reply)
        self.assertIs(self.m.proc, self.new)

    def test_same_process_object_with_changed_instance(self):
        reply = self.queued(self.request, lambda: setattr(self.m, "_instance", "new"))
        self.assertConflict(reply)

    def test_idle_stop_cannot_adopt_first_start(self):
        self.m.proc, self.m._instance, self.m.phase = None, "", "idle"
        ok, _ = self.queued(self.m.stop, lambda: self.launch(restart=False))
        self.assertEqual(self.killed, [])
        self.assertFalse(ok)
        self.assertIs(self.m.proc, self.new)
        self.assertEqual(self.m.phase, "starting")

    def test_pending_spawn_with_instance_but_no_process(self):
        self.m.proc, self.m._instance, self.m.phase = None, "new", "starting"
        status, data = self.request(on_read=self.replace)
        self.assertEqual(self.killed, [])
        self.assertEqual((status, data["ok"]), (409, False))
        self.assertIs(self.m.proc, self.new)
        self.assertEqual(self.m.phase, "starting")

    def test_explicit_stale_or_invalid_instance(self):
        for value in ("previous", "", None, 0, []):
            self.assertConflict(self.request({"instance": value}))

    def test_clock_reuse_does_not_revalidate_previous_instance(self):
        self.m.proc = None
        with patch.object(engine.time, "time_ns", return_value=123456789) as clock:
            self.launch(restart=False)
            first = self.m._instance
            seen = {first}
            for tick in (123456789, 123456780, 123456789):
                clock.return_value = tick
                self.old = self.new
                self.new = self.spawn.return_value = Process(self.old.pid)
                self.launch()
                self.assertNotIn(self.m._instance, seen)
                seen.add(self.m._instance)
                self.assertEqual(self.request({"instance": first})[0], 409)
                self.assertIs(self.m.proc, self.new)
        self.assertEqual(self.killed, ["old"] * 3)

    def test_same_instance_and_repeat_stop(self):
        status, data = self.request({"instance": "old"})
        self.assertEqual((status, data["ok"], data["error"]), (200, True, ""))
        self.assertEqual(self.m.phase, "idle")
        self.assertIsNone(self.m.proc)
        status, data = self.request()
        self.assertEqual((status, data["ok"]), (400, False))
        self.assertIn("外部服务", data["error"])
        self.assertEqual(self.killed, ["old"])

    def test_exited_process_cannot_be_stopped_by_pid(self):
        self.old.returncode = 1
        self.m.phase, self.m.error = "error", "exited"
        status, data = self.request()
        self.assertEqual((status, data["ok"]), (400, False))
        self.assertEqual((self.m.phase, self.m.error), ("error", "exited"))
        self.assertEqual(self.killed, [])

    def test_second_stop_queued_behind_first(self):
        status, data = self.queued(self.request, self.m.stop)
        self.assertEqual(self.killed, ["old"])
        self.assertEqual((status, data["ok"]), (400, False))
        self.assertIn("外部服务", data["error"])
        self.assertIsNone(self.m.proc)
        self.assertEqual(self.m.phase, "idle")

    def test_stop_while_loading_keeps_positional_arguments_and_cleanup(self):
        self.m.proc = None
        self.launch(restart=False)
        config = self.m._run_file
        self.assertTrue(self.m.stop(self.settings, 0)[0])
        self.assertFalse(config.exists())
        self.assertEqual(self.killed, ["new"])
        self.assertEqual(self.m.phase, "idle")

    def test_legacy_stop_after_aborted_restart(self):
        def abort():
            self.check.return_value = "config check failed"
            self.assertEqual(self.start(), (False, self.check.return_value))

        status, data = self.queued(self.request, abort)
        self.assertEqual((status, data["ok"]), (200, True))
        self.assertEqual(self.killed, ["old"])
        self.spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
