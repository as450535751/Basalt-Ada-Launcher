"""Offline chat regression: python tools/test_chat.py -v (Playwright + Edge on Windows).

Serve only the local web assets in a fresh browser context. Hold chat promises in
the page so a test can deliver even a cancelled request after a newer one starts.
"""
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_metrics import TIMING, USAGE, chat_result

WEB = Path(__file__).resolve().parents[1] / "web"
A = dict(instance="8100:11:1", port=8100, request_model="alpha", model="alpha",
         phase="external", running=True, online=True, loaded=True,
         live={"context": {"max_positions": 4096}})
B = dict(A, instance="8200:22:2", port=8200, request_model="beta", model="beta")
ALIAS = dict(A, request_model="other / alpha")  # reported model deliberately unchanged
RESTART = dict(A, instance="8100:11:3")  # same port, PID and model; new start time
LOADING = dict(A, loading=True, loaded=False, model="", request_model=None)

FIXTURE = """
const localAsset = window.fetch.bind(window);
const initial = %s;
let engine = initial;
try { engine = JSON.parse(sessionStorage.getItem('test.engine')) || initial; } catch {}
const fixture = window.fixture = {
  engine, calls: [], polls: 0, writes: 0,
};
const save = Storage.prototype.setItem;
Storage.prototype.setItem = function (key, value) {
  if (key === 'basalt.chat' && this === sessionStorage) {
    fixture.writes++;
    if (fixture.full) throw new DOMException('full', 'QuotaExceededError');
  }
  save.call(this, key, value);
};
window.setInterval = () => 0; // poll on demand via the real visibilitychange handler
const response = data => ({status: 200, json: async () => data});
window.fetch = async (path, opts) => {
  if (path.startsWith('i18n/')) return localAsset(path, opts);
  if (path === 'api/state') {
    fixture.polls++;
    return response({ok: true, engine: fixture.engine, settings: {locale: 'zh-CN'}});
  }
  if (path === 'api/chat') {
    return new Promise((resolve, reject) => {
      fixture.calls.push({body: JSON.parse(opts.body), signal: opts.signal, finish: data =>
        data ? resolve(response(data)) : reject(new Error('offline'))});
    });
  }
  if (['api/session', 'api/net', 'api/models', 'api/hw', 'api/hot-models'].includes(path))
    return response({ok: true, locale: 'zh-CN'});
  throw new Error('unexpected API call');
};
""" % json.dumps(A)


def answer(text="reply", speed=12):
    return dict(ok=True, text=text, timings={"decode_tps": speed},
                usage={"prompt_tokens": 3, "completion_tokens": 1})


def user(text):
    return {"role": "user", "content": text}


def bot(text):
    return {"role": "assistant", "content": text}


MARKER = "FICTIONAL_REASONING"
NO_BODY = ({}, {"content": None}, {"content": ""}, {"content": " \t\n\u3000"})


def engine_reply(message, finish="stop"):
    return chat_result(dict(choices=[dict(message=message, finish_reason=finish)],
                            timings=TIMING, usage=USAGE, first_token_s=.75))


class ChatReply(unittest.TestCase):
    def test_no_body_never_returns_reasoning(self):
        for fields in (*NO_BODY, {"content": [{"thinking": MARKER}]}):
            with self.subTest(fields=fields):
                reply = engine_reply(dict(fields, reasoning_content=MARKER), "length")
                self.assertNotIn(MARKER, json.dumps(reply))
                self.assertTrue(reply["ok"] and reply["reasoning_only"])
                self.assertEqual(reply["text"], "")
                self.assertTrue(reply["truncated"])
                self.assertEqual(reply["usage"], USAGE)
                self.assertEqual(reply["timings"]["ttft_ms"], 750)
                self.assertEqual(reply["timings"]["decode_tps"], 100)

    def test_only_explicit_answer_is_returned(self):
        text = "  visible reply\n"
        reply = engine_reply(dict(content=text, reasoning_content=MARKER))
        self.assertNotIn(MARKER, json.dumps(reply))
        self.assertEqual(reply["text"], text)
        self.assertFalse(reply["reasoning_only"])
        self.assertEqual(engine_reply(dict(content=text, reasoning_content=text))["text"], text)
        self.assertFalse(engine_reply({})["reasoning_only"])


