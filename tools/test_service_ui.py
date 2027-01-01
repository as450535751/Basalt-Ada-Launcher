"""Browser regression: python -B tools/test_service_ui.py [--screens DIR].

Requires an existing Playwright installation and Edge. No HTTP server, user
profile or real launcher. The browser is offline and all routes are intercepted.
"""
import argparse
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from test_service import Demo, listeners, row


WEB = Path(__file__).resolve().parents[1] / "web"
ORIGIN = "https://basalt.invalid"


def exercise(browser, screens):
    from playwright.sync_api import expect

    errors, requests, dialogs = [], [], []
    accept = False
    unavailable = False
    with Demo() as demo, browser.new_context(offline=True, locale="zh-CN", service_workers="block",
                                             viewport={"width": 1280, "height": 850}) as context:
        def route(request):
            req = request.request
            url = urlsplit(req.url)
            path = url.path
            if url.netloc != "basalt.invalid":
                errors.append("outside origin")
                return request.abort()
            if not path.startswith("/api/"):
                file = WEB / (path.strip("/") or "index.html")
                if not file.resolve().is_relative_to(WEB) or not file.is_file():
                    errors.append("unknown resource: " + path)
                    return request.abort()
                return request.fulfill(path=file)
            requests.append((path, req.method))
            if path == "/api/state" and unavailable:
                return request.fulfill(status=503, json={"ok": False})
            if path in ("/api/state", "/api/engine-stats", "/api/chat", "/api/detect/test"):
                body = req.post_data_json if req.method == "POST" else None
                code, data = demo.request(path + ("?" + url.query if url.query else ""), body)
                return request.fulfill(status=code, json=data)
            if path == "/api/detect":
                return request.fulfill(json={"ok": True, "items": [], "summary": dict(ok=0, warn=0, fail=0)})
            if path == "/api/session":
                return request.fulfill(json={"ok": True, "locale": demo.settings["locale"]})
            if path == "/api/hw":
                return request.fulfill(json={"ok": True, "gpus": [], "cpu": {}, "memory": {}, "disk": {}})
            if path in ("/api/net", "/api/models", "/api/hot-models", "/api/window", "/api/plan"):
                return request.fulfill(json={"ok": False} if path == "/api/plan" else {"ok": True})
            errors.append("unexpected API: " + path)
            return request.abort()

        def handle_dialog(dialog):
            dialogs.append(dialog.message)
            dialog.accept() if accept else dialog.dismiss()

        context.route("**/*", route)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", handle_dialog)
        page.set_default_timeout(5000)
        page.add_init_script("window.setInterval = () => 0")
        loc = page.locator

        def go(name):
            loc(f'.nav-item[data-page="{name}"]').click()
            expect(loc("#page-" + name)).to_be_visible()

        def refresh():
            with page.expect_response(lambda res: urlsplit(res.url).path == "/api/state"):
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

        def capture(name):
            if screens:
                page.screenshot(path=screens / f"{name}.png")

        page.goto(ORIGIN + "/")
        expect(loc("#ov-target")).to_have_value("Alpha")
        expect(loc("#top-engine")).to_contain_text("本地 Basalt-Ada v0.11.0-ada.2")
        expect(loc("#top-service")).to_have_text("服务 v0.12.0")
        expect(loc("#ov-local-engine")).to_contain_text("0.11.0-ada.2")
        expect(loc("#ov-engine-ver")).to_have_text("v0.12.0")
        expect(loc("#ov-branch")).to_have_text("服务分支未确认")
        expect(loc("#ov-residents")).to_contain_text("Alpha / Demo/Beta +")
        expect(loc("#ov-capabilities")).to_contain_text("视觉可用")
        for button in ("#ov-start", "#ov-stop", "#ov-restart"):
            expect(loc(button)).to_be_disabled()
        assert not demo.posts
        print("PASS local/service versions, ownership and initial capabilities")

        for locale, local, online, branch in (
            ("en", "Local", "Service", "Service variant unknown"),
            ("ja", "ローカル", "サービス", "サービスのブランチは未確認です"),
            ("zh-TW", "本機", "服務", "服務分支未確認"),
            ("zh-CN", "本地", "服务", "服务分支未确认"),
        ):
            page.evaluate("locale => window.I18N.setLocale(locale, {persist: false})", locale)
            refresh()
            expect(loc("#top-engine")).to_have_text(local + " Basalt-Ada v0.11.0-ada.2")
            expect(loc("#top-service")).to_have_text(online + " v0.12.0")
            expect(loc("#ov-branch")).to_have_text(branch)
            expect(loc("#ov-target")).to_have_value("Alpha")
            page.set_viewport_size(dict(width=390, height=850))
            for selector in (".topbar", "#top-engine", "#top-service"):
                assert loc(selector).evaluate("el => el.scrollWidth <= el.clientWidth + 1"), (locale, selector)
            page.set_viewport_size(dict(width=1280, height=850))
        assert not demo.posts
        print("PASS independent version labels and unknown variant in 4 locales")

        name = "Demo/Beta +"
        loc("#ov-target").select_option(name)
        expect(loc("#ov-model")).to_have_text(name)
        expect(loc("#ov-engine-meta")).to_contain_text("Alpha")
        expect(loc("#ov-capabilities")).to_contain_text("KV int8")
        expect(loc("#ov-capabilities")).to_contain_text("KV 默认 nvfp4")
        expect(loc("#ov-capabilities")).to_contain_text("不支持图像输入")
        expect(loc("#ov-capabilities")).not_to_contain_text("视觉可用")
        expect(loc("#ov-dec")).to_have_text("—")
        assert not demo.posts
        capture("resident")
        for width in (1280, 960, 720, 390):
            page.set_viewport_size(dict(width=width, height=850))
            for selector in (".topbar", "#top-engine", "#top-service", "#ov-target", "#ov-capabilities"):
                assert loc(selector).evaluate("el => el.scrollWidth <= el.clientWidth + 1"), (width, selector)
        capture("mobile")
        page.set_viewport_size(dict(width=1280, height=850))
        print("PASS exact model query, no first-model metrics, 4 viewport widths")

        unavailable = True
        refresh()
        expect(loc("#top-service")).to_be_hidden()
        expect(loc("#dt-test")).to_be_disabled()
        unavailable = False
        refresh()
        expect(loc("#ov-target")).to_have_value(name)
        removed = demo.rows.pop()
        refresh()
        expect(loc("#ov-model")).to_have_text("模型已移除")
        expect(loc("#ov-capabilities")).to_be_empty()
        expect(loc("#dt-test")).to_be_disabled()
        demo.rows.append(removed)
        refresh()
        expect(loc("#ov-target")).to_have_value(name)
        expect(loc("#ov-model")).to_have_text(name)
        assert not demo.posts
        print("PASS a failed poll and a missing target never redirect the selection")

        go("run")
        expect(loc("#run-target")).to_have_value(name)
        expect(loc("#run-next")).to_have_text("Alpha")
        expect(loc("#run-current")).to_contain_text("Alpha")
        expect(loc("#run-model-name")).to_have_text(name)
        for button in ("#run-start", "#run-stop", "#run-restart"):
            expect(loc(button)).to_be_disabled()
        go("monitor")
        expect(loc("#ens-state")).to_contain_text(name)
        go("chat")
        assert demo.stats == [name], demo.stats
        expect(loc("#chat-target")).to_have_value(name)
        efforts = loc("#chat-effort option").evaluate_all("els => els.map(el => el.value)")
        assert efforts == ["", "low", "max"], efforts
        loc("#chat-effort").select_option("max")
        demo.health.update(status="loading", loading=True, loaded=False)
        demo.rows[0] = row("Alpha", "loading")
        refresh()
        expect(loc("#chat-target option").first).to_be_disabled()
        expect(loc("#chat-send")).to_be_enabled()
        expect(loc("#chat-effort")).to_have_value("max")
        capture("choice")
        print("PASS run/monitor/chat follow the target while another model loads")

        loc("#chat-text").fill("Demo")
        loc("#chat-send").click()
        assert not demo.posts and len(dialogs) == 1 and name in dialogs[0] and "Alpha" in dialogs[0]
        expect(loc("#chat-text")).to_have_value("Demo")
        accept = True
        loc("#chat-send").click()
        expect(loc("#chat-log")).to_contain_text("Demo reply")
        assert len(demo.posts) == 1 and demo.posts[0]["model"] == name
        assert demo.posts[0]["reasoning_effort"] == "max"
        go("settings")
        expect(loc("#dt-target")).to_have_value(name)
        loc("#dt-test").click()
        expect(loc("#dt-test-body")).to_contain_text("Demo reply")
        assert len(demo.posts) == 2 and demo.posts[1]["model"] == name
        assert "reasoning_effort" not in demo.posts[1]
        print("PASS cancel preserves draft, confirm sends exact ID and effort, self-test uses same model")

        demo.status.update(external_sleep=True, asleep=True, auto_load=False)
        refresh()
        expect(loc("#dt-test")).to_be_disabled()
        expect(loc("#dt-test-body")).to_be_hidden()
        go("chat")
        expect(loc("#chat-hint")).to_contain_text("不会自动唤醒")
        expect(loc("#chat-send")).to_be_disabled()
        loc("#chat-text").fill("Held")
        loc("#chat-text").press("Enter")
        expect(loc("#chat-text")).to_have_value("Held")
        go("overview")
        expect(loc("#ov-model")).to_have_text("显式休眠")
        expect(loc("#top-state")).to_have_text("显式休眠")
        expect(loc("#side-status-main")).to_have_text("显式休眠")
        capture("held")
        assert len(demo.posts) == 2
        print("PASS external sleep blocks buttons and keyboard submission")

        demo.status.update(external_sleep=False, paused=True)
        refresh()
        expect(loc("#ov-model")).to_have_text("服务已暂停")
        expect(loc("#ov-target")).to_be_disabled()
        go("run")
        expect(loc("#run-service-state")).to_have_text("服务已暂停")
        go("overview")
        assert len(demo.posts) == 2
        print("PASS paused service stays distinct from explicit sleep")

        demo.listener = listeners.Listener(8111, listeners.LOCAL, 101, 11.0)
        demo.health = dict(service="basalt", status="ok", model="Gamma", loaded=False)
        demo.status = dict(engine="0.14.0-ada.1", model="Gamma", loaded=False, auto_load=True)
        demo.rows = [row("Gamma", "unloaded")]
        refresh()
        expect(loc("#ov-target")).to_have_value("Gamma")
        expect(loc("#ov-model")).to_have_text("未加载")
        expect(loc("#ov-capabilities")).to_have_text("视觉未确认")
        expect(loc("#top-service")).to_contain_text("0.14.0-ada.1")
        expect(loc("#ov-branch")).to_be_empty()
        go("chat")
        expect(loc("#chat-effort option")).to_have_count(5)
        accept = False
        loc("#chat-text").fill("Cold")
        loc("#chat-send").click()
        assert len(demo.posts) == 2 and "加载" in dialogs[-1]
        expect(loc("#chat-text")).to_have_value("Cold")
        accept = True
        loc("#chat-send").click()
        expect(loc("#chat-send")).to_be_enabled()
        assert len(demo.posts) == 3 and demo.posts[-1]["model"] == "Gamma"
        print("PASS same-port restart clears selection; idle consent and legacy fallbacks")

        demo.rows = [row("Gamma", "failed")]
        refresh()
        expect(loc("#chat-send")).to_be_disabled()
        expect(loc("#chat-hint")).to_contain_text("失败")
        demo.health["status"] = "loading"
        demo.rows = [row("Gamma", "loading")]
        refresh()
        expect(loc("#chat-hint")).to_contain_text("等待模型加载")
        demo.status = {}
        demo.local["source"] = "unknown"
        demo.health.update(loaded=True, status="ok")
        demo.rows = [row("Gamma", reasoning={"supported_efforts": []})]
        refresh()
        expect(loc("#chat-effort")).to_be_disabled()
        expect(loc("#top-service")).to_have_text("服务 版本未知")
        expect(loc("#run-gpu-note")).to_contain_text("未确认")
        demo.health["service"] = "other"
        refresh()
        expect(loc("#top-service")).to_be_hidden()
        expect(loc("#chat-send")).to_be_disabled()
        assert len(demo.posts) == 3
        assert not errors, errors
        print("PASS failed/loading/unverified/offline states; no page errors or unexpected routes")
        print("PASS simulated requests:", json.dumps(dict(chat=requests.count(("/api/chat", "POST")),
                                                         test=requests.count(("/api/detect/test", "POST")))))


def main():
    from playwright.sync_api import sync_playwright
    parser = argparse.ArgumentParser()
    parser.add_argument("--screens", type=Path)
    args = parser.parse_args()
    if args.screens:
        args.screens.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WEB.parent.parent) as temp:
        os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True, args=[
                "--disable-gpu", "--disable-sync", "--disable-component-update", "--disable-background-networking",
                "--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
            try:
                print("Offline Edge", browser.version)
                exercise(browser, args.screens)
            finally:
                browser.close()


if __name__ == "__main__":
    main()
