"""Offline page tests. Requires Playwright and an installed Edge, no launcher/server."""
import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_metrics import ROW, TIMING, USAGE, chat_result, snapshot, telemetry
from launcher.timings import request_timings


WEB = Path(__file__).resolve().parents[1] / "web"
ORIGIN = "http://fixture.invalid/"


class MetricsPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(channel="msedge", headless=True,
                                            args=["--disable-gpu", "--disable-background-networking"])
        cls.addClassCleanup(cls.browser.close)
        print("Edge", cls.browser.version)

    def setUp(self):
        self.state = dict(online=True, running=True, external=True, phase="external", port=8080,
                          model="A", request_model="A", instance="demo", loaded=True, loading=False,
                          live=dict(model="A", last=request_timings(TIMING, origin="last_timings"),
                                    context={"max_positions": 4096}))
        self.stats = snapshot(dict(ROW, first_token_s=.75), state="generating", tok_s=42.2,
                              slots={"active": 2, "queue_depth": 1}, totals=dict(requests=12, written=240))
        self.reply = {}
        self.errors = []
        self.context = self.browser.new_context(locale="zh-CN", service_workers="block",
                                                viewport={"width": 1220, "height": 900})
        self.addCleanup(self.context.close)
        self.context.route("**/*", self.route)
        self.page = self.context.new_page()
        self.page.set_default_timeout(4000)
        self.page.on("pageerror", lambda e: self.errors.append(e.name))
        # Drive production polls explicitly; do not depend on machine speed or background timers.
        self.page.add_init_script("window.setInterval = () => 0;")
        self.page.goto(ORIGIN)
        self.page.wait_for_function("window.inspectMetrics?.ready()")

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def route(self, route):
        url = route.request.url
        path = urlsplit(url).path.lstrip("/") or "index.html"
        if not url.startswith(ORIGIN) or ".." in path:
            self.errors.append("unexpected destination")
            return route.abort()
        if path == "api/state":
            return route.fulfill(json=dict(ok=True, engine=self.state, settings=dict(locale="zh-CN", port=8080)))
        if path == "api/engine-stats":
            result = {k: self.state[k] for k in ("model", "loaded", "port", "instance")}
            result.update(self.stats)
            return route.fulfill(json=dict(ok=True, **result))
        if path == "api/chat":
            return route.fulfill(json=self.reply)
        if path in ("api/net", "api/hw", "api/models", "api/hot-models", "api/session"):
            return route.fulfill(json={"ok": True, "locale": "zh-CN"})
        if path == "app.js":
            # Test-only hooks in the in-memory copy; the shipped script exposes no state.
            js = (WEB / path).read_text("utf-8")
            before, end = js.rsplit("})();", 1)
            hooks = """window.inspectMetrics = { loadMonitor, poll, samples: ensHistory,
                view: metricsView, ready: () => !!store.hw && !!store.engine };"""
            return route.fulfill(body=before + hooks + "})();" + end, content_type="application/javascript")
        if (WEB / path).is_file() and (WEB / path).resolve().is_relative_to(WEB):
            return route.fulfill(path=WEB / path)
        self.errors.append("unexpected path")
        return route.abort()

    def go(self, page):
        self.page.locator(f'.nav-item[data-page="{page}"]').click()
        if page == "monitor":
            expect(self.page.locator("#ens-decode")).to_have_text("42.2 tok/s")

    def send(self, timing, **fields):
        self.reply = chat_result(dict(timings=timing, usage=USAGE,
                                      choices=[{"message": {"content": "demo"}}], **fields), elapsed=2.3)
        before = self.page.locator(".msg-meta").count()
        self.page.locator("#chat-text").fill("test")
        self.page.locator("#chat-send").click()
        expect(self.page.locator(".msg-meta")).to_have_count(before + 1)
        expect(self.page.locator("#chat-send")).to_be_enabled()

    def assert_stats(self, group, **fields):
        for field, text in fields.items():
            selector = f"#{group}-{field.replace('_', '-')}"
            self.assertEqual(self.page.locator(selector).text_content(), text, selector)

    def picture(self, selector, name):
        element = self.page.locator(selector)
        self.assertTrue(element.is_visible())
        self.assertTrue(element.evaluate("""card => Array.from(card.querySelectorAll('.cs b, .msg-meta'))
            .every(el => el.scrollWidth <= el.clientWidth + 1)"""))
        folder = os.environ.get("METRICS_EVIDENCE")
        if folder:
            element.screenshot(path=Path(folder) / f"{name}.png", animations="disabled")

    def test_decode_curve_and_last_request(self):
        self.go("monitor")
        self.assert_stats("ens", last_decode="99.9 tok/s", prefill="500 tok/s", prefill_ms="200 ms",
                          prefix="90%", expert="25%", ttft="750 ms", draft="0% (0/10)",
                          slots="2 / 1", counts="100 / 900", requests="12", tokens="240")
        self.assertIn("requests[0].first_token_s", self.page.locator("#ens-clock").text_content())
        card = "#page-monitor .card:has(#ens-decode)"
        self.picture(card, "monitor")
        for phase in ("idle", "idle", "reading", "queued"):
            self.stats = snapshot(ROW, state=phase, tok_s=99.9, slots=dict(active=0, queue_depth=1))
            self.page.evaluate("inspectMetrics.loadMonitor()")
            self.assert_stats("ens", decode="—", last_decode="99.9 tok/s", ttft="未提供", slots="0 / 1")
            self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [42.2])
        self.page.set_viewport_size({"width": 540, "height": 900})
        self.picture(card, "idle-narrow")
        self.stats = snapshot(dict(ROW, reused=0, hit_rate=0), state="generating", tok_s=42.2)
        self.page.evaluate("inspectMetrics.loadMonitor()")
        self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [42.2, 42.2])
        self.assert_stats("ens", prefix="0%", expert="0%", prefill="5000 tok/s")
        self.stats = snapshot(dict(ROW, reused=1000), state="reading", tok_s=99.9)
        self.page.evaluate("inspectMetrics.loadMonitor()")
        self.assert_stats("ens", prefix="100%", prefill="—", counts="0 / 1000")
        self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [42.2, 42.2])

    def test_changed_target_and_late_poll(self):
        self.go("monitor")
        self.page.evaluate("""() => {
            const original = window.fetch;
            window.fetch = (url, ...args) => {
                if (url !== 'api/engine-stats') return original(url, ...args);
                window.fetch = original;
                return new Promise(resolve => { window.deliver = resolve; });
            };
            window.late = inspectMetrics.loadMonitor();
        }""")
        self.state.update(model="B", request_model="B", live=dict(model="B"))
        self.page.evaluate("inspectMetrics.poll()")
        self.page.evaluate("""async () => {
            deliver(Response.json({ok:true, model:'A', loaded:true, port:8080, instance:'demo',
                                    metrics:{decode_tps:99.9}}));
            await window.late;
        }""")
        self.assert_stats("ens", decode="—", last_decode="—", prefix="—", expert="—", prefill_ms="—")
        self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [])
        for other in (dict(instance="other"), dict(port=8081), dict(model="A"), dict(status={"model": "A"})):
            self.stats = dict(status=dict(model="B"), metrics=dict(decode_tps=88))
            self.stats.update(other)
            self.page.evaluate("inspectMetrics.loadMonitor()")
            self.assert_stats("ens", decode="—")
            self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [])
        self.stats = {}
        self.page.evaluate("inspectMetrics.loadMonitor()")
        self.assert_stats("ens", decode="—", prefix="—", requests="—", tokens="—")

    def test_overview_and_chat_clocks(self):
        self.assert_stats("ov", dec="100", pre="500", pre_foot="预填充 200 ms · 新处理 100", acc="0", clock="")
        self.state["live"]["last"] = request_timings(dict(TIMING, first_token_s=.75), origin="last_timings")
        self.page.evaluate("inspectMetrics.poll()")
        self.assert_stats("ov", pre_foot="预填充 200 ms · 新处理 100", clock="首 token（引擎） 750 ms")
        self.picture("#page-overview .grid3:has(#ov-pre)", "overview")
        self.state["live"]["model"] = "B"
        self.page.evaluate("inspectMetrics.poll()")
        self.assert_stats("ov", dec="—", pre="—", pre_foot="—", acc="—", clock="")
        self.state["live"]["model"] = "A"
        self.page.evaluate("inspectMetrics.poll()")
        self.go("chat")
        expect(self.page.locator("#chat-stats")).to_be_hidden()
        self.send(TIMING, first_token_s=.75)
        self.assert_stats("cs", ttft="750 ms", prefill_ms="200 ms", prefill="500 tok/s", decode="100 tok/s",
                          prefix="90%", draft="0% (0/10)", tokens="8")
        meta = self.page.locator(".msg-meta").last.text_content()
        for part in ("首 token（引擎） 750 ms", "response.first_token_s", "预填充耗时 200 ms",
                     "输入 1000", "新处理 100", "总耗时 2.3 s"):
            self.assertIn(part, meta)
        self.assertIn("1,008", self.page.locator("#chat-ctx").text_content())
        self.assertIn("引擎记录的请求起点", self.page.locator("#cs-clock").text_content())
        self.send(dict(prompt_ms=200))
        self.assert_stats("cs", ttft="未提供", prefill_ms="200 ms", prefill="—", prefix="—")
        self.assertFalse(self.page.locator("#cs-clock").is_visible())
        self.send(dict(TIMING, prompt_n=0, cache_n=1000))
        self.assert_stats("cs", ttft="未提供", prefill="—", prefix="100%")
        self.assertIn("新处理 0", self.page.locator(".msg-meta").last.text_content())
        self.assertNotIn("首字", self.page.locator("#page-chat").inner_text())
        self.picture(".chat-card", "chat")
        self.page.set_viewport_size({"width": 540, "height": 900})
        self.picture(".chat-card", "chat-narrow")
        self.page.locator("#chat-clear").click()
        expect(self.page.locator("#chat-stats")).to_be_hidden()

    def test_legacy_reply_and_prometheus(self):
        # Exercise only the view. Session isolation may intentionally reject unowned history.
        self.go("chat")
        label = self.page.evaluate("""() => {
            const view = inspectMetrics.view;
            view.chatStats({raw_timings:{prompt_ms:200,prompt_n:0},
                timings:{ttft_ms:200,prompt_tps:5000,decode_tps:50}});
            return view.displayMeta('首字 200 ms · 解码 50 tok/s · 预填充 5000 tok/s');
        }""")
        self.assert_stats("cs", ttft="未提供", prefill_ms="200 ms", prefill="—", decode="50 tok/s")
        self.assertEqual(label, "预填充耗时 200 ms · 解码 50 tok/s")
        self.go("monitor")
        self.stats = dict(metrics=dict(state="idle", decode_tps=99.9))
        self.page.evaluate("inspectMetrics.loadMonitor()")
        self.assert_stats("ens", decode="—")
        self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [42.2])
        self.stats = dict(metrics=dict(state="reading", decode_tps=99.9, last_decode_tps=99.9))
        self.page.evaluate("inspectMetrics.loadMonitor()")
        self.assert_stats("ens", decode="—", last_decode="99.9 tok/s")
        self.assertEqual(self.page.evaluate("inspectMetrics.samples"), [42.2])
        self.stats = telemetry._model_metrics(
            "basalt_requests_running 0\nbasalt_prefix_cache_hit_tokens_total 0\n"
            "basalt_prefix_cache_query_tokens_total 400\nbasalt_generated_tokens_total 0",
            "A", {}, self.state["live"])
        self.page.evaluate("inspectMetrics.loadMonitor()")
        self.assert_stats("ens", decode="—", last_decode="100 tok/s", prefix="—", tokens="0", draft="0% (0/10)")
        self.assertIn("累计前缀复用 0%", self.page.locator("#ens-foot").text_content())

    def test_localized_monitor(self):
        self.go("monitor")
        for locale, label in (("en", "Expert cache hit rate"), ("ja", "エキスパートキャッシュ命中率"),
                              ("zh-TW", "專家快取命中"), ("zh-CN", "专家缓存命中")):
            self.page.evaluate("locale => window.I18N.setLocale(locale)", locale)
            self.page.evaluate("inspectMetrics.loadMonitor()")
            self.assertEqual(self.page.locator("#ens-expert").locator("../span").text_content(), label)
            self.assert_stats("ens", prefix="90%", expert="25%", prefill="500 tok/s", ttft="750 ms")


if __name__ == "__main__":
    unittest.main()