class Chat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        driver = sync_playwright().start()
        cls.addClassCleanup(driver.stop)
        cls.browser = driver.chromium.launch(
            channel="msedge" if sys.platform == "win32" else None,
            args=["--disable-gpu", "--disable-background-networking", "--disable-component-update",
                  "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(locale="zh-CN", offline=True, service_workers="block")
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(3000)
        self.errors = []
        self.page.on("pageerror", lambda exc: self.errors.append(exc.message))
        self.page.route("**/*", self.asset)
        self.page.add_init_script(FIXTURE)
        self.js = self.page.evaluate
        self.page.goto("https://chat.test/#chat")
        self.page.wait_for_selector("#page-chat")

    def asset(self, route):
        url = urlparse(route.request.url)
        file = (WEB / (url.path.lstrip("/") or "index.html")).resolve()
        if url.hostname == "chat.test" and file.is_relative_to(WEB) and file.is_file():
            route.fulfill(path=file)
        else:
            self.errors.append("unexpected asset request")
            route.abort()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def switch(self, engine):
        self.js("""engine => {
            fixture.engine = engine;
            document.dispatchEvent(new Event('visibilitychange'));
        }""", engine)

    def refresh(self, engine=A):
        self.js("e => sessionStorage.setItem('test.engine', JSON.stringify(e))", engine)
        self.page.reload()
        self.page.wait_for_selector("#page-chat")

    def send(self, text):
        index = self.js("fixture.calls.length")
        self.page.fill("#chat-text", text)
        self.page.press("#chat-text", "Enter")
        self.assertEqual(self.js("fixture.calls.length"), index + 1)
        return self.js("fixture.calls.at(-1).body")

    def finish(self, result, index=-1):
        self.js("([i, data]) => fixture.calls.at(i).finish(data)", [index, result])

    def exchange(self):
        self.send("first")
        self.finish(answer())

    def snapshot(self):
        return self.js("""() => ({
            log: document.querySelector('#chat-log').innerHTML,
            stats: document.querySelector('#chat-stats').outerHTML,
            context: document.querySelector('#chat-ctx').outerHTML,
            sessions: document.querySelector('#chat-session')?.outerHTML,
            toast: document.querySelector('#toast').textContent,
            disabled: document.querySelector('#chat-send').disabled,
            saved: sessionStorage.getItem('basalt.chat'), writes: fixture.writes,
            polls: fixture.polls, calls: fixture.calls.length
        })""")

    def assert_empty(self):
        self.assertEqual(self.page.locator("#chat-log .msg").count(), 0)
        self.assertFalse(self.page.is_visible("#chat-stats"))
        self.assertFalse(self.page.is_visible("#chat-ctx"))

    def test_continuity(self):
        self.exchange()
        self.switch(dict(A, model="reported-name"))
        self.assertTrue(self.page.is_visible("#chat-stats"))
        self.assertTrue(self.page.is_visible("#chat-ctx"))
        self.assertEqual(self.page.inner_text("#cs-avg"), "12 / 12 tok/s")
        body = self.send("next")
        self.assertEqual(body["messages"], [user("first"), bot("reply"), user("next")])
        self.assertEqual((body["model"], body["instance"]), ("alpha", A["instance"]))
        self.finish(answer("second", 24))
        self.assertEqual(self.page.inner_text("#cs-avg"), "18 / 24 tok/s")

    def test_request_target_stays_ready_while_other_model_loads(self):
        self.exchange()
        self.switch(dict(A, loading=True, model="other"))
        self.assertFalse(self.page.is_disabled("#chat-send"))
        self.assertEqual(self.send("next")["messages"], [user("first"), bot("reply"), user("next")])
        self.finish(answer("second"))
        self.assertFalse(self.page.is_disabled("#chat-send"))

    def test_click_navigation_and_sampling(self):
        self.page.fill("#chat-temp", "0.4")
        self.page.select_option("#chat-maxtok", "512")
        self.page.select_option("#chat-effort", "high")
        self.page.fill("#chat-text", "example input")
        self.page.click("#chat-send")
        self.page.click('.nav-item[data-page="models"]')
        self.page.click('.nav-item[data-page="chat"]')
        self.assertTrue(self.page.is_disabled("#chat-send"))
        self.assertEqual(self.page.locator(".msg.pending").count(), 1)
        self.finish(dict(answer("visible output"), reasoning="internal field"))
        self.assertNotIn("internal field", self.snapshot()["saved"])
        self.assertNotIn("example input", self.js("JSON.stringify(localStorage)"))
        self.refresh()
        body = self.send("next")
        self.assertEqual((body["temperature"], body["max_tokens"], body["effort"]), (0.4, 512, "high"))
        self.assertEqual(body["messages"], [user("example input"), bot("visible output"), user("next")])

    def check_switch(self, target):
        self.exchange()
        self.switch(target)
        self.assertEqual(self.js("fixture.calls.length"), 1)
        body = self.send("fresh")
        self.assertEqual(body["messages"], [user("fresh")])
        self.assertEqual((body["model"], body["instance"]), (target["request_model"], target["instance"]))
        self.assertEqual(self.page.locator("#chat-session option").count(), 1)
        self.assertFalse(self.page.is_visible("#chat-stats"))
        self.finish(answer("new", 40))
        self.assertEqual(self.page.inner_text("#cs-avg"), "40 / 40 tok/s")

    def test_service_change(self):
        self.check_switch(B)

    def test_request_model_change(self):
        self.check_switch(ALIAS)

    def test_same_port_restart(self):
        self.check_switch(RESTART)

    def test_return_requires_explicit_choice(self):
        self.exchange()
        first = self.page.input_value("#chat-session")
        self.page.fill("#chat-text", "draft")
        self.switch(B)
        self.assert_empty()
        self.assertEqual(self.page.input_value("#chat-text"), "")
        self.assertEqual(self.page.locator("#chat-session option").count(), 1)
        self.exchange()
        self.switch(A)
        self.assert_empty()
        self.assertEqual(self.send("new")["messages"], [user("new")])
        self.finish(answer("different", 30))
        self.page.select_option("#chat-session", first)
        self.assertEqual(self.page.inner_text("#cs-avg"), "12 / 12 tok/s")
        self.assertEqual(self.send("resume")["messages"], [user("first"), bot("reply"), user("resume")])

    def test_clear_only_chosen_session(self):
        self.exchange()
        first = self.page.input_value("#chat-session")
        self.page.click("#chat-new")
        self.assert_empty()
        self.assertEqual(self.send("delete")["messages"], [user("delete")])
        self.finish(answer("discard", 30))
        self.page.click("#chat-clear")
        self.refresh()
        self.assert_empty()
        self.assertNotIn("discard", self.snapshot()["saved"] or "")
        self.page.select_option("#chat-session", first)
        self.refresh()
        self.assertEqual(self.page.inner_text("#cs-avg"), "12 / 12 tok/s")
        self.assertEqual(self.send("resume")["messages"], [user("first"), bot("reply"), user("resume")])

    def test_new_during_request_and_late_after_success(self):
        self.exchange()
        first = self.page.input_value("#chat-session")
        self.send("abandoned")
        self.page.click("#chat-new")
        self.assertTrue(self.js("fixture.calls[1].signal?.aborted"))
        self.assertEqual(self.send("new")["messages"], [user("new")])
        self.finish(answer("current", 35))
        before = self.snapshot()
        self.finish(None, 1)
        self.assertEqual(self.snapshot(), before)
        self.refresh()
        self.assertEqual(self.page.inner_text("#cs-avg"), "35 / 35 tok/s")
        self.assertNotIn("abandoned", self.snapshot()["saved"])
        self.page.select_option("#chat-session", first)
        self.assertEqual(self.send("resume")["messages"], [user("first"), bot("reply"), user("resume")])

    def test_select_while_busy_then_clear_with_history(self):
        self.exchange()
        first = self.page.input_value("#chat-session")
        self.page.click("#chat-new")
        self.send("discard")
        self.page.select_option("#chat-session", first)
        self.send("pending")
        before = self.snapshot()
        self.finish(answer("stale"), 1)
        self.assertEqual(self.snapshot(), before)
        self.page.click("#chat-clear")
        self.assert_empty()
        before = self.snapshot()
        self.finish(answer("also stale"), 2)
        self.assertEqual(self.snapshot(), before)
        self.refresh()
        self.assert_empty()
        self.assertEqual(self.page.locator("#chat-session option").count(), 1)

    def check_late(self, result, target=None):
        self.send("abandoned")
        if target:
            self.switch(target)
        else:
            self.page.click("#chat-clear")
        self.assertEqual(self.send("current")["messages"], [user("current")])
        before = self.snapshot()
        self.assertTrue(before["disabled"])
        self.finish(result, 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.page.locator(".msg.pending").count(), 1)
        self.page.fill("#chat-text", "duplicate")
        self.page.press("#chat-text", "Enter")
        self.assertEqual(self.js("fixture.calls.length"), 2)
        self.finish(answer("accepted", 30))
        self.assertFalse(self.page.is_disabled("#chat-send"))
        self.assertEqual(self.page.inner_text("#cs-avg"), "30 / 30 tok/s")
        self.assertNotIn("abandoned", self.snapshot()["saved"] or "")

    def test_clear_late_success(self):
        self.check_late(dict(answer("stale"), truncated=True))

    def test_clear_late_error(self):
        self.check_late({"ok": False, "error": "stale"})

    def test_clear_late_exception(self):
        self.check_late(None)

    def test_switch_late_success(self):
        self.check_late(answer("stale"), ALIAS)

    def test_switch_late_error(self):
        self.check_late({"ok": False, "error": "stale"}, RESTART)

    def test_switch_late_exception(self):
        self.check_late(None, B)

    def test_late_after_selecting_same_session_again(self):
        self.exchange()
        first = self.page.input_value("#chat-session")
        self.send("abandoned")
        self.switch(ALIAS)
        self.switch(A)
        self.page.select_option("#chat-session", first)
        self.assertEqual(self.send("retry")["messages"], [user("first"), bot("reply"), user("retry")])
        before = self.snapshot()
        self.finish(answer("stale"), 1)
        self.assertEqual(self.snapshot(), before)
        self.finish(answer("accepted"))

    def test_refresh_active_and_interrupted(self):
        self.exchange()
        self.send("interrupted")
        self.refresh()
        self.assertFalse(self.page.is_disabled("#chat-send"))
        self.assertEqual(self.page.inner_text("#cs-avg"), "12 / 12 tok/s")
        self.assertEqual(self.send("next")["messages"], [user("first"), bot("reply"), user("next")])

    def test_first_turn_interrupted_and_same_model_reload(self):
        self.send("interrupted")
        self.refresh()
        self.assert_empty()
        self.assertEqual(self.send("fresh")["messages"], [user("fresh")])
        self.finish(answer())
        self.refresh(LOADING)
        self.assert_empty()
        self.switch(A)
        self.assertEqual(self.send("next")["messages"], [user("fresh"), bot("reply"), user("next")])

    def test_current_failure_and_retry(self):
        self.exchange()
        for result in ({"ok": False, "error": "fixture failure"}, None):
            self.send("failed input")
            self.finish(result)
            self.assertFalse(self.page.is_disabled("#chat-send"))
            self.assertEqual(self.page.inner_text("#cs-avg"), "12 / 12 tok/s")
        self.refresh()
        self.assertEqual(self.page.locator(".msg.err").count(), 2)
        self.assertEqual(self.send("retry")["messages"], [user("first"), bot("reply"), user("retry")])

    def test_no_body_is_display_only(self):
        self.exchange()
        before = self.snapshot()
        for fields in NO_BODY:
            with self.subTest(fields=fields):
                self.assertEqual(self.send("incomplete")["messages"], [user("first"), bot("reply"), user("incomplete")])
                self.finish(engine_reply(dict(fields, reasoning_content=MARKER), "length"))
                after = self.snapshot()
                self.assertNotIn(MARKER, after["log"])
                self.assertEqual(self.page.locator("#chat-log .msg.err").count(), 1)
                self.assertIn("没有正文", self.page.inner_text("#chat-log .msg.err"))
                self.assertIn("max_tokens", self.page.inner_text("#chat-log .msg.err"))
                self.assertEqual(self.page.locator("#chat-log .msg.bot").count(), 1)
                self.assertEqual(self.page.inner_text("#cs-decode"), "100 tok/s")
                self.assertEqual(self.page.inner_text("#cs-ttft"), "750 ms")
                self.assertEqual(after["saved"], before["saved"])
                self.assertEqual(after["writes"], before["writes"])
                self.assertFalse(after["disabled"])
        self.refresh()
        self.assertEqual(self.page.inner_text("#cs-avg"), "12 / 12 tok/s")
        self.assertEqual(self.send("retry")["messages"], [user("first"), bot("reply"), user("retry")])
        self.finish(engine_reply(dict(content="visible", reasoning_content=MARKER)))
        self.assertEqual(self.page.inner_text("#cs-avg"), "56 / 100 tok/s")
        self.assertNotIn(MARKER, self.snapshot()["saved"])
        self.refresh()
        self.assertEqual(self.send("next")["messages"],
                         [user("first"), bot("reply"), user("retry"), bot("visible"), user("next")])

    def test_legacy_reasoning_and_empty_first_turn(self):
        for fields in ({}, {"text": None}, {"text": ""}, {"text": " \n\t"}, {"text": MARKER}):
            self.assertEqual(self.send("ask")["messages"], [user("ask")])
            self.finish(dict(ok=True, reasoning=MARKER, **fields))
            self.assertNotIn(MARKER, self.page.content())
            self.assertNotIn(MARKER, self.js("JSON.stringify(localStorage)"))
            self.assertEqual(self.page.locator("#chat-log .msg.err").count(), 1)
            self.assertIn("没有正文", self.page.inner_text("#chat-log .msg.err"))
            self.assertIsNone(self.snapshot()["saved"])
        self.page.click("#chat-clear")
        self.assert_empty()
        self.send("blank")
        self.finish(engine_reply({}))
        self.assertIn("空回复", self.page.inner_text("#chat-log .msg.err"))
        self.switch(B)
        self.assert_empty()
        self.assertEqual(self.send("fresh")["messages"], [user("fresh")])

    def test_no_body_waits_for_the_same_target(self):
        self.send("trial")
        self.switch(LOADING)
        self.finish(engine_reply(dict(reasoning=MARKER)))
        self.assertTrue(self.page.is_disabled("#chat-send"))
        self.assertEqual(self.page.locator("#chat-log .msg.err").count(), 0)
        self.switch(A)
        self.assertFalse(self.page.is_disabled("#chat-send"))
        for locale, label in (("en", "no answer text"), ("ja", "本文はありません"),
                              ("zh-TW", "沒有正文"), ("zh-CN", "没有正文")):
            self.js("value => I18N.setLocale(value)", locale)
            self.assertIn(label, self.page.inner_text("#chat-log .msg.err"))
        self.assertEqual(self.snapshot()["writes"], 0)
        self.page.click("#chat-new")
        self.assert_empty()
        self.assertEqual(self.send("next")["messages"], [user("next")])

    def test_late_reasoning_only_reply(self):
        self.check_late(engine_reply(dict(reasoning_content=MARKER), "length"), ALIAS)

    def test_mismatched_refresh(self):
        self.exchange()
        self.refresh(ALIAS)
        self.assertEqual(self.send("new")["messages"], [user("new")])
        self.refresh(RESTART)
        self.assert_empty()
        self.refresh(A)
        self.assert_empty()

    def test_legacy_and_invalid_storage(self):
        legacy = dict(messages=[user("unowned")], last=dict(answer(), instance=A["instance"], model="alpha"))
        for raw in (json.dumps(legacy), "{", '{"version":2,"sessions":[null]}'):
            self.js("raw => sessionStorage.setItem('basalt.chat', raw)", raw)
            self.refresh()
            self.assertEqual(self.send("safe")["messages"], [user("safe")])

    def test_corrupt_ownership_or_turn(self):
        self.exchange()
        saved = self.snapshot()["saved"]
        for patch in ({"instance": ""}, {"model": None}, {"last": {"instance": "other", "model": "alpha"}},
                      {"messages": [user("incomplete")]}, {"decode": ["oops"]}):
            data = json.loads(saved)
            data["sessions"][0].update(patch)
            self.js("data => sessionStorage.setItem('basalt.chat', JSON.stringify(data))", data)
            self.refresh()
            self.assert_empty()
            self.assertEqual(self.send("safe")["messages"], [user("safe")])

    def test_ambiguous_saved_session(self):
        self.exchange()
        data = json.loads(self.snapshot()["saved"])
        data["sessions"].append(dict(data["sessions"][0], messages=[user("other"), bot("different")]))
        self.js("data => sessionStorage.setItem('basalt.chat', JSON.stringify(data))", data)
        self.refresh()
        self.assert_empty()
        self.assertEqual(self.page.locator("#chat-session option").count(), 1)
        self.assertEqual(self.send("safe")["messages"], [user("safe")])

    def test_clear_when_storage_full(self):
        self.exchange()
        self.js("fixture.full = true")
        self.page.click("#chat-clear")
        self.refresh()
        self.assertEqual(self.send("safe")["messages"], [user("safe")])

    def test_storage_full_with_other_sessions(self):
        self.exchange()
        self.page.click("#chat-new")
        self.exchange()
        self.js("fixture.full = true")
        self.page.click("#chat-clear")
        self.assertTrue(self.page.inner_text("#chat-storage"))
        self.refresh()
        self.assertEqual(self.send("safe")["messages"], [user("safe")])

    def test_no_session_storage(self):
        self.page.add_init_script("""Object.defineProperty(window, "sessionStorage", {
            get() { throw new DOMException("disabled", "SecurityError"); }
        })""")
        self.page.reload()
        self.page.wait_for_selector("#page-chat")
        self.exchange()
        self.assertTrue(self.page.inner_text("#chat-storage"))
        self.assertEqual(self.send("next")["messages"], [user("first"), bot("reply"), user("next")])
        self.switch(B)
        self.assertEqual(self.send("fresh")["messages"], [user("fresh")])

    def test_on_demand_loading(self):
        self.switch(dict(A, loaded=False, model=""))
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.assertTrue(self.send("load")["allow_load"])
        self.switch(LOADING)
        self.finish(answer())
        self.assertTrue(self.page.is_disabled("#chat-send"))
        self.assertNotIn("reply", self.snapshot()["saved"] or "")
        self.switch(A)
        self.assertEqual(self.send("next")["messages"], [user("load"), bot("reply"), user("next")])

    def test_model_changes_during_loading(self):
        self.send("old")
        self.switch(LOADING)
        self.finish(answer("deferred"))
        self.switch(ALIAS)
        self.assert_empty()
        self.assertNotIn("deferred", self.snapshot()["saved"] or "")
        self.assertEqual(self.send("fresh")["messages"], [user("fresh")])

    def test_disconnected(self):
        self.exchange()
        self.switch({"phase": "error"})
        self.assert_empty()
        self.assertTrue(self.page.is_disabled("#chat-send"))
        self.switch(A)
        self.assertEqual(self.send("reconnected")["messages"], [user("reconnected")])

    def test_unverified_view_pauses_without_discarding_history(self):
        self.exchange()
        saved = self.snapshot()["saved"]
        self.page.fill("#chat-text", "draft")
        for state in ({"phase": "error", "port": A["port"]}, dict(A, online=False)):
            self.switch(dict(state, instance_verified=False))
            self.assert_empty()
            self.assertNotIn("reply", self.page.inner_text("#chat-log"))
            self.assertTrue(self.page.is_disabled("#chat-send"))
            self.assertEqual(self.snapshot()["saved"], saved)
        self.page.click('.nav-item[data-page="overview"]')
        self.page.click('.nav-item[data-page="chat"]')
        self.assert_empty()
        self.assertEqual(self.page.input_value("#chat-text"), "draft")
        self.switch(A)
        self.assertIn("reply", self.page.inner_text("#chat-log"))
        self.assertTrue(self.page.is_visible("#chat-stats"))
        self.assertTrue(self.page.is_visible("#chat-ctx"))
        self.assertEqual(self.page.input_value("#chat-text"), "draft")
        self.assertEqual(self.send("draft")["messages"], [user("first"), bot("reply"), user("draft")])

    def test_disconnected_pending_turn_waits_for_original_target(self):
        self.exchange()
        self.send("in flight")
        self.page.fill("#chat-text", "draft")
        before = self.snapshot()
        self.switch(dict(phase="error", instance_verified=False))
        self.finish(answer("late"))
        self.assertFalse(self.page.is_visible("#chat-stats"))
        self.assertFalse(self.page.is_visible("#chat-ctx"))
        self.assertEqual(self.page.locator("#chat-log .pending").count(), 1)
        for content in ("first", "reply", "in flight", "late"):
            self.assertNotIn(content, self.page.inner_text("#chat-log"))
        self.assertEqual(self.snapshot()["saved"], before["saved"])
        self.assertEqual(self.page.input_value("#chat-text"), "draft")
        self.switch(A)
        self.assertEqual(self.page.locator("#chat-log .pending").count(), 0)
        self.assertIn("late", self.page.inner_text("#chat-log"))
        self.assertTrue(self.page.is_visible("#chat-stats"))
        self.assertEqual(self.page.input_value("#chat-text"), "draft")
        self.assertEqual(self.send("draft")["messages"],
                         [user("first"), bot("reply"), user("in flight"), bot("late"), user("draft")])

    def test_unconfirmed_identity(self):
        self.switch(dict(A, instance=""))
        self.assertTrue(self.page.is_disabled("#chat-send"))
        self.switch(dict(A, instance="external:8100"))
        self.exchange()
        self.assertEqual(self.send("single")["messages"], [user("single")])
        self.assertNotIn("first", self.snapshot()["saved"] or "")

    def test_narrow_screen_and_locale(self):
        self.page.set_viewport_size({"width": 540, "height": 800})
        self.switch(dict(A, request_model="long-model-" * 12))
        self.exchange()
        for locale, label in (("en", "Start new chat"), ("ja", "対話を新規作成"),
                              ("zh-TW", "新增對話"), ("zh-CN", "新建对话")):
            self.js("value => I18N.setLocale(value)", locale)
            self.assertEqual(self.page.inner_text("#chat-new"), label)
            self.assertTrue(self.js("""() => {
                const card = document.querySelector('.chat-card').getBoundingClientRect();
                return [...document.querySelectorAll('#chat-model, .chat-sessions > :not(:empty), #chat-send')]
                    .every(el => {
                        const rect = el.getBoundingClientRect();
                        return rect.left >= card.left && rect.right <= card.right && rect.height > 0;
                    });
            }"""))


if __name__ == "__main__":
    unittest.main()
