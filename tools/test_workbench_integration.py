"""Offline Windows integration: Edge -> loopback HTTP -> desktop registry and engine lifecycle.

Run with python -B tools/test_workbench_integration.py. No installed workbench,
real engine, model, user settings, clipboard or browser profile is required.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, listeners, packinfo, settings as cfg, workbenches as wb


WB = "/api/workbenches"
NAV = '.nav-item[data-page="workbenches"]'
LABEL = "QA <b>本机</b> & Editor"


class Server(api.LauncherServer):
    """Only the simulated peer changes. Never bind to a LAN address."""
    remote = False
    daemon_threads = False

    def get_request(self):
        sock, peer = super().get_request()
        return sock, ("192.0.2.10", peer[1]) if self.remote else peer


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, TMP=tmp, TEMP=tmp, TMPDIR=tmp,
                                         CUDA_VISIBLE_DEVICES="0,1"))
        pw = cls.enterClassContext(sync_playwright())
        cls.browser = pw.chromium.launch(channel="msedge", headless=True, args=[
            "--disable-gpu", "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data = self.root / "data"
        self.enterContext(patch.multiple(cfg, APP_DIR=self.root, DATA_DIR=data, RUN_DIR=data / "runs",
                                         LOG_DIR=data / "logs", MODELS_FILE=data / "models.json",
                                         SETTINGS_FILE=data / "settings.json", _PREVIEW={}))
        self.enterContext(patch.multiple(api.engm, REGISTRY=data / "engines.json", DOWNLOAD_DIR=data / "downloads"))
        self.file = data / "workbenches.json"
        self.detected = self.root / "opencode-desktop.exe"
        self.custom = self.root / "便携 Editor.exe"
        # PE32+ GUI metadata only, with no code or entry point. Let the registry
        # perform its normal path, image, identity and local consent checks.
        image = bytearray(1024)
        struct.pack_into("<2s58xI", image, 0, b"MZ", 128)
        struct.pack_into("<4sHH12xHHH66xH", image, 128, b"PE\0\0", 0x8664, 1, 240, 2, 0x20B, 2)
        for path in (self.detected, self.custom):
            path.write_bytes(image)
        self.launches, self.copies, self.errors, self.calls = [], [], [], []
        self.launched = threading.Event()
        self.stub(wb, "_launch", side_effect=self.record_launch)
        self.scan = self.stub(wb, "_discover", return_value=[("OpenCode Desktop", str(self.detected)),
                                                            ("Duplicate", str(self.detected).upper())])
        self.pick = self.stub(wb, "_pick", return_value="")
        self.setup_engine()
        self.addCleanup(self.manager.stop)  # also retire the synthetic process if an assertion fails

        self.server = self.enterContext(Server(("127.0.0.1", 0), api.Handler))
        self.enterContext(patch.object(api, "_SERVER", self.server))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.origin = listeners.url(self.server.server_port)
        self.new_peer_page()

    def new_peer_page(self):
        # get_request assigns the simulated peer once per connection. A new tab
        # in the same context can reuse an HTTP/1.1 connection from another peer.
        context = self.browser.new_context(locale="zh-CN", service_workers="block",
                                           viewport={"width": 1360, "height": 920})
        self.addCleanup(context.close)
        context.route("**/*", self.route)
        self.page = context.new_page()
        self.page.set_default_timeout(8000)
        self.page.on("pageerror", lambda e: self.errors.append(type(e).__name__))
        self.page.on("dialog", lambda d: d.accept())
        self.page.add_init_script("""
            Object.defineProperty(navigator, 'clipboard', {value: undefined});
            document.execCommand = () => false;
        """)
        self.loc = self.page.locator

    def stub(self, obj, name, **kwargs):
        return self.enterContext(patch.object(obj, name, **kwargs))

    def setup_engine(self):
        # A header-only v2 fixture lets the real settings, model, preview and start checks run.
        self.model = self.root / "Alpha.basalt"
        size = packinfo.HEADER_BYTES
        header = packinfo.LEGACY_HEADER.pack(packinfo.MAGIC, 2, 1, size + 2, b"")
        entry = packinfo.LEGACY_ENTRY.pack(b"meta", size, 2, b"", b"")
        self.model.write_bytes((header + entry).ljust(size, b"\0") + b"{}")
        cfg.save(dict(last_model=str(self.model), models_dirs=[str(self.root)], locale="zh-CN",
                      engine_dir=str(self.root), engine_auto_check=False, gpu="0,1", gpu_mode="split",
                      port=8111, port_manual=True))
        self.settings_before = cfg.SETTINGS_FILE.read_bytes()
        self.manager = engine.EngineManager()
        self.enterContext(patch.object(engine, "manager", self.manager))
        self.enterContext(patch.object(api, "_MACHINE_CACHE", {"t": 0, "data": None}))
        cards = [dict(index=i, name=f"Demo {i}", compute="8.9", temp_c=30, driver="600.0", util=25,
                      vram_total_mib=16384, vram_used_mib=4096) for i in range(2)]
        memory = dict(total=32 << 30, available=16 << 30)
        self.stub(api.probe, "gpu_list", return_value=cards)
        self.stub(api.probe, "memory_info", return_value=memory)
        self.stub(api.probe, "cpu_name", return_value="Fixture")
        self.stub(api.telemetry, "snapshot", return_value=dict(gpus=cards, cpu={}, memory=memory, disk={}))
        self.stub(api.telemetry, "engine_metrics", return_value={})
        self.stub(api.hub, "hot_models", return_value={"models": []})
        self.stub(api.autostart, "enabled", return_value=False)
        self.stub(api.autostart, "current", return_value="")
        self.stub(api.engm, "active_engine", return_value={"source": "ada"})
        self.stub(api.pyenv, "resolve", return_value={})
        self.stub(api.pyenv, "effective", return_value="fixture-python")
        self.stub(cfg, "local_ipv4", return_value=[])
        self.stub(cfg, "engine_ready", return_value=(True, ""))
        self.stub(engine.engine_runtime, "doctor", return_value="")
        self.stub(engine.engine_runtime, "child_env", return_value={})
        self.listener = None
        self.cold_probe = threading.Event()
        self.cold = False
        self.verified = True
        self.names = ["Alpha", "Demo/Beta +"]
        self.starts, self.stops = 0, 0
        self.stub(listeners, "lookup", side_effect=lambda port: self.listener if self.verified else None)
        self.stub(engine, "port_free", side_effect=lambda *args: self.listener is None)
        self.stub(engine, "http_json", side_effect=self.engine_http)
        self.stub(engine._local_http, "open", side_effect=OSError)
        # Replace only each module's OS calls; Playwright uses its own real process.
        process = Mock(spec=subprocess)
        process.Popen.side_effect = self.spawn
        process.run.side_effect = self.run_engine
        self.enterContext(patch.object(engine, "subprocess", process))
        clipboard = Mock(spec=subprocess)
        clipboard.run.side_effect = self.copy
        self.enterContext(patch.object(api, "subprocess", clipboard))

    def spawn(self, args, **kwargs):
        self.assertEqual(args[1:3], ["serve", "--config"])
        self.assertTrue(Path(args[3]).is_relative_to(cfg.RUN_DIR))
        self.starts += 1
        proc = Mock(pid=500 + self.starts, stdout=None)
        proc.poll.return_value = None
        return proc

    def run_engine(self, args, **kwargs):
        if args[1:3] == ["config", "check"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(dict(ok=True, errors=[], file=args[3])))
        proc = self.manager.proc
        self.assertEqual(args, ["taskkill", "/PID", str(proc.pid), "/T", "/F"])
        self.listener = None
        proc.poll.return_value = 0
        self.stops += 1
        return subprocess.CompletedProcess(args, 0)

    def online(self, port=8111):
        pid = self.manager.proc.pid if self.manager.running() else 300
        self.listener = listeners.Listener(port, "127.0.0.1", pid, 1.0)

    def engine_http(self, url, *args, **kwargs):
        target = urlsplit(url)
        self.assertIsNone(kwargs.get("payload"))
        self.assertEqual(target.port, self.listener.port)
        if self.cold and target.path == "/health":
            if threading.current_thread().name == "workbench-ready":
                self.cold_probe.set()
            raise OSError("synthetic health endpoint still starting")
        if target.path == "/v1/models":
            return {"data": [dict(id=name, status={"value": "loaded"}) for name in self.names]}
        self.assertIn(target.path, ("/health", "/v1/status"))
        return dict(service="basalt", status="ok", model=self.names[0], loaded=True)

    def copy(self, args, **kwargs):
        self.assertIn("Set-Clipboard", args[-1])
        self.copies.append(kwargs["input"])
        return subprocess.CompletedProcess(args, 0, "", "")

    def record_launch(self, path):
        self.launches.append(Path(path))
        self.launched.set()

    def route(self, route):
        request = route.request
        if not request.url.startswith(self.origin + "/"):
            self.errors.append("non-loopback request")
            return route.abort()
        path = urlsplit(request.url).path
        if path.startswith(WB):
            self.calls.append(path)
        return route.continue_()

    def request(self, path, body=None, status=200):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=6)
        try:
            conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body),
                         {"Origin": self.origin, "Content-Type": "application/json"})
            response = conn.getresponse()
            self.assertEqual(response.status, status, path)
            data = json.load(response)
            self.assertIs(data["ok"], status == 200)
            return data
        finally:
            conn.close()

    def click(self, selector, path, body=None):
        with self.page.expect_response(self.origin + path) as event:
            self.loc(selector).click()
        response = event.value
        self.assertEqual(response.status, 200, path)
        if body is not None:
            self.assertEqual(response.request.post_data_json, body)
        data = response.json()
        self.assertIs(data["ok"], True)
        if path.startswith(WB):
            self.assertIs(type(data["auto_open"]), bool)
            self.assertIsInstance(data["default_id"], str)
            ids = set()
            for row in data["items"]:
                self.assertTrue(all(isinstance(row[k], str) and row[k] for k in ("id", "path", "name")))
                self.assertIn(row["source"], ("detected", "custom"))
                self.assertIs(type(row["available"]), bool)
                self.assertNotIn(row["id"], ids)
                ids.add(row["id"])
            self.assertIn(data["default_id"], ids | {""})
        return data

    def go(self, name):
        self.loc(f'.nav-item[data-page="{name}"]').click()
        expect(self.loc("#page-" + name)).to_be_visible()

    def refresh(self):
        with self.page.expect_response(lambda r: urlsplit(r.url).path == "/api/state") as event:
            self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        return self.browser_state(event.value)["engine"]

    def browser_state(self, response):
        self.assertEqual(response.status, 200)
        state = response.json()
        self.assertIs(state["ok"], True)
        self.assertIs(state["web"]["remote"], self.server.remote)
        self.assertIs(state["web"]["workbenches_local"], not self.server.remote)
        return state

    def overview(self):
        with self.page.expect_response(self.origin + WB) as event:
            self.page.goto(self.origin + "/?visit=" + str(len(self.calls)))
        expect(self.loc(NAV)).to_be_visible()
        expect(self.loc("#ov-workbench-open")).to_be_visible()
        self.assertEqual(event.value.status, 200)
        return event.value.json()

    def first_scan(self):
        self.assertEqual(self.overview(), dict(ok=True, items=[], default_id="", auto_open=False))
        self.assertEqual(self.calls, [WB])
        self.scan.assert_not_called()
        self.pick.assert_not_called()
        data = self.click(NAV, WB + "/scan", {})
        expect(self.loc("#page-workbenches")).to_be_visible()
        self.scan.assert_called_once_with()
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual((Path(item["path"]), item["source"], item["available"]), (self.detected, "detected", True))
        self.assertEqual((data["default_id"], data["auto_open"], self.launches), ("", False, []))
        expect(self.loc("#wb-auto")).to_be_disabled()
        return item["id"]

    def action(self, key, action):
        row = f'#page-workbenches [data-wb-id="{key}"]'
        return self.click(row + f' [data-wb-action="{action}"]', WB + "/" + action, dict(id=key))

    def toggle(self, enabled):
        data = self.click("#wb-auto", WB + "/auto", dict(enabled=enabled))
        self.assertIs(data["auto_open"], enabled)
        expect(self.loc("#wb-auto")).to_be_checked(checked=enabled)

    def test_registry_overview_and_missing_target(self):
        detected = self.first_scan()
        self.go("overview")
        self.go("workbenches")
        self.refresh()
        self.scan.assert_called_once_with()
        self.assertEqual(self.calls, [WB, WB + "/scan"])
        before = self.file.read_bytes(), self.file.stat().st_mtime_ns
        cancel = self.click("#wb-pick", WB + "/pick", {})
        self.assertIs(cancel["cancelled"], True)
        self.assertEqual(before, (self.file.read_bytes(), self.file.stat().st_mtime_ns))
        self.pick.return_value = str(self.custom)
        data = self.click("#wb-pick", WB + "/pick", {})
        item, = [r for r in data["items"] if r["source"] == "custom"]
        self.assertEqual((item["name"], Path(item["path"])), (self.custom.stem, self.custom))
        key = item["id"]
        self.loc(f'[data-wb-id="{key}"] [data-wb-action="rename"]').click()
        self.loc(".wb-rename-input").fill("  " + LABEL + "  ")
        self.refresh()
        expect(self.loc(".wb-rename-input")).to_have_value("  " + LABEL + "  ")
        self.click('.wb-rename-form [type="submit"]', WB + "/rename", dict(id=key, name=LABEL))
        expect(self.loc(f'[data-wb-id="{key}"] .wb-item-name')).to_have_text(LABEL)
        self.action(detected, "default")
        self.toggle(True)
        self.action(key, "default")
        expect(self.loc("#wb-auto")).not_to_be_checked()
        self.assertIs(self.request(WB)["auto_open"], False)
        self.toggle(True)
        for selector, action in (("#wb-pick", "pick"), ("#wb-scan", "scan")):
            data = self.click(selector, WB + "/" + action, {})
            self.assertEqual({r["id"] for r in data["items"]}, {detected, key})
            self.assertEqual(len(data["items"]), 2)
            self.assertEqual(next(r["name"] for r in data["items"] if r["id"] == key), LABEL)
            self.assertEqual((data["default_id"], data["auto_open"]), (key, True))
        expect(self.loc("#page-workbenches")).to_contain_text(LABEL)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.pick.call_count, 3)
        self.assertEqual(self.scan.call_count, 2)
        self.assertEqual(json.loads(self.file.read_bytes())["default_id"], key)
        self.assertEqual(self.overview(), data)
        expect(self.loc("#ov-workbench-name")).to_have_text(LABEL)
        self.click("#ov-workbench-open", WB + "/open", dict(id=key))
        self.assertEqual(self.launches, [self.custom])
        self.loc("#ov-workbench-other").select_option(detected)
        self.click("#ov-workbench-other-open", WB + "/open", dict(id=detected))
        self.assertEqual(self.launches, [self.custom, self.detected])
        self.assertEqual(self.request(WB), data)
        self.assertEqual(self.starts, 0)
        self.custom.unlink()
        self.request(WB + "/open", dict(id=key), status=400)
        self.assertEqual(self.launches, [self.custom, self.detected])
        missing = self.overview()
        self.assertIs(next(r for r in missing["items"] if r["id"] == key)["available"], False)
        self.assertEqual(missing["default_id"], key)
        self.assertIs(missing["auto_open"], False)
        expect(self.loc("#ov-workbench-missing")).to_be_visible()
        expect(self.loc("#ov-workbench-open")).to_be_disabled()
        rescanned = self.click("#ov-workbench-manage", WB + "/scan", {})
        self.assertEqual(rescanned["default_id"], key)
        expect(self.loc(f'[data-wb-id="{key}"] [data-wb-action="default"]')).to_be_enabled()
        expect(self.loc(f'[data-wb-id="{key}"] [data-wb-action="open"]')).to_be_disabled()
        data = self.action(key, "remove")
        self.assertEqual((data["default_id"], data["auto_open"]), ("", False))
        self.assertEqual([r["id"] for r in data["items"]], [detected])
        self.action(detected, "remove")
        self.assertTrue(self.detected.is_file())
        self.assertEqual(self.request(WB)["items"], [])
        self.assertEqual(cfg.SETTINGS_FILE.read_bytes(), self.settings_before)
        self.assertEqual(self.launches, [self.custom, self.detected])

    def test_service_switch_and_copy(self):
        self.first_scan()
        api_button, model_button = "#wb-copy-api", "#wb-copy-model"
        for selector in (api_button, model_button):
            expect(self.loc(selector)).to_be_disabled()
        self.online()
        self.verified = False
        unverified = self.refresh()
        self.assertTrue(unverified["online"] and not unverified["instance_verified"])
        for selector in (api_button, model_button):
            expect(self.loc(selector)).to_be_disabled()
        self.verified = True
        self.refresh()
        self.go("overview")
        self.loc("#ov-target").select_option(self.names[1])
        expect(self.loc("#ov-model")).to_have_text(self.names[1])
        self.go("workbenches")
        for port, model in ((8111, "Demo/Beta +"), (8222, "Gamma")):
            if port == 8222:
                self.names = [model]
                self.online(port)
                cfg.save(dict(cfg.load(), port=port))
            state = self.refresh()
            address = listeners.url(port) + "/v1"
            self.assertEqual((state["api_url"], state["request_model"]), (address, model))
            for selector, value in ((api_button, address), (model_button, model)):
                expect(self.loc("#page-workbenches")).to_contain_text(value)
                self.click(selector, "/api/clipboard", dict(text=value))
            self.assertEqual(self.copies[-2:], [address, model])
        self.listener = None
        self.refresh()
        for selector in (api_button, model_button):
            expect(self.loc(selector)).to_be_disabled()
        self.assertEqual((len(self.copies), self.launches, self.starts), (4, [], 0))

    def test_managed_start_restart_and_stop(self):
        key = self.first_scan()
        self.action(key, "default")
        self.toggle(True)
        self.go("overview")
        self.request("/api/engine/start", dict(path="stale.basalt"), status=409)
        self.assertEqual((self.starts, self.launches), (0, []))
        self.click("#ov-start", "/api/engine/start")
        expect(self.loc("#page-run")).to_be_visible()
        first = self.refresh()
        self.assertTrue(first["owned"] and not first["online"])
        self.assertEqual(self.launches, [])
        # Simulate a 60 s old process without changing the worker's monotonic deadline.
        with patch.object(engine, "time", wraps=time) as clock:
            clock.time.return_value = self.manager.started_at + 60
            self.cold = True
            self.online()
            warning = self.refresh()
            self.assertEqual(warning["phase"], "error")
            self.assertIs(warning["instance_verified"], False)
            self.assertTrue(self.cold_probe.wait(5), "no background health probe during cold start")
            self.assertEqual(self.launches, [])
            self.cold = False
        self.assertTrue(self.launched.wait(8), "no automatic launch after readiness")
        self.assertEqual(self.launches, [self.detected])
        self.launched.clear()
        self.overview()
        self.go("workbenches")
        self.go("overview")
        self.refresh()
        self.request("/api/engine/stop", dict(instance="stale"), status=409)
        self.request("/api/engine/restart", dict(instance=first["instance"], confirmed_revision="old"), status=400)
        self.assertEqual((self.starts, self.stops, self.launches), (1, 0, [self.detected]))
        self.click("#ov-restart", "/api/engine/restart")
        second = self.refresh()
        self.assertNotEqual(first["instance"], second["instance"])
        self.request("/api/engine/stop", dict(instance=first["instance"]), status=409)
        self.go("workbenches")
        self.toggle(False)
        self.online()
        self.assertTrue(self.refresh()["online"])
        self.assertFalse(self.launched.wait(2), "disabled during startup")
        self.toggle(True)
        self.go("overview")
        self.refresh()
        self.assertFalse(self.launched.wait(1), "enabling must not launch retroactively")
        self.click("#ov-restart", "/api/engine/restart")
        self.assertEqual(self.launches, [self.detected])
        self.online()
        self.assertTrue(self.launched.wait(8), "restart never opened the default")
        self.refresh()
        self.click("#ov-stop", "/api/engine/stop")
        self.assertFalse(self.refresh()["running"])
        self.assertEqual((self.starts, self.stops, self.launches), (3, 3, [self.detected] * 2))

    def test_remote_and_state(self):
        key = self.first_scan()
        self.action(key, "default")
        self.toggle(True)
        self.refresh()
        context = self.page.context
        context.close()
        count = len(self.calls)
        for remote in (False, True):
            self.server.remote = remote
            state = self.request("/api/state")
            self.assertIs(state["web"]["remote"], remote)
            self.assertIs(state["web"]["workbenches_local"], not remote)
            text = json.dumps(state)
            for private in (self.detected.name, key, "default_id", "auto_open"):
                self.assertNotIn(private, text)
        self.request(WB, status=403)
        self.request(WB + "/open", dict(id=key), status=403)
        self.new_peer_page()
        self.assertIsNot(self.page.context, context)
        with self.page.expect_response(self.origin + "/api/hot-models"), \
                self.page.expect_response(lambda r: urlsplit(r.url).path == "/api/state") as boot:
            self.page.goto(self.origin + "/#workbenches")
        self.browser_state(boot.value)
        self.refresh()
        for selector in (NAV, "#ov-workbench-open", "#page-workbenches"):
            expect(self.page.locator(selector)).to_be_hidden()
        self.assertEqual(len(self.calls), count)
        self.assertEqual(self.launches, [])

    def test_gpu_panels(self):
        self.first_scan()
        for mode in ("light", "dark"):
            self.page.emulate_media(color_scheme=mode)
            self.refresh()
            expect(self.loc("html")).to_have_attribute("data-theme", mode)
            for name, selectors in (("overview", ["#ov-gpus"]),
                                    ("monitor", ["#hw-gpu-load-list", "#hw-gpu-vram-list"])):
                self.go(name)
                for selector in selectors:
                    panel = self.loc(selector)
                    expect(panel).to_be_visible()
                    expect(panel.locator(".main")).to_have_count(1)
                    expect(panel.locator(".second")).to_have_count(1)
                    self.assertTrue(panel.evaluate("""list => {
                      const card = getComputedStyle(list.closest('.gpu-panel'));
                      const bars = [...list.querySelectorAll('.bar')];
                      return parseFloat(card.borderTopWidth) > 0 && bars.length === 2 &&
                        card.backgroundColor !== 'rgba(0, 0, 0, 0)' &&
                        [list, ...list.children].every(el => getComputedStyle(el).backgroundColor === card.backgroundColor) &&
                        bars.every(el => getComputedStyle(el).backgroundColor === 'rgba(0, 0, 0, 0)');
                    }"""), (mode, selector))

    def tearDown(self):
        self.assertFalse(self.errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
