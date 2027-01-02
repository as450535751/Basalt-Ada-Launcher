"""Offline workbench routes and lifecycle races. No desktop, engine or user data."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import http.client
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, settings as cfg, workbench_api as wb


ROOT = "/api/workbenches"
START, RESTART, STOP = ("/api/engine/" + action for action in ("start", "restart", "stop"))
HOST = "127.0.0.1:8799"
ORIGIN = "http://" + HOST
APP, OTHER = "editor_A", "editor-B"
ITEM = dict(id=APP, name="Fixture", path="fixtures/editor.exe", source="custom", available=True)


class Fixture(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.model = str(folder / "stub.basalt")
        self.settings = dict(cfg.DEFAULTS, engine_dir=str(folder), last_model=self.model, port=8111)
        self.enterContext(patch.multiple(cfg, APP_DIR=folder, DATA_DIR=folder, LOG_DIR=folder, RUN_DIR=folder,
                                         SETTINGS_FILE=folder / "settings.json", MODELS_FILE=folder / "models.json",
                                         load=lambda: self.settings, _PREVIEW={}))
        self.enterContext(patch.multiple(api.engm, active_engine=lambda settings: {}, cached_update=lambda s: {},
                                         update_badge=lambda *args: False))
        self.enterContext(patch.multiple(api.engine_runtime, busy=lambda folder: False, status=lambda folder: ""))
        self.enterContext(patch.multiple(api.autostart, enabled=lambda: False, current=lambda: ""))
        self.enterContext(patch.object(api.pyenv, "resolve", return_value={}))
        self.enterContext(patch.object(api.launch_config, "review", return_value={}))
        self.enterContext(patch.object(api, "display_meta", return_value={}))
        self.enterContext(patch.object(api, "machine_info", return_value={"gpus": []}))
        self.enterContext(patch.object(api, "QUIT", threading.Event()))
        self.login = self.enterContext(patch.object(api.login, "session_valid", return_value=True))

        self.default, self.enabled = "", False
        self.desktop = Mock(spec=["snapshot", "apply", "auto_target", "open_if_enabled"])
        self.desktop.snapshot.side_effect = self.snapshot
        self.desktop.apply.side_effect = self.apply
        self.desktop.auto_target.side_effect = lambda: self.default if self.enabled else ""
        self.desktop.open_if_enabled.side_effect = lambda expected: self.enabled and expected == self.default
        self.controller = wb.AutoOpen()
        self.threads = []
        self.enterContext(patch.multiple(wb, workbenches=self.desktop, auto_open=self.controller, _POLL=0.005,
                                         threading=SimpleNamespace(Thread=self.thread, Lock=threading.Lock)))
        self.manager = engine.EngineManager()
        self.enterContext(patch.object(engine, "manager", self.manager))
        self.process = Mock()
        self.process.run.side_effect = self.stop
        self.enterContext(patch.object(engine, "subprocess", self.process))
        self.started = self.enterContext(patch.object(self.manager, "_start", side_effect=self.spawn))
        self.status = self.enterContext(patch.object(self.manager, "status", side_effect=self.state))
        self.serial = 0
        self.probe = lambda state: None
        self.probes = []
        self.addCleanup(self.cleanup_workers)

    def snapshot(self):
        return dict(ok=True, items=[ITEM], default_id=self.default, auto_open=self.enabled)

    def apply(self, action, body):
        if action == "pick":
            return dict(self.snapshot(), cancelled=True)
        if action == "auto":
            if body["enabled"] and not self.default:
                raise ValueError
            self.enabled = body["enabled"]
        elif action == "default" and self.default != body["id"]:
            self.default, self.enabled = body["id"], False
        elif action == "remove" and self.default == body["id"]:
            self.default, self.enabled = "", False
        return self.snapshot()

    def thread(self, **kwargs):
        worker = threading.Thread(**kwargs)
        self.threads.append(worker)
        return worker

    def cleanup_workers(self):
        self.controller.cancel(closing=True)
        self.join()

    def join(self):
        for worker in self.threads:
            worker.join(3)
            self.assertFalse(worker.is_alive(), "workbench worker did not finish")
        self.assertIsNone(self.controller._pending)

    def spawn(self, settings, model, restart, confirmed_revision, instance):
        if restart:
            if not self.manager.running() or instance != self.manager._instance or confirmed_revision != "checked":
                return False, "rejected"
        elif self.manager.running():
            return False, "already running"
        self.serial += 1
        with self.manager.lock:
            self.manager.proc = Mock(pid=17)
            self.manager.proc.poll.return_value = None
            self.manager._instance = f"managed-{self.serial}"
            self.manager.phase = "starting"
            self.manager.port = settings["port"]
        return True, "started"

    def stop(self, args, **kwargs):
        self.assertEqual(args, ["taskkill", "/PID", "17", "/T", "/F"])
        self.manager.proc.poll.return_value = 0

    def state(self, settings, *, fresh=False, **kwargs):
        state = dict(instance=self.manager._instance, running=True, owned=True, external=False,
                     online=True, instance_verified=True, phase="ready", loaded=False, loading=False,
                     paused=False, external_sleep=False, failed=[], error="")
        if fresh:
            self.probes.append(state["instance"])
            self.probe(state)
        return state

    def request(self, path, body=None, *, headers=None, duplicates=(), remote=False, code=200):
        """Run the real GET/POST entry points, including prefix and pre-body stop capture."""
        handler = object.__new__(api.Handler)
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8799))
        handler.client_address = ("192.0.2.1" if remote else "127.0.0.1", 50000)
        handler.path = path
        handler.headers = Message()
        fields = {"Host": HOST, "Sec-Fetch-Site": "same-origin"}
        if body is not None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            handler.rfile = BytesIO(raw)
            fields.update({"Origin": ORIGIN, "Content-Type": "application/json", "Content-Length": str(len(raw))})
        for k, v in {**fields, **(headers or {})}.items():
            if v is not None:
                handler.headers[k] = v
        for k in duplicates:
            handler.headers[k] = fields[k]
        replies = []
        handler._json = lambda data, code=200: replies.append((code, data))
        (handler.do_GET if body is None else handler.do_POST)()
        self.assertEqual(len(replies), 1)
        status, data = replies[0]
        if code is not None:
            self.assertEqual(status, code, path)
        self.assertIs(data["ok"], status == 200)
        if status >= 400 and ROOT in path:
            self.assertEqual(set(data), {"ok", "error"})
            self.assertTrue(0 < len(data["error"]) <= 100)
        return data

    def action(self, action, **body):
        return self.request(ROOT + "/" + action, body)


class Routes(Fixture):
    def test_read_and_all_actions_without_engine(self):
        self.assertEqual(self.request(ROOT), self.snapshot())
        self.desktop.snapshot.assert_called_once_with()
        self.desktop.apply.assert_not_called()
        self.assertEqual(self.action("scan"), self.snapshot())
        self.assertEqual(self.action("pick"), dict(self.snapshot(), cancelled=True))
        label = "工" * 80
        self.action("rename", id=APP, name="  " + label + "  ")
        self.action("default", id=APP)
        self.assertTrue(self.action("auto", enabled=True)["auto_open"])
        self.assertEqual(self.action("open", id=OTHER), self.snapshot())
        self.assertEqual(self.action("remove", id=APP)["default_id"], "")
        self.action("default", id="")
        self.assertEqual(self.desktop.apply.call_args_list, [
            call("scan", {}), call("pick", {}), call("rename", dict(id=APP, name=label)),
            call("default", dict(id=APP)), call("auto", dict(enabled=True)), call("open", dict(id=OTHER)),
            call("remove", dict(id=APP)), call("default", dict(id=""))])
        self.assertFalse(cfg.SETTINGS_FILE.exists())
        self.status.assert_not_called()
        self.desktop.open_if_enabled.assert_not_called()

    def test_loopback_http_and_prefix(self):
        self.settings.update(web_lan=True, web_token="demo")
        with api.LauncherServer(("127.0.0.1", 0), api.Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                host = f"localhost:{server.server_port}"
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    for method, suffix, code in [("GET", "", 200), ("POST", "/scan", 200), ("POST", "/pick", 403)]:
                        headers = {"Host": host, "Content-Type": "Application/JSON; charset=UTF-8"}
                        if suffix == "/scan":
                            headers["Origin"] = "http://" + host
                        conn.request(method, "/demo" + ROOT + suffix, b"{}" if suffix else None, headers)
                        response = conn.getresponse()
                        self.assertEqual(response.status, code)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        self.assertEqual(response.headers.get_content_type(), "application/json")
                        self.assertIs(json.load(response)["ok"], code == 200)
                finally:
                    conn.close()
            finally:
                server.shutdown()
                thread.join(3)
        self.assertFalse(thread.is_alive())
        self.desktop.apply.assert_called_once_with("scan", {})

    def test_capability_no_registry_in_settings_or_state(self):
        self.default, self.enabled = APP, True
        for headers, remote, expected in [({}, False, True), ({"Host": None}, False, False),
                                         ({"Host": "localhost:8799"}, False, True),
                                         ({"Origin": "null"}, False, False), ({}, True, False)]:
            state = self.request("/api/state", headers=headers, remote=remote)
            self.assertIs(state["web"]["workbenches_local"], expected)
            for data in (state, self.request("/api/settings", remote=remote)):
                for private in (APP, ITEM["path"], "default_id", "auto_open", "workbenches.json"):
                    self.assertNotIn(private, json.dumps(data))
        self.request("/api/settings", {"settings": {"workbenches": [ITEM], "default_id": APP, "auto_open": True,
                                                    "engine_auto_check": False}})
        stored = json.loads(cfg.SETTINGS_FILE.read_bytes())
        self.assertIs(stored["engine_auto_check"], False)
        self.assertFalse({"workbenches", "default_id", "auto_open"}.intersection(stored))
        self.assertFalse(self.desktop.mock_calls)

    def test_untrusted_or_authenticated_remote_has_no_access(self):
        for fields in ({"Host": "demo.invalid:8799"}, {"Host": "localhost:8700"}, {"Host": None},
                       {"Origin": "http://localhost:8799"}, {"Origin": "null"}, {"Origin": "https://" + HOST},
                       {"Referer": "http://demo.invalid/"}, {"Referer": ORIGIN + ".example/"},
                       {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            self.request(ROOT, headers=fields, code=403)
            self.request(ROOT + "/open", dict(id=APP), headers=fields, code=403)
        for field in ("Host", "Origin", "Sec-Fetch-Site", "Content-Type", "Content-Length"):
            self.request(ROOT + "/scan", {}, duplicates=[field], code=403)
        self.settings.update(web_lan=True, web_token="demo")
        self.request("/demo" + ROOT, remote=True, code=403)
        self.login.assert_called_once()
        for action in wb._FIELDS:
            self.request("/demo" + ROOT + "/" + action, {}, remote=True, code=403)
        self.assertFalse(self.request("/demo/api/state", remote=True)["web"]["workbenches_local"])
        self.assertFalse(self.desktop.mock_calls)

    def test_strict_json_and_request_boundaries(self):
        path = ROOT + "/pick"
        self.request(path, {}, headers={"Origin": None}, code=403)
        for media in (None, "text/plain", "application/jsonp", "application/json; charset=gbk", "multipart/form-data"):
            self.request(path, {}, headers={"Content-Type": media}, code=415)
        for length in (None, "-1", "bogus", "0"):
            self.request(path, b"{}", headers={"Content-Length": length}, code=400)
        for length in ("8193", "9" * 60):
            self.request(path, b"{}", headers={"Content-Length": length}, code=413)
        self.request(path, {}, headers={"Transfer-Encoding": "chunked"}, code=400)
        self.request(path, {}, headers={"Content-Encoding": "gzip"}, code=415)
        self.request(path, b"{}", headers={"Content-Length": "7"}, code=400)
        for raw in (b"{", b"{}{}", b"\xff", b"null", b"[]", b"false", b'""', b"[" * 2000 + b"]" * 2000):
            for action in ("/scan", "/pick"):
                self.request(ROOT + action, raw, code=400)
        self.request(ROOT + "/auto", b'{"enabled":false,"enabled":true}', code=400)
        self.assertFalse(self.desktop.mock_calls)

    def test_loopback_variants_and_utf8(self):
        for host in (HOST, "localhost:8799", "[::1]:8799"):
            origin = "http://" + host
            values = dict(id=APP, name=" 编辑器 📝 ")
            self.request(ROOT + "/rename", json.dumps(values, ensure_ascii=False).encode(), headers={
                "Host": host, "Origin": origin, "Referer": origin + "/", "Sec-Fetch-Site": None,
                "Content-Type": 'application/json; charset="UTF-8"'})
            self.desktop.apply.assert_called_with("rename", dict(id=APP, name="编辑器 📝"))

    def test_exact_routes_fields_and_types(self):
        for suffix in ("", "/", "/start", "/pick/", "/scan;extra", "/scan?path=x", "/a/open", "/OPEN"):
            self.request(ROOT + suffix, {}, code=404)
        self.request(ROOT + "/scan", code=404)
        self.request(ROOT + "?scan=1", code=404)
        for action in wb._FIELDS:
            valid = {"rename": dict(id=APP, name="valid"), "auto": dict(enabled=True),
                     "pick": {}, "scan": {}}.get(action, dict(id=APP))
            for extra in ("path", "command", "args", "env"):
                self.request(ROOT + "/" + action, {**valid, extra: "demo"}, code=400)
            for field in valid:
                self.request(ROOT + "/" + action, {k: v for k, v in valid.items() if k != field}, code=400)
            if "id" in valid:
                for bad in (None, False, 5, [], {}, " ", "a/b", "x.exe", "a b", "\0", "b" * 129):
                    self.request(ROOT + "/" + action, dict(valid, id=bad), code=400)
                if action != "default":
                    self.request(ROOT + "/" + action, dict(valid, id=""), code=400)
        for bad in (None, 0, 1, "true", [], {}):
            self.request(ROOT + "/auto", dict(enabled=bad), code=400)
        for name in (None, 1, False, [], " ", "x" * 81, "a\nb", "\ud800", "\0"):
            self.request(ROOT + "/rename", dict(id=APP, name=name), code=400)
        self.assertFalse(self.desktop.mock_calls)

    def test_desktop_errors_are_closed(self):
        for ex, code in [(ValueError, 400), (OSError, 500), (RuntimeError, 500)]:
            for method, path, body in ((self.desktop.snapshot, ROOT, None), (self.desktop.apply, ROOT + "/scan", {})):
                method.side_effect = ex("private diagnostic")
                self.assertNotIn("private", self.request(path, body, code=code)["error"])
        with patch.object(wb, "workbenches", None):
            self.assertIs(self.request("/api/state")["web"]["workbenches_local"], False)
            self.request(ROOT, code=503)
            self.request(ROOT + "/pick", {}, code=503)
            self.request(START, {})
            self.assertFalse(self.threads)


class Lifecycle(Fixture):
    def setUp(self):
        super().setUp()
        self.default, self.enabled = APP, True
        self.opened = self.desktop.open_if_enabled

    def start(self, *, restart=False, **kwargs):
        body = dict(path=self.model, instance=self.manager._instance, confirmed_revision="checked")
        data = self.request(RESTART if restart else START, body, **kwargs)
        self.assertEqual(data["message"], "started")
        return self.manager._instance

    def hold_probe(self, **fields):
        entered, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        def block(state):
            state.update(fields)
            entered.set()
            if not resume.wait(4):
                raise TimeoutError

        self.probe = block
        self.start()
        self.assertTrue(entered.wait(3))
        # A slow service probe must not stop a different thread taking either engine lock.
        for lock in (self.manager.lock, self.manager.lifecycle):
            self.assertTrue(lock.acquire(blocking=False))
            lock.release()
        return resume

    def test_disabled_then_enabled_and_system_start_are_not_retroactive(self):
        self.default, self.enabled = "", False
        self.start()
        self.action("default", id=APP)
        self.action("auto", enabled=True)
        self.request("/api/state")
        self.request(STOP, {})
        self.assertTrue(self.manager.start(self.settings, self.model)[0])
        self.request("/api/state")
        self.request(ROOT)
        self.assertFalse(self.threads)
        self.opened.assert_not_called()

    def test_only_explicit_local_json_start_can_arm(self):
        for fields, remote in (({}, True), ({"Host": "demo.invalid:8799"}, False), ({"Origin": None}, False),
                               ({"Origin": "null"}, False), ({"Sec-Fetch-Site": "cross-site"}, False),
                               ({"Content-Type": "text/plain"}, False)):
            self.start(headers=fields, remote=remote)
            self.request(STOP, {})
        for body in (b"{", b"[]", b'{"unused":NaN}', b'{"path":1,"path":2}'):
            self.request(START, body, code=400)
        self.assertFalse(self.manager.running())
        self.assertFalse(self.threads)
        self.assertFalse(self.desktop.mock_calls)

    def test_prechecks_and_rejected_restart_keep_original_instance(self):
        self.request(START, dict(path="changed.basalt"), code=409)
        self.settings["port"] = 8799
        self.request(START, {}, code=400)
        self.settings["port"] = 8111
        self.started.assert_not_called()
        resume = self.hold_probe()
        original = self.manager.stop_target()
        self.request(RESTART, dict(instance="stale", confirmed_revision="checked"), code=400)
        self.request(RESTART, dict(instance=original.instance), code=400)
        self.request(STOP, dict(instance="stale"), code=409)
        self.assertIs(self.manager.proc, original.proc)
        self.process.run.assert_not_called()
        self.assertEqual(len(self.threads), 1)
        resume.set()
        self.join()
        self.opened.assert_called_once_with(APP)

    def test_failed_launch_and_no_new_process_never_arm(self):
        self.started.side_effect = None
        self.started.return_value = False, "准备运行环境"
        self.assertTrue(self.request(START, {}, code=400)["prepare_runtime"])
        self.started.return_value = True, "started"
        self.start()  # no process
        self.spawn(self.settings, self.model, False, None, None)
        self.start(restart=True)  # same process and instance
        self.assertFalse(self.threads)
        self.opened.assert_not_called()

    def test_invalid_automatic_target_never_reaches_dispatch(self):
        for invalid in (None, True, {}, ITEM["path"]):
            with patch.object(self.desktop, "auto_target", return_value=invalid):
                self.start(restart=self.manager.running())
        self.assertFalse(self.threads)
        self.opened.assert_not_called()

    def test_wait_for_fresh_verified_ready_then_once_per_restart(self):
        stages = [dict(phase="starting", loaded=True), dict(online=False), dict(online=1),
                  dict(instance_verified=False), dict(instance_verified=1), dict(loading=True),
                  dict(model_state="loading"), dict(model_states=[{"state": "loading"}])]
        expected_polls = len(stages) + 1

        def advance(state):
            self.manager.phase = "loaded"  # log-derived phase alone must not trigger anything
            if stages:
                state.update(stages.pop(0))

        self.probe = advance
        first = self.start()
        self.join()
        self.assertEqual(self.probes, [first] * expected_polls)
        self.opened.assert_called_once_with(APP)
        self.probe = lambda state: state.update(phase="loaded", loaded=True, model_state="loaded")
        second = self.start(restart=True)
        self.join()
        self.assertNotEqual(first, second)
        self.assertEqual(self.started.call_args.args[1:], (self.model, True, "checked", first))
        self.assertEqual(self.opened.call_args_list, [call(APP), call(APP)])
        self.assertEqual(len(self.threads), 2)
        self.assertTrue(all(worker.daemon for worker in self.threads))

    def test_cold_start_waits_past_health_warning_until_original_deadline(self):
        # Exercise the real EngineManager snapshot, including its 30-second phase change.
        for ready_at in (179, 180):
            with self.subTest(ready_at=ready_at):
                now = 0
                ticks = iter((30, 31, 120, ready_at))
                phases = []
                self.manager.started_at = 1000

                def status(settings, *, fresh):
                    nonlocal now
                    now = next(ticks)
                    result = engine.EngineManager.status(self.manager, settings, fresh=fresh)
                    phases.append((result["uptime"], result["phase"], result["instance_verified"]))
                    return result

                self.opened.reset_mock()
                self.status.side_effect = status
                with patch.object(wb, "time", SimpleNamespace(monotonic=lambda: now)), \
                        patch.object(engine, "time", SimpleNamespace(time=lambda: 1000 + now)), \
                        patch.object(engine.listeners, "lookup", return_value=None), \
                        patch.object(engine, "port_free", return_value=False), \
                        patch.object(engine, "http_json", side_effect=[OSError(), OSError(), OSError(),
                                                                       {"service": "basalt"}, {"data": []}]):
                    self.start(restart=self.manager.running())
                    self.join()
                self.assertEqual(phases, [(30, "starting", False), (31, "error", False),
                                          (120, "error", False), (ready_at, "ready", True)])
                self.assertEqual(self.opened.call_args_list, [call(APP)] if ready_at < 180 else [])

    def test_cold_start_warning_cannot_mask_process_exit_or_manager_error(self):
        for reason in ("exit", "fatal"):
            with self.subTest(reason=reason):
                resume = self.hold_probe(phase="error", online=False, instance_verified=False,
                                         error="进程仍在运行，未确认 API 可用")
                # The in-flight snapshot still reports the original process as running.
                if reason == "exit":
                    self.manager.proc.poll.return_value = 1
                else:
                    self.manager.error = "fatal"
                self.probe = lambda state: None
                resume.set()
                self.join()
                self.assertEqual(len(self.probes), self.serial)
                self.opened.assert_not_called()

    def test_tabs_and_duplicate_start_do_not_multiply_launches(self):
        resume = self.hold_probe()
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(self.request, ["/api/state", ROOT] * 8))
        self.request(START, {}, code=400)
        self.action("scan")
        self.action("rename", id=APP, name="New display name")
        self.action("pick")
        self.action("default", id=APP)
        self.opened.assert_not_called()
        resume.set()
        self.join()
        self.request("/api/state")
        self.assertEqual(len(self.threads), 1)
        self.opened.assert_called_once_with(APP)

    def test_simultaneous_starts_only_bind_the_successful_request(self):
        ready = threading.Barrier(2, timeout=3)

        def opted_in():
            ready.wait()
            return APP

        self.desktop.auto_target.side_effect = opted_in
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request(START, {}, code=None)["ok"], range(2)))
        self.join()
        self.assertCountEqual(results, [True, False])
        self.assertEqual(len(self.threads), 1)
        self.opened.assert_called_once_with(APP)

    def test_ready_result_is_discarded_during_a_concurrent_lifecycle_change(self):
        resume = self.hold_probe()
        refreshed = threading.Event()

        def now_paused(state):
            state["paused"] = True
            refreshed.set()

        self.probe = now_paused
        with self.manager.lifecycle:
            resume.set()
            self.assertTrue(refreshed.wait(3))
        self.join()
        self.opened.assert_not_called()

    def test_unowned_wrong_instance_stopped_paused_sleeping_and_failed_are_terminal(self):
        for fields in (dict(instance="old"), dict(owned=False), dict(owned=1), dict(external=True),
                       dict(running=False), dict(phase="stopping"), dict(phase="error"), dict(phase="idle"),
                       dict(phase="error", online=False, instance_verified=False, error="fatal"),
                       dict(error="failed"), dict(paused=True), dict(external_sleep=True), dict(asleep=True),
                       dict(stopped=True), dict(stopping=True), dict(sleeping=True),
                       dict(model_state="failed"), dict(failed=["demo"]), dict(model_state="asleep"),
                       dict(model_states=[{"state": "sleeping"}]), dict(live={"state": "paused"})):
            with self.subTest(fields=fields):
                self.probe = lambda state: state.update(fields)
                self.start(restart=self.manager.running())
                self.join()
                self.opened.assert_not_called()
                self.assertEqual(len(self.probes), self.serial)

    def test_stop_cancels_inflight_ready_result(self):
        resume = self.hold_probe()
        self.request(STOP, dict(instance=self.manager._instance))
        self.assertFalse(self.manager.running())
        self.process.run.assert_called_once()
        resume.set()
        self.join()
        self.opened.assert_not_called()

    def test_restart_ignores_delayed_ready_and_old_stop(self):
        resume = self.hold_probe()
        old = self.manager.stop_target()
        self.probe = lambda state: None
        current = self.start(restart=True)
        self.request(STOP, dict(instance=old.instance), code=409)
        resume.set()
        self.join()
        self.assertEqual(self.manager._instance, current)
        self.assertIsNot(old.proc, self.manager.proc)
        self.assertEqual(old.proc.pid, self.manager.proc.pid)
        self.assertEqual(len(self.threads), 2)
        self.opened.assert_called_once_with(APP)

    def test_recheck_process_instance_and_exit_after_probe(self):
        def replace_proc():
            self.manager.proc = Mock(pid=self.manager.proc.pid)
            self.manager.proc.poll.return_value = None

        for change in (replace_proc, lambda: setattr(self.manager, "_instance", "other"),
                       lambda: setattr(self.manager, "phase", "error"), lambda: setattr(self.manager, "phase", "idle"),
                       lambda: setattr(self.manager.proc.poll, "return_value", 0), api.QUIT.set):
            self.manager.proc = None
            resume = self.hold_probe()
            change()
            resume.set()
            self.join()
            self.opened.assert_not_called()

    def test_disable_change_clear_and_remove_cancel_even_if_restored(self):
        for action, body in [("auto", dict(enabled=False)), ("default", dict(id=OTHER)),
                             ("default", dict(id="")), ("remove", dict(id=APP))]:
            with self.subTest(action=action, body=body):
                resume = self.hold_probe()
                self.action(action, **body)
                self.action("default", id=APP)
                self.action("auto", enabled=True)
                resume.set()
                self.join()
                self.opened.assert_not_called()
                self.request(STOP, {})

    def test_can_revoke_while_another_tab_is_in_discovery_or_picker(self):
        for slow in ("scan", "pick"):
            resume = self.hold_probe()
            entered, done = threading.Event(), threading.Event()

            def delayed(action, body):
                if action == slow:
                    entered.set()
                    if not done.wait(4):
                        raise TimeoutError
                return self.apply(action, body)

            self.desktop.apply.side_effect = delayed
            with ThreadPoolExecutor(max_workers=2) as pool:
                job = pool.submit(self.action, slow)
                try:
                    self.assertTrue(entered.wait(3))
                    disabled = pool.submit(self.action, "auto", enabled=False)
                    self.assertFalse(disabled.result(timeout=2)["auto_open"])
                finally:
                    done.set()
                job.result(timeout=2)
            self.action("auto", enabled=True)
            resume.set()
            self.join()
            self.opened.assert_not_called()
            self.request(STOP, {})

    def test_authorization_sampled_before_launch_checks(self):
        def changes(*args):
            self.action("auto", enabled=False)
            self.action("auto", enabled=True)
            return self.spawn(*args)

        self.started.side_effect = changes
        self.start()
        self.assertFalse(self.threads)
        self.enabled = False
        self.start(restart=True)
        self.assertFalse(self.threads)
        self.opened.assert_not_called()

    def test_quit_cancels_before_delayed_exit(self):
        for path in ("/api/launcher/quit", "/api/shutdown"):
            self.controller = wb.auto_open = wb.AutoOpen()
            resume = self.hold_probe()
            with patch.object(api, "threading") as threads:
                if path.endswith("quit"):
                    self.request(path, {}, remote=True, code=403)
                    self.assertIsNotNone(self.controller._pending)
                self.request(path, {})
                threads.Thread.return_value.start.assert_called_once()
            resume.set()
            self.join()
            self.request(STOP, {})
            self.opened.assert_not_called()

    def test_timeout_during_and_between_probes(self):
        for final in ("ready", "starting"):
            now = [0.0]

            def expire(state):
                now[0] += wb._TIMEOUT
                state.update(phase=final)

            self.probe = expire
            with patch.object(wb, "time", SimpleNamespace(monotonic=lambda: now[0])):
                self.start(restart=self.manager.running())
                self.join()
            self.opened.assert_not_called()
        self.assertEqual(len(self.probes), 2)

    def test_failures_are_isolated_and_never_retried(self):
        with patch.object(self.desktop, "auto_target", side_effect=OSError("fixture")) as read:
            self.start()
            read.assert_called_once_with()
        with patch.object(wb.threading, "Thread", side_effect=RuntimeError("fixture")) as create:
            self.start(restart=True)
            create.assert_called_once()
        self.assertFalse(self.threads)
        with patch.object(self.manager, "status", side_effect=OSError("fixture")) as status:
            self.start(restart=True)
            self.join()
            status.assert_called_once()
        self.opened.assert_not_called()
        for effect in (lambda expected: False, RuntimeError("fixture")):
            self.opened.side_effect = effect
            self.start(restart=True)
            self.join()
        self.assertEqual(self.opened.call_args_list, [call(APP), call(APP)])
        self.assertTrue(self.manager.running())
        self.process.run.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
