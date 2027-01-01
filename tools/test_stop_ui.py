"""Exercise the launcher's stop buttons against the in-memory API, without starting an engine."""
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from test_service import Demo, api, engine
from test_service_ui import ORIGIN, WEB


class StopUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        driver = cls.enterClassContext(sync_playwright())
        cls.browser = driver.chromium.launch(channel="msedge", args=[
            "--disable-gpu", "--disable-background-networking", "--disable-sync",
            "--disable-component-update", "--host-resolver-rules=MAP * ~NOTFOUND",
        ])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.demo = self.enterContext(Demo())
        self.demo.replace(api.cfg, "read_stored", self.demo.settings)
        self.demo.replace(api.cfg, "save_engine_dir", side_effect=AssertionError("unexpected write"))
        self.demo.manager.proc = Mock(pid=321)
        self.demo.manager.proc.poll.return_value = None
        self.demo.manager._instance = "old"
        self.state = dict(instance="old", owned=True, running=True, phase="loaded", port=8111)
        self.settings = {"locale": "zh-CN"}
        self.launches = []
        self.replace_before_stop = False
        self.hold_activation = False
        self.probe_error = ""
        self.disconnect = False
        self.stop_reply = None
        self.accept = True
        self.activations = 0
        self.stops, self.killed, self.errors, self.dialogs = [], [], [], []
        context = self.enterContext(self.browser.new_context(offline=True, locale="zh-CN", service_workers="block"))
        context.route("**/*", self.route)
        self.page = context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("dialog", self.confirm)
        self.page.add_init_script("window.setInterval = () => 0")
        self.page.set_default_timeout(5000)

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def confirm(self, dialog):
        self.dialogs.append(dialog.type)
        dialog.accept() if self.accept else dialog.dismiss()

    def route(self, route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.netloc == urlsplit(ORIGIN).netloc:
            if path == "/api/state":
                return route.fulfill(json=dict(ok=True, engine=self.state, settings=self.settings))
            if path == "/api/models":
                models = [dict(path="demo.basalt", name="demo", valid=True)] if "last_model" in self.settings else []
                return route.fulfill(json=dict(ok=True, models=models))
            if path == "/api/planning/quick":
                return route.fulfill(json=dict(ok=False))
            if path in ("/api/engine/start", "/api/engine/restart"):
                self.launches.append((path, req.post_data_json))
                return route.fulfill(json=dict(ok=True, message="启动请求已接受"))
            if path == "/api/engines":
                return route.fulfill(json=dict(ok=True, engines=[dict(path="fixture", valid=True)]))
            if path == "/api/engines/activate":
                self.activations += 1
                if self.activations == 1 and self.demo.manager.proc is not None:
                    # Exercise the real conflict response without probing a binary or writing settings.
                    probe = (False, self.probe_error) if self.probe_error else (True, "demo")
                    with patch.object(api.engm, "activate", return_value=probe):
                        code, data = self.demo.request(path, req.post_data_json)
                    if self.hold_activation:
                        self.deliver = lambda: route.fulfill(status=code, json=data)
                        return
                    return route.fulfill(status=code, json=data)
                return route.fulfill(json=dict(ok=True, message="已切换"))
            if path == "/api/engine/stop":
                if self.stop_reply:
                    code, data = self.stop_reply
                    self.stops.append((req.post_data_json.get("instance"), code))
                    return route.fulfill(status=code, json=data)
                if self.disconnect:
                    self.stops.append((req.post_data_json.get("instance"), None))
                    return route.abort()
                manager = self.demo.manager
                if self.replace_before_stop:
                    # The server gets the request AFTER another page completed a restart.
                    manager._instance = self.state["instance"] = "new"
                    manager.proc = Mock(pid=322)
                    manager.proc.poll.return_value = None

                def stop(*args, **kwargs):
                    self.killed.append(manager._instance)
                    manager.proc.poll.return_value = 0

                with patch.object(engine.subprocess, "run", side_effect=stop):
                    code, data = self.demo.request(path, req.post_data_json)
                self.stops.append((req.post_data_json.get("instance"), code))
                return route.fulfill(status=code, json=data)
            if path in ("/api/session", "/api/net", "/api/hot-models", "/api/hw", "/api/window"):
                return route.fulfill(json=dict(ok=True, locale="zh-CN", gpus=[]))
            file = (WEB / (path.lstrip("/") or "index.html")).resolve()
            if file.is_relative_to(WEB) and file.is_file():
                return route.fulfill(path=file)
        self.errors.append("unexpected request")
        route.abort()

    def open(self, name):
        if self.page.url == "about:blank":
            self.page.goto(ORIGIN + "/#" + name)
        else:
            self.page.locator(f'.nav-item[data-page="{name}"]').click()
        expect(self.page.locator("#page-" + name)).to_be_visible()
        selector = {"overview": "#ov-stop", "run": "#run-stop", "engines": '[data-act="activate"]'}[name]
        return self.page.locator(selector)

    def check_stale(self, name):
        self.replace_before_stop = True
        self.open(name).click()
        expect(self.page.locator("#toast.show")).to_be_visible()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.stops, [("old", 409)])
        self.assertEqual(self.activations, int(name == "engines"))
        expect(self.page.locator("#toast")).to_contain_text("实例")

    def test_stale_overview(self):
        self.check_stale("overview")

    def test_stale_run(self):
        self.check_stale("run")

    def test_switch_aborts_on_stop_conflict(self):
        self.check_stale("engines")

    def test_new_instance_during_activation(self):
        self.hold_activation = True
        with self.page.expect_request("**/api/engines/activate"):
            self.open("engines").click()
        self.state["instance"] = self.demo.manager._instance = "new"
        with self.page.expect_request_finished(lambda req: urlsplit(req.url).path == "/api/state"):
            self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        self.deliver()
        expect(self.page.locator("#toast.show")).to_be_visible()
        self.assertEqual((self.dialogs, self.stops, self.killed, self.activations), ([], [], [], 1))

    def test_normal_stop(self):
        self.open("overview").click()
        expect(self.page.locator("#toast")).to_contain_text("已停止")
        self.assertEqual(self.stops, [("old", 200)])
        self.assertEqual(self.killed, ["old"])

    def test_normal_switch(self):
        self.open("engines").click()
        expect(self.page.locator("#toast")).to_contain_text("已切换")
        self.assertEqual(self.stops, [("old", 200)])
        self.assertEqual(self.killed, ["old"])
        self.assertEqual(self.activations, 2)

    def test_plain_switch_never_stops(self):
        self.demo.manager.proc = None
        self.state.update(owned=False, running=False, phase="idle", instance="idle:8111")
        self.open("engines").click()
        expect(self.page.locator("#toast")).to_contain_text("已切换")
        self.assertEqual((self.dialogs, self.stops, self.activations), ([], [], 1))

    def check_launch(self, action):
        self.settings.update(last_model="demo.basalt", preview={"engine": {}}, port=8111,
                             profile_review=dict(revision="review", errors=[], rows=[], warnings=[]))
        self.open("overview")
        self.page.locator("#ov-" + action).click()
        expect(self.page.locator("#toast")).to_contain_text("启动请求已接受")
        body = dict(path="demo.basalt", instance=self.state["instance"], confirmed_revision="review")
        self.assertEqual(self.launches, [("/api/engine/" + action, body)])
        self.assertEqual(self.dialogs, ["confirm"] if action == "restart" else [])
        self.assertEqual(self.stops, [])

    def test_normal_start(self):
        self.state.update(owned=False, running=False, phase="idle", instance="idle:8111")
        self.check_launch("start")

    def test_normal_restart(self):
        self.check_launch("restart")

    def test_unresponsive_process_can_still_be_stopped_manually(self):
        self.state.update(phase="error", instance_verified=False)
        self.open("run").click()
        expect(self.page.locator("#toast")).to_contain_text("已停止")
        self.assertEqual(self.stops, [("old", 200)])

    def test_unverified_service_never_stopped_by_switch(self):
        self.state.update(phase="error", instance_verified=False)
        self.open("engines").click()
        expect(self.page.locator("#toast.bad")).to_be_visible()
        self.assertEqual((self.dialogs, self.stops, self.activations), ([], [], 1))

    def test_stopping_process(self):
        self.state.update(phase="stopping")
        self.assertTrue(self.open("overview").is_disabled())
        self.assertTrue(self.open("run").is_disabled())
        self.open("engines").click()
        expect(self.page.locator("#toast.bad")).to_be_visible()
        self.assertEqual((self.dialogs, self.stops, self.activations), ([], [], 1))

    def test_no_instance(self):
        self.state.pop("instance")
        self.assertTrue(self.open("run").is_disabled())
        self.assertTrue(self.open("overview").is_disabled())

    def test_external_service(self):
        self.state.update(owned=False, external=True, phase="external")
        self.assertTrue(self.open("overview").is_disabled())
        self.assertTrue(self.open("run").is_disabled())
        self.open("engines").click()
        expect(self.page.locator("#toast.show")).to_be_visible()
        self.assertEqual((self.dialogs, self.stops, self.activations), ([], [], 1))

    def test_unrelated_probe_error_does_not_offer_stop(self):
        self.probe_error = "运行环境不完整"
        self.open("engines").click()
        expect(self.page.locator("#toast.show")).to_be_visible()
        self.assertEqual((self.dialogs, self.stops, self.activations), ([], [], 1))

    def test_unknown_stop_result_does_not_retry_switch(self):
        self.disconnect = True
        self.open("engines").click()
        expect(self.page.locator("#toast.bad")).to_contain_text("连接")
        self.assertEqual((self.stops, self.killed, self.activations), ([("old", None)], [], 1))

    def check_stop_failure(self, status, body):
        self.stop_reply = (status, body)
        self.open("engines").click()
        expect(self.page.locator("#toast.show")).to_be_visible()
        self.assertEqual((self.stops, self.killed, self.activations), ([("old", status)], [], 1))
        expect(self.page.locator("#toast.bad")).to_be_visible()

    def test_refused_stop_does_not_retry_switch(self):
        self.check_stop_failure(400, {"ok": False, "error": "进程没有退出"})
        expect(self.page.locator("#toast")).to_contain_text("进程没有退出")

    def test_malformed_stop_does_not_retry_switch(self):
        self.check_stop_failure(200, {"ok": "false"})

    def test_http_error_does_not_retry_switch(self):
        self.check_stop_failure(500, {"ok": True})

    def test_cancel_switch(self):
        self.accept = False
        with self.page.expect_event("dialog"):
            self.open("engines").click()
        self.assertEqual(self.dialogs, ["confirm"])
        self.assertEqual(self.stops, [])
        self.assertEqual(self.activations, 1)


if __name__ == "__main__":
    unittest.main()
