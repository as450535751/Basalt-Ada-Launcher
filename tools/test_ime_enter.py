"""Offline chat input tests: python -B tools/test_ime_enter.py -v (Playwright + Edge)."""
import os
import sys
import tempfile
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from test_chat import FIXTURE, WEB, user


class ImeEnter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        driver = cls.enterClassContext(sync_playwright())
        cls.browser = driver.chromium.launch(
            channel="msedge" if sys.platform == "win32" else None, headless=True,
            args=["--disable-gpu", "--disable-background-networking", "--disable-component-update",
                  "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        cls.addClassCleanup(cls.browser.close)
        print("Offline Chromium", cls.browser.version, flush=True)

    def setUp(self):
        self.page = self.browser.new_page(locale="zh-CN", offline=True, service_workers="block")
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(4000)
        self.errors = []
        self.page.on("pageerror", lambda exc: self.errors.append(exc.name))
        self.page.route("**/*", self.asset)
        self.page.add_init_script(FIXTURE)
        self.page.goto("https://chat.test/#chat")
        self.text = self.page.locator("#chat-text")
        self.send = self.page.locator("#chat-send")
        self.text.fill("草稿")
        self.assertTrue(self.send.is_enabled())

    def asset(self, route):
        url = urlsplit(route.request.url)
        path = (WEB / (url.path.lstrip("/") or "index.html")).resolve()
        if url.netloc == "chat.test" and path.is_relative_to(WEB) and path.is_file():
            return route.fulfill(path=path)
        self.errors.append("unexpected request")
        route.abort()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def composition(self, event, data=""):
        self.text.evaluate("""(el, [type, data]) =>
            el.dispatchEvent(new CompositionEvent(type, {bubbles: true, data}))""", [event, data])

    def check_ime_enter(self, **options):
        # Cover event flags/order that vary by browser, without cancelling the IME's default action.
        result = self.text.evaluate("""(el, options) => {
            const start = el.selectionStart, end = el.selectionEnd, draft = el.value;
            const ev = new KeyboardEvent("keydown", {
                key: "Enter", code: "Enter", keyCode: 13, bubbles: true, cancelable: true, ...options
            });
            el.dispatchEvent(ev);
            return {isComposing: ev.isComposing, keyCode: ev.keyCode, calls: fixture.calls.length,
                    draftSent: fixture.calls.some(c => c.body.messages.at(-1).content === draft),
                    prevented: ev.defaultPrevented, preserved: el.value === draft,
                    intact: document.activeElement === el && el.selectionStart === start && el.selectionEnd === end};
        }""", options)
        self.assertEqual(result["isComposing"], options.get("isComposing", False))
        self.assertEqual(result["keyCode"], options.get("keyCode", 13))
        self.assertEqual(result["calls"], 0, result)
        self.assertFalse(result["prevented"], result)
        self.assertTrue(result["preserved"] and result["intact"], result)
        self.assertTrue(self.send.is_enabled())
        self.assertEqual(self.page.locator("#chat-log .msg").count(), 0)

    def check_sent(self, text="草稿"):
        self.assertEqual(self.page.evaluate("fixture.calls.map(c => c.body.messages)"), [[user(text)]])
        self.assertEqual(self.text.input_value(), "")

    def test_is_composing_without_start(self):
        self.check_ime_enter(isComposing=True)
        self.text.press("Enter")
        self.check_sent()

    def test_229_without_composition_events(self):
        self.check_ime_enter(keyCode=229)
        self.text.press("Enter")
        self.check_sent()

    def test_missing_flag_between_start_and_end(self):
        self.composition("compositionstart")
        self.check_ime_enter()
        self.composition("compositionend", "稿")
        self.text.press("Enter")
        self.check_sent()

    def test_229_after_early_end(self):
        self.composition("compositionstart")
        self.composition("compositionend", "稿")
        self.check_ime_enter(keyCode=229)
        self.text.press("Enter")
        self.check_sent()

    def test_commit_does_not_swallow_immediate_enter(self):
        # A pointer/space commit need not be followed by a keyup. No delay or extra Enter.
        prevented = self.text.evaluate("""el => {
            el.dispatchEvent(new CompositionEvent("compositionstart"));
            el.dispatchEvent(new CompositionEvent("compositionend", {data: "稿"}));
            const ev = new KeyboardEvent("keydown", {key: "Enter", keyCode: 13, cancelable: true});
            el.dispatchEvent(ev);
            return ev.defaultPrevented;
        }""")
        self.assertTrue(prevented)
        self.check_sent()

    def test_blur_without_end(self):
        self.composition("compositionstart")
        self.send.focus()
        self.text.press("Enter")
        self.check_sent()

    def test_already_handled_enter(self):
        self.text.evaluate("""el => el.addEventListener("keydown", ev => ev.preventDefault(),
                                                       {capture: true, once: true})""")
        self.text.press("Enter")
        self.assertEqual(self.page.evaluate("fixture.calls.length"), 0)
        self.assertEqual(self.text.input_value(), "草稿")
        self.text.press("Enter")
        self.check_sent()

    def test_held_confirmation_does_not_send_committed_text(self):
        self.composition("compositionstart")
        self.text.dispatch_event("keydown", dict(key="Process", keyCode=229, isComposing=True))
        self.composition("compositionend", "稿")
        self.text.dispatch_event("keydown", dict(key="Enter", keyCode=13, repeat=True))
        self.assertEqual(self.page.evaluate("fixture.calls.length"), 0)
        self.text.dispatch_event("keyup", dict(key="Enter", keyCode=13))
        self.text.press("Enter")
        self.check_sent()

    def test_plain_enter_sends_once(self):
        self.text.press("Enter")
        self.check_sent()
        self.assertEqual(self.page.locator("#chat-log .msg.user").count(), 1)
        self.assertTrue(self.send.is_disabled())

    def test_shift_enter_and_send_button(self):
        self.text.press("Shift+Enter")
        self.assertEqual(self.text.input_value(), "草稿\n")
        self.assertEqual(self.page.evaluate("fixture.calls.length"), 0)
        self.page.keyboard.insert_text("第二行")
        self.send.click()
        self.check_sent("草稿\n第二行")

    def test_browser_composition_in_middle_of_draft(self):
        # Exercise Chromium's composition buffer and send a real keydown through the browser.
        self.text.evaluate("""el => {
            el.setSelectionRange(1, 1);
            window.imeEvents = [];
            el.addEventListener("compositionstart", () => imeEvents.push("start"));
            el.addEventListener("keydown", ev => imeEvents.push(
                ["keydown", ev.isTrusted, ev.isComposing, ev.defaultPrevented]));
            el.addEventListener("compositionend", ev => imeEvents.push(["end", ev.data]));
        }""")
        cdp = self.page.context.new_cdp_session(self.page)
        self.addCleanup(cdp.detach)
        cdp.send("Input.imeSetComposition", dict(text="ni", selectionStart=2, selectionEnd=2))
        self.assertEqual(self.text.input_value(), "草ni稿")
        enter = dict(key="Enter", code="Enter", windowsVirtualKeyCode=13)
        cdp.send("Input.dispatchKeyEvent", dict(enter, type="rawKeyDown"))
        self.assertEqual(self.page.evaluate("fixture.calls.length"), 0, self.page.evaluate("imeEvents"))
        self.assertEqual(self.text.input_value(), "草ni稿")
        cdp.send("Input.insertText", dict(text="拟"))
        cdp.send("Input.dispatchKeyEvent", dict(enter, type="keyUp"))
        self.assertEqual(self.page.evaluate("imeEvents"), [
            "start", ["keydown", True, True, False], ["end", "拟"]])
        self.assertEqual(self.text.input_value(), "草拟稿")
        self.assertEqual(self.text.evaluate("el => [el.selectionStart, el.selectionEnd]"), [2, 2])
        self.assertEqual(self.page.evaluate("fixture.calls.length"), 0)
        self.text.press("Enter")
        self.check_sent("草拟稿")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=WEB.parent.parent) as temp:
        os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp)
        unittest.main()
