"""Offline Edge + in-memory launcher regression: python -B tools/test_health_draft.py -v."""
from dataclasses import replace
import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from test_service import Demo, engine
from test_service_ui import ORIGIN, WEB


B = "Demo/Beta +"
DRAFT = "  未发送\nBeta +  "


class Service(Demo):
    outage = ""

    def http(self, url, *args, **kwargs):
        if self.outage == "timeout" and urlsplit(url).path == "/health":
            raise TimeoutError
        return super().http(url, *args, **kwargs)


class HealthDraft(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = cls.enterClassContext(tempfile.TemporaryDirectory(dir=WEB.parent.parent))
        cls.enterClassContext(patch.dict(os.environ, TEMP=temp, TMP=temp, TMPDIR=temp))
        driver = cls.enterClassContext(sync_playwright())
        cls.browser = driver.chromium.launch(channel="msedge", headless=True, args=[
            "--disable-gpu", "--disable-sync", "--disable-component-update", "--disable-background-networking",
            "--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND",
        ])
        cls.addClassCleanup(cls.browser.close)
        print("Offline Edge", cls.browser.version)

    def setUp(self):
        self.service = self.enterContext(Service())
        self.errors, self.posts, self.states = [], [], []
        self.delay = False
        self.reply = None
        self.delay_state = False
        self.late_state = None
        context = self.enterContext(self.browser.new_context(offline=True, locale="zh-CN", service_workers="block"))
        context.route("**/*", self.route)
        self.page = context.new_page()
        self.page.set_default_timeout(5000)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("dialog", lambda dialog: dialog.accept())
        self.page.add_init_script("window.setInterval = () => 0")
        self.page.goto(ORIGIN + "/#chat")
        self.loc = self.page.locator
        expect(self.loc("#chat-target")).to_have_value("Alpha")
        self.poll(lambda: self.loc("#chat-target").select_option(B))
        expect(self.loc("#chat-model")).to_contain_text(B)
        self.loc("#chat-effort").select_option("max")

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def route(self, route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.netloc == urlsplit(ORIGIN).netloc:
            if path == "/api/state":
                if self.service.outage == "503" and not self.delay_state:
                    status, data = 503, {"ok": False}
                else:
                    status, data = self.service.request(path + "?" + url.query)
                if self.service.outage == "stale":
                    status = 503  # An error status must override a previously successful JSON body.
                self.states.append((status, parse_qs(url.query), data.get("engine", {})))
                if self.delay_state:
                    self.delay_state = False
                    self.late_state = lambda: route.fulfill(status=status, json=data)
                    return
                return route.fulfill(status=status, json=data)
            if path in ("/api/chat", "/api/detect/test"):
                self.posts.append(path)
                code, data = self.service.request(path, req.post_data_json)
                if self.delay and path == "/api/chat":
                    self.reply = lambda: route.fulfill(status=code, json=data)
                    return
                return route.fulfill(status=code, json=data)
            if path in ("/api/session", "/api/net", "/api/models", "/api/hot-models", "/api/hw", "/api/window"):
                return route.fulfill(json={"ok": True, "locale": "zh-CN", "gpus": []})
            file = (WEB / (path.lstrip("/") or "index.html")).resolve()
            if file.is_relative_to(WEB) and file.is_file():
                return route.fulfill(path=file)
        self.errors.append("unexpected route")
        return route.abort()

    def poll(self, action=None):
        with self.page.expect_request_finished(lambda req: urlsplit(req.url).path == "/api/state"):
            if action:
                action()
            else:
                self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")

    def send(self, text):
        self.loc("#chat-text").fill(text)
        self.poll(lambda: self.loc("#chat-text").press("Enter"))
        expect(self.loc("#chat-log")).to_contain_text("Demo reply")
        return self.service.posts[-1]

    def check_blocked(self):
        before = len(self.posts)
        for selector in ("#chat-send", "#dt-test"):
            self.assertTrue(self.loc(selector).is_disabled(), selector)
            self.loc(selector).dispatch_event("click")
        self.loc("#chat-text").press("Enter")
        self.assertEqual(len(self.posts), before)

    def fresh_chat(self, target):
        expect(self.loc("#chat-target")).to_have_value(target)
        expect(self.loc("#chat-text")).to_have_value("")
        expect(self.loc("#chat-log .msg")).to_have_count(0)
        expect(self.loc("#chat-stats")).to_be_hidden()
        sent = self.send("fresh")
        self.assertEqual(sent["model"], target)
        self.assertEqual(sent["messages"], [{"role": "user", "content": "fresh"}])

    def check_outage(self, outage):
        self.assertEqual(self.send("first")["model"], B)
        session = self.loc("#chat-session").input_value()
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = outage
        self.poll()
        status, _, state = self.states[-1]
        self.assertEqual(status, 503 if outage == "503" else 200)
        if outage == "timeout":
            self.assertEqual(state["phase"], "conflict")
            self.assertFalse(state["online"] or state.get("request_model"))
        self.poll()
        self.check_blocked()
        held = self.loc("[data-request-target]").evaluate_all(
            "(els, name) => els.length === 4 && els.every(el => el.disabled && !el.parentElement.hidden && el.value === name)", B)
        draft = self.loc("#chat-text").input_value() == DRAFT
        self.assertEqual(self.posts, ["/api/chat"])
        self.service.outage = ""
        self.poll()
        recovered = self.loc("#chat-target").input_value() == B
        intact = self.loc("#chat-text").input_value() == DRAFT
        print(f"{outage}: held_target={held} held_draft={draft} recovered_B={recovered} recovered_draft={intact}"
              f" recovered_A={self.loc('#chat-target').input_value() == 'Alpha'}")
        self.assertTrue(held and draft and recovered and intact)
        self.assertEqual(self.states[-1][1], {"instance": [self.service.listener.instance], "target": [B]})
        expect(self.loc("#chat-session")).to_have_value(session)
        expect(self.loc("#chat-effort")).to_have_value("max")
        self.assertNotIn("未发送", self.page.evaluate("JSON.stringify([localStorage, sessionStorage])"))
        self.assertEqual(self.posts, ["/api/chat"])
        self.poll(lambda: self.loc("#chat-send").click())
        self.assertEqual(self.posts, ["/api/chat", "/api/chat"])
        self.assertEqual(self.service.settings["alias"], "Alpha")
        sent = self.service.posts[-1]
        self.assertEqual((sent["model"], sent["reasoning_effort"]), (B, "max"))
        self.assertEqual([m["content"] for m in sent["messages"]], ["first", "Demo reply", DRAFT.strip()])

    def test_health_timeout(self):
        self.check_outage("timeout")

    def test_launcher_unavailable(self):
        self.check_outage("503")

    def test_unavailable_with_success_body(self):
        self.service.outage = "stale"
        self.loc("#chat-text").fill(DRAFT)
        self.poll()
        self.check_blocked()
        self.service.outage = ""
        self.poll()
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        expect(self.loc("#chat-target")).to_have_value(B)

    def test_older_success_cannot_reenable_sending(self):
        self.loc("#chat-text").fill(DRAFT)
        self.delay_state = True
        with self.page.expect_request(lambda req: urlsplit(req.url).path == "/api/state"):
            self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.service.outage = "503"
        self.poll()
        self.assertEqual([s[0] for s in self.states[-2:]], [200, 503])
        self.assertIsNotNone(self.late_state)
        self.check_blocked()
        self.poll(self.late_state)
        self.check_blocked()
        self.service.outage = ""
        self.poll()
        expect(self.loc("#chat-send")).to_be_enabled()
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        expect(self.loc("#chat-target")).to_have_value(B)
        self.assertFalse(self.posts)

    def test_edit_during_mixed_failures_and_navigation(self):
        self.send("first")
        saved = self.page.evaluate("sessionStorage.getItem('basalt.chat')")
        self.loc("#chat-text").fill("in progress")
        self.loc('.nav-item[data-page="overview"]').click()
        self.service.outage = "timeout"
        self.poll()
        expect(self.loc("#top-model")).to_have_text("状态未确认")
        expect(self.loc("#ov-model")).to_have_text("状态未确认")
        expect(self.loc("#ov-target")).to_have_value(B)
        expect(self.loc("#ov-target")).to_be_disabled()
        expect(self.loc("#ov-capabilities")).to_be_empty()
        expect(self.loc("#chat-send")).to_be_disabled()
        self.loc('.nav-item[data-page="chat"]').click()
        expect(self.loc("#chat-model")).to_contain_text("状态未确认")
        expect(self.loc("#chat-text")).to_have_value("in progress")
        self.loc("#chat-text").fill(DRAFT)
        for outage in ("503", "timeout"):
            self.service.outage = outage
            self.poll()
            self.check_blocked()
            for selector in ("#chat-new", "#chat-session", "#chat-effort"):
                expect(self.loc(selector)).to_be_disabled()
            self.assertEqual(self.page.evaluate("sessionStorage.getItem('basalt.chat')"), saved)
        self.service.outage = ""
        self.poll()
        expect(self.loc("#chat-target")).to_have_value(B)
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        expect(self.loc("#chat-send")).to_be_enabled()
        expect(self.loc("#dt-test")).to_be_enabled()
        self.assertEqual(self.posts, ["/api/chat"])

    def test_listener_unknown_during_recovery(self):
        self.loc("#chat-text").fill(DRAFT)
        lookup = self.service.lookup
        original = lookup.side_effect
        lookup.side_effect = lambda port: None
        for outage in ("timeout", "", "503", ""):
            self.service.outage = outage
            self.poll()
            self.check_blocked()
            expect(self.loc("#chat-target")).to_have_value(B)
            expect(self.loc("#chat-text")).to_have_value(DRAFT)
        lookup.side_effect = original
        self.poll()
        expect(self.loc("#chat-send")).to_be_enabled()
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        expect(self.loc("#chat-target")).to_have_value(B)
        self.assertFalse(self.posts)

    def test_server_rejects_previous_target_during_timeout(self):
        s = self.service
        s.outage = "timeout"
        self.poll()
        status, _, state = self.states[-1]
        self.assertEqual((status, state["instance"], state["instance_verified"]), (200, s.listener.instance, False))
        self.assertFalse(state["running"] or state["owned"] or state["online"] or state["api_url"])
        self.assertEqual(s.chat(B)[0], 409)
        self.assertFalse(s.request("/api/detect/test", dict(instance=s.listener.instance, model=B))[1]["ok"])
        self.assertFalse(s.posts)

    def test_managed_process_during_timeout(self):
        s = self.service
        m = s.manager
        m.proc = Mock(pid=s.listener.pid)
        m.proc.poll.return_value = None
        m.port, m.model_name, m.phase, m._instance = s.listener.port, "Alpha", "loaded", "managed"
        self.poll()
        expect(self.loc("#chat-target")).to_have_value("Alpha")
        self.loc("#chat-text").fill(DRAFT)
        s.outage = "timeout"
        self.poll()
        self.check_blocked()
        state = self.states[-1][2]
        self.assertTrue(state["owned"] and state["running"])
        self.assertFalse(state["instance_verified"] or state["online"])
        s.outage = ""
        self.poll()
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        expect(self.loc("#chat-target")).to_have_value("Alpha")
        expect(self.loc("#chat-send")).to_be_enabled()

    def test_confirmed_stop(self):
        self.send("first")
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "503"
        self.poll()
        self.service.outage = ""
        with patch.object(engine, "port_free", return_value=True), patch.object(engine.listeners, "lookup", return_value=None):
            self.poll()
        self.assertEqual(self.states[-1][2]["phase"], "idle")
        expect(self.loc("#chat-text")).to_have_value("")
        self.check_blocked()
        self.poll()
        self.fresh_chat("Alpha")

    def test_port_change_without_listener_identity(self):
        self.send("first")
        self.loc("#chat-text").fill(DRAFT)
        self.service.settings["port"] = 8222
        self.service.outage = "timeout"
        with patch.object(engine.listeners, "lookup", return_value=None):
            self.poll()
        expect(self.loc("#chat-text")).to_have_value("")
        expect(self.loc("#chat-target")).to_be_hidden()
        self.service.listener = replace(self.service.listener, port=8222)
        self.service.outage = ""
        self.poll()
        self.assertEqual(self.states[-1][1], {})
        self.fresh_chat("Alpha")

    def test_replacement_during_timeout(self):
        self.send("first")
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "timeout"
        self.poll()
        self.service.listener = replace(self.service.listener, created=11.0)
        self.poll()
        self.check_blocked()
        expect(self.loc("#chat-text")).to_have_value("")
        expect(self.loc("#chat-log .msg")).to_have_count(0)
        self.service.outage = ""
        self.poll()
        self.assertEqual(self.states[-1][1], {})
        self.fresh_chat("Alpha")

    def test_replacement_with_same_model_after_503(self):
        self.send("first")
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "503"
        self.poll()
        self.service.listener = replace(self.service.listener, created=11.0)
        self.service.settings["alias"] = B
        self.service.outage = ""
        self.poll()
        expect(self.loc("#chat-session option")).to_have_count(1)
        self.fresh_chat(B)

    def test_model_removed_after_timeout(self):
        self.send("first")
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "timeout"
        self.poll()
        self.service.outage = ""
        removed = self.service.rows.pop()
        self.poll()
        expect(self.loc("#chat-target")).to_have_value(B)
        expect(self.loc("#chat-text")).to_have_value("")
        expect(self.loc("#chat-log .msg")).to_have_count(0)
        self.check_blocked()
        self.assertFalse(self.states[-1][2]["request_model"])
        self.service.rows.append(removed)
        self.poll()
        self.fresh_chat(B)

    def test_switch_with_failed_first_poll(self):
        self.send("first")
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "503"
        self.poll(lambda: self.loc("#chat-target").select_option("Alpha"))
        expect(self.loc("#chat-log .msg")).to_have_count(0)
        expect(self.loc("#chat-text")).to_have_value("")
        expect(self.loc("#chat-target")).to_have_value("Alpha")
        self.check_blocked()
        self.service.outage = ""
        self.poll()
        self.fresh_chat("Alpha")
        self.loc("#chat-text").fill("only Alpha")
        self.poll(lambda: self.loc("#chat-target").select_option(B))
        self.fresh_chat(B)

    def test_draft_created_after_selection_during_timeout(self):
        self.poll(lambda: self.loc("#chat-target").select_option("Alpha"))
        self.send("first on Alpha")
        self.loc("#chat-text").fill("only Alpha")
        self.service.outage = "timeout"
        self.poll(lambda: self.loc("#chat-target").select_option(B))
        expect(self.loc("#chat-text")).to_have_value("")
        expect(self.loc("#chat-target")).to_have_value(B)
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "503"
        self.poll()
        self.check_blocked()
        self.service.outage = ""
        self.poll()
        self.assertEqual(self.loc("#chat-text").input_value(), DRAFT)
        self.poll(lambda: self.loc("#chat-send").click())
        sent = self.service.posts[-1]
        self.assertEqual(sent["model"], B)
        self.assertEqual(sent["messages"], [{"role": "user", "content": DRAFT.strip()}])

    def pending_reply(self):
        self.delay = True
        self.loc("#chat-text").fill("sent")
        with self.page.expect_request("**/api/chat"):
            self.loc("#chat-text").press("Enter")
        self.loc("#chat-text").fill(DRAFT)
        self.service.outage = "timeout"
        self.poll()
        self.assertIsNotNone(self.reply)
        self.poll(self.reply)
        self.check_blocked()
        expect(self.loc("#chat-log .pending")).to_have_count(1)
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        self.assertIsNone(self.page.evaluate("sessionStorage.getItem('basalt.chat')"))
        self.assertEqual(self.posts, ["/api/chat"])
        self.delay = False
        self.service.outage = ""

    def test_reply_waits_for_reconfirmation(self):
        self.pending_reply()
        self.poll()
        expect(self.loc("#chat-log .pending")).to_have_count(0)
        expect(self.loc("#chat-log")).to_contain_text("Demo reply")
        expect(self.loc("#chat-text")).to_have_value(DRAFT)
        expect(self.loc("#chat-send")).to_be_enabled()
        self.assertEqual(self.posts, ["/api/chat"])

    def test_reply_discarded_on_replacement(self):
        self.pending_reply()
        self.service.listener = replace(self.service.listener, created=11.0)
        self.poll()
        self.assertIsNone(self.page.evaluate("sessionStorage.getItem('basalt.chat')"))
        self.fresh_chat("Alpha")

    def test_clear_during_outage_discards_reply_and_draft(self):
        self.pending_reply()
        self.loc("#chat-clear").click()
        self.poll()
        self.assertIsNone(self.page.evaluate("sessionStorage.getItem('basalt.chat')"))
        self.fresh_chat(B)


if __name__ == "__main__":
    unittest.main()
