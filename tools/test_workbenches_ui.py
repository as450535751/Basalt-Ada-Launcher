"""Offline Edge UI tests for Agent Workbenches page, overview entry, i18n, themes and compatibility."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"

DEFAULT_ITEMS = [
    {
        "id": "wb-opencode",
        "name": "OpenCode Desktop",
        "path": r"C:\Apps\OpenCode\opencode-desktop.exe",
        "source": "detected",
        "available": True,
    },
    {
        "id": "wb-xss",
        "name": '<img src=x onerror="window.__wbXss=1">IDE',
        "path": r"D:\Tools\<script>alert(1)</script>\code.exe",
        "source": "detected",
        "available": True,
    },
]


class WorkbenchFixture:
    def __init__(self, *, workbenches_local=True, remote=False, auth_fail=False):
        self.workbenches_local = workbenches_local
        self.remote = remote
        self.auth_fail = auth_fail
        self.items = deepcopy(DEFAULT_ITEMS)
        self.default_id = ""
        self.auto_open = False
        self.engine = {
            "running": False,
            "owned": False,
            "online": False,
            "phase": "idle",
            "port": 8080,
            "instance_verified": True,
            "api_url": "",
            "request_model": "",
        }
        self.settings = {
            "port": 8080,
            "alias": "next-launch-model",
            "last_model": "demo.basalt",
            "locale": "zh-CN",
            "theme": "light",
            "max_context": 8192,
            "profile_source": "default",
            "models_dirs": [],
            "window_mode": "webview",
            "window_close_action": "ask",
        }
        self.calls = []
        self.clipboard = []
        self.unexpected = []
        self.pick_cancel = False
        self.pick_counter = 0
        self.fail_action = {}
        self.fail_get = ""
        self.wb_auth_fail = False
        self.state_polls = 0

    def snapshot(self, **extra):
        data = {
            "ok": True,
            "items": deepcopy(self.items),
            "default_id": self.default_id,
            "auto_open": self.auto_open,
        }
        data.update(extra)
        return data

    def route(self, route):
        req = route.request
        target = urlsplit(req.url)
        path = target.path
        if target.hostname != "fixture.invalid":
            self.unexpected.append(f"origin:{target.hostname}")
            return route.abort()

        if not path.startswith("/api/"):
            rel = path.lstrip("/") or "index.html"
            file_path = (WEB / rel).resolve()
            if not file_path.is_relative_to(WEB.resolve()) or not file_path.is_file():
                return route.fulfill(status=404, body="")
            return route.fulfill(path=file_path)

        if path == "/api/state":
            self.state_polls += 1
            if self.auth_fail:
                return route.fulfill(status=401, json={"ok": False, "error": "需要登录"})
            web = {"port": 8799}
            if self.remote:
                web["remote"] = True
            if self.workbenches_local is not None:
                web["workbenches_local"] = self.workbenches_local
            return route.fulfill(json={
                "ok": True,
                "settings": deepcopy(self.settings),
                "engine": deepcopy(self.engine),
                "machine": {"gpus": []},
                "web": web,
                "engine_variant": "ada",
                "model_meta": {},
                "launcher_version": "0.3.11-test",
            })

        if path == "/api/workbenches" or path.startswith("/api/workbenches/"):
            body = req.post_data_json if req.method == "POST" else None
            self.calls.append((req.method, path, body))

            if self.wb_auth_fail:
                return route.fulfill(status=401, json={"ok": False, "error": "需要登录"})

            if path == "/api/workbenches":
                assert req.method == "GET"
                if self.fail_get:
                    return route.fulfill(status=500, json={"ok": False, "error": self.fail_get})
                return route.fulfill(json=self.snapshot())

            assert req.method == "POST"
            action = path.split("/api/workbenches/", 1)[1]
            if action in self.fail_action:
                status, err = self.fail_action.pop(action)
                return route.fulfill(status=status, json={"ok": False, "error": err})

            if action == "scan":
                assert body == {}
                return route.fulfill(json=self.snapshot())

            if action == "pick":
                assert body == {}
                if self.pick_cancel:
                    return route.fulfill(json=self.snapshot(cancelled=True))
                self.pick_counter += 1
                self.items.append({
                    "id": f"wb-custom-{self.pick_counter}",
                    "name": f"PortableTool{self.pick_counter}",
                    "path": rf"E:\Portable\PortableTool{self.pick_counter}.exe",
                    "source": "custom",
                    "available": True,
                })
                return route.fulfill(json=self.snapshot())

            if action == "rename":
                assert set(body.keys()) == {"id", "name"}
                name = body["name"].strip()
                if not name or len(name) > 80:
                    return route.fulfill(status=400, json={"ok": False, "error": "名称需为 1–80 个字符"})
                for it in self.items:
                    if it["id"] == body["id"]:
                        it["name"] = name
                        return route.fulfill(json=self.snapshot())
                return route.fulfill(status=404, json={"ok": False, "error": "工作台不存在"})

            if action == "remove":
                assert set(body.keys()) == {"id"}
                self.items = [it for it in self.items if it["id"] != body["id"]]
                if self.default_id == body["id"]:
                    self.default_id = ""
                    self.auto_open = False
                return route.fulfill(json=self.snapshot())

            if action == "default":
                assert set(body.keys()) == {"id"}
                target_id = body["id"]
                if target_id == "":
                    self.default_id = ""
                    self.auto_open = False
                    return route.fulfill(json=self.snapshot())
                match = next((it for it in self.items if it["id"] == target_id), None)
                if not match or not match["available"]:
                    return route.fulfill(status=400, json={"ok": False, "error": "只能将可用工作台设为默认"})
                if self.default_id != target_id:
                    self.default_id = target_id
                    self.auto_open = False
                return route.fulfill(json=self.snapshot())

            if action == "auto":
                assert set(body.keys()) == {"enabled"} and isinstance(body["enabled"], bool)
                enabled = body["enabled"]
                if enabled:
                    match = next((it for it in self.items if it["id"] == self.default_id), None)
                    if not match or not match["available"]:
                        return route.fulfill(status=400, json={"ok": False, "error": "请先设置可用的默认工作台"})
                self.auto_open = enabled
                return route.fulfill(json=self.snapshot())

            if action == "open":
                assert set(body.keys()) == {"id"}
                match = next((it for it in self.items if it["id"] == body["id"]), None)
                if not match or not match["available"]:
                    return route.fulfill(status=400, json={"ok": False, "error": "目标工作台不可用"})
                return route.fulfill(json=self.snapshot())

            self.unexpected.append(path)
            return route.abort()

        if path == "/api/clipboard":
            body = req.post_data_json or {}
            self.clipboard.append(body.get("text", ""))
            return route.fulfill(json={"ok": True})

        if path == "/api/settings":
            body = req.post_data_json or {}
            self.settings.update(body.get("settings") or {})
            return route.fulfill(json={"ok": True, "settings": deepcopy(self.settings)})

        if path == "/api/models":
            return route.fulfill(json={"ok": True, "models": [], "settings": deepcopy(self.settings)})
        if path == "/api/hw":
            return route.fulfill(json={"ok": True, "gpus": []})
        if path == "/api/net":
            return route.fulfill(json={"ok": True, "ips": []})
        if path == "/api/session":
            return route.fulfill(json={"ok": True, "local": not self.remote, "locale": self.settings["locale"]})
        if path == "/api/hot-models":
            return route.fulfill(json={"ok": True, "items": []})
        if path in ("/api/logs", "/api/engine-stats", "/api/heartbeat", "/api/activity"):
            return route.fulfill(json={"ok": False})

        self.unexpected.append(path)
        return route.abort()


def new_page(browser, fx: WorkbenchFixture):
    page = browser.new_page(locale="zh-CN", service_workers="block", viewport={"width": 1280, "height": 900})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("dialog", lambda dialog: dialog.dismiss())
    page.route("**/*", fx.route)
    page.set_default_timeout(8000)
    return page, errors


def test_hidden_for_legacy_remote_and_unauthorized(browser):
    for label, kwargs in (
        ("legacy", dict(workbenches_local=None, remote=False, auth_fail=False)),
        ("false-flag", dict(workbenches_local=False, remote=False, auth_fail=False)),
        ("remote", dict(workbenches_local=True, remote=True, auth_fail=False)),
        ("unauthorized", dict(workbenches_local=True, remote=False, auth_fail=True)),
    ):
        fx = WorkbenchFixture(**kwargs)
        page, errors = new_page(browser, fx)
        try:
            page.goto("https://fixture.invalid/#workbenches")
            expect(page.locator("#page-overview")).to_be_visible()
            expect(page.locator('.nav-item[data-page="workbenches"]')).to_be_hidden()
            expect(page.locator("#ov-workbench")).to_be_hidden()
            expect(page.locator("#page-workbenches")).to_be_hidden()
            assert not fx.calls, f"{label} sent workbench calls: {fx.calls}"
            assert not errors, f"{label} page errors: {errors}"
            assert not fx.unexpected, f"{label} unexpected calls: {fx.unexpected}"
        finally:
            page.close()
    print("PASS legacy, remote, false-flag, unauthorized direct-hash guard (zero leaks/requests)")


def test_main_workbench_flows(browser):
    fx = WorkbenchFixture(workbenches_local=True, remote=False)
    fx.items = []
    page, errors = new_page(browser, fx)
    try:
        page.goto("https://fixture.invalid/#overview")
        loc = page.locator

        # Nav ordering: strictly between run and chat
        nav_pages = loc(".nav-item").evaluate_all("els => els.map(e => e.dataset.page)")
        assert nav_pages.index("workbenches") == nav_pages.index("run") + 1
        assert nav_pages.index("chat") == nav_pages.index("workbenches") + 1
        expect(loc('.nav-item[data-page="workbenches"]')).to_be_visible()
        expect(loc("#ov-workbench")).to_be_visible()
        expect(loc("#ov-workbench-name")).to_have_text("还没有登记工作台")
        expect(loc("#ov-workbench-open")).to_be_disabled()
        assert [c[:2] for c in fx.calls] == [("GET", "/api/workbenches")]

        # Polling while engine transitions to online/loaded must NOT fetch workbenches or auto-open
        polls_before = fx.state_polls
        fx.engine.update(running=True, owned=True, online=True, phase="loaded",
                         api_url="http://127.0.0.1:8080/v1", request_model="qwen-live")
        page.wait_for_function("() => document.querySelector('#top-state').textContent.includes('已加载')")
        assert fx.state_polls > polls_before
        assert [c[:2] for c in fx.calls] == [("GET", "/api/workbenches")]

        # Enter workbench page -> first visit auto-scans once; starts empty
        loc('.nav-item[data-page="workbenches"]').click()
        expect(loc("#page-workbenches")).to_be_visible()
        expect(loc("#wb-empty")).to_be_visible()
        expect(loc("#wb-auto")).to_be_disabled()
        expect(loc("#wb-auto")).not_to_be_checked()
        expect(loc("#wb-auto-status")).to_contain_text("检测或添加")
        assert [c[:2] for c in fx.calls] == [("GET", "/api/workbenches"), ("POST", "/api/workbenches/scan")]

        # Switching away and back does NOT auto-scan again
        loc('.nav-item[data-page="overview"]').click()
        loc('.nav-item[data-page="workbenches"]').click()
        expect(loc("#page-workbenches")).to_be_visible()
        assert sum(1 for _, p, _ in fx.calls if p == "/api/workbenches/scan") == 1

        # Explicit rescan discovers items (including XSS-like payload)
        fx.items = deepcopy(DEFAULT_ITEMS)
        loc("#wb-scan").click()
        expect(loc("#wb-empty")).to_be_hidden()
        expect(loc('[data-wb-id="wb-opencode"]')).to_be_visible()
        expect(loc('[data-wb-id="wb-xss"]')).to_contain_text('<img src=x onerror="window.__wbXss=1">IDE')
        assert page.evaluate("window.__wbXss === undefined")
        assert sum(1 for _, p, _ in fx.calls if p == "/api/workbenches/scan") == 2
        expect(loc("#wb-status")).to_contain_text("尚未设置默认工作台")
        expect(loc("#wb-auto")).to_be_disabled()
        print("PASS nav placement, overview initial read, first-visit auto-scan, explicit rescan, empty/no-default, XSS safety")

        # Pick cancelled vs pick added
        fx.pick_cancel = True
        loc("#wb-pick").click()
        expect(loc("#toast")).to_contain_text("已取消选择")
        expect(loc(".wb-item")).to_have_count(2)

        fx.pick_cancel = False
        loc("#wb-pick").click()
        expect(loc('[data-wb-id="wb-custom-1"]')).to_be_visible()
        expect(loc('[data-wb-id="wb-custom-1"]')).to_contain_text("手动添加")
        expect(loc("#toast")).to_contain_text("已添加工作台")
        print("PASS pick cancel and add custom workbench")

        # Inline rename: polling must NOT interrupt editing; Escape cancels; empty validation; Enter saves
        custom_row = loc('[data-wb-id="wb-custom-1"]')
        custom_row.locator('[data-wb-action="rename"]').click()
        rename_input = custom_row.locator(".wb-rename-input")
        expect(rename_input).to_be_focused()
        rename_input.fill("Draft In Progress")
        polls_start = fx.state_polls
        fx.engine.update(request_model="qwen-live-2")
        page.wait_for_function("() => document.querySelector('#wb-request-model').textContent === 'qwen-live-2'")
        assert fx.state_polls > polls_start
        expect(rename_input).to_be_focused()
        expect(rename_input).to_have_value("Draft In Progress")

        rename_input.press("Escape")
        expect(custom_row.locator(".wb-rename-input")).to_have_count(0)
        expect(custom_row.locator('[data-wb-action="rename"]')).to_be_focused()

        custom_row.locator('[data-wb-action="rename"]').click()
        rename_input = custom_row.locator(".wb-rename-input")
        rename_input.fill("   ")
        rename_input.press("Enter")
        expect(custom_row.locator(".wb-rename-err")).to_contain_text("1–80")
        rename_calls = [c for c in fx.calls if c[1] == "/api/workbenches/rename"]
        assert not rename_calls

        rename_input.fill("  My Portable IDE  ")
        rename_input.press("Enter")
        expect(custom_row.locator(".wb-item-name")).to_have_text("My Portable IDE")
        assert fx.calls[-1] == ("POST", "/api/workbenches/rename", {"id": "wb-custom-1", "name": "My Portable IDE"})
        print("PASS inline rename unaffected by polling, Escape cancel, validation, Enter save")

        # Set default -> enable auto-open -> switch default resets auto-open -> clear default disables auto-open
        opencode_row = loc('[data-wb-id="wb-opencode"]')
        opencode_row.locator('[data-wb-action="default"]').click()
        expect(opencode_row).to_contain_text("默认")
        expect(loc("#wb-auto")).to_be_enabled()
        expect(loc("#wb-auto")).not_to_be_checked()

        loc("#wb-auto").check()
        expect(loc("#wb-auto")).to_be_checked()
        assert fx.calls[-1] == ("POST", "/api/workbenches/auto", {"enabled": True})

        custom_row.locator('[data-wb-action="default"]').click()
        expect(custom_row).to_contain_text("默认")
        expect(loc("#wb-auto")).not_to_be_checked()
        assert fx.calls[-1] == ("POST", "/api/workbenches/default", {"id": "wb-custom-1"})

        # Overview quick open default + temporary open other (without changing default)
        loc('.nav-item[data-page="overview"]').click()
        expect(loc("#ov-workbench-name")).to_have_text("My Portable IDE")
        expect(loc("#ov-workbench-open")).to_be_enabled()
        loc("#ov-workbench-open").click()
        expect(loc("#toast")).to_contain_text("已向 Windows 发起启动：My Portable IDE")
        assert fx.calls[-1] == ("POST", "/api/workbenches/open", {"id": "wb-custom-1"})

        loc("#ov-workbench-other").select_option("wb-opencode")
        loc("#ov-workbench-other-open").click()
        expect(loc("#toast")).to_contain_text("已向 Windows 发起启动：OpenCode Desktop")
        assert fx.calls[-1] == ("POST", "/api/workbenches/open", {"id": "wb-opencode"})
        assert fx.default_id == "wb-custom-1"
        print("PASS default selection, auto-open toggle/reset, overview default open and temporary open other")

        # Connection card: verified online copy, missing field, unverified instance, offline (no next-launch spoofing)
        loc("#ov-workbench-manage").click()
        expect(loc("#page-workbenches")).to_be_visible()
        expect(loc("#wb-api-url")).to_have_text("http://127.0.0.1:8080/v1")
        expect(loc("#wb-request-model")).to_have_text("qwen-live-2")
        expect(loc("#wb-copy-api")).to_be_enabled()
        expect(loc("#wb-copy-model")).to_be_enabled()
        loc("#wb-copy-api").click()
        loc("#wb-copy-model").click()
        assert fx.clipboard == ["http://127.0.0.1:8080/v1", "qwen-live-2"]

        fx.engine.update(request_model="")
        page.wait_for_function("() => document.querySelector('#wb-request-model').textContent === '—'")
        expect(loc("#wb-copy-api")).to_be_enabled()
        expect(loc("#wb-copy-model")).to_be_disabled()

        fx.engine.update(request_model="qwen-live-2", instance_verified=False)
        page.wait_for_function("() => document.querySelector('#wb-api-url').textContent === '—'")
        expect(loc("#wb-copy-api")).to_be_disabled()
        expect(loc("#wb-copy-model")).to_be_disabled()

        fx.engine.update(running=False, owned=False, online=False, phase="idle",
                         instance_verified=True, api_url="", request_model="")
        page.wait_for_function("() => document.querySelector('#wb-svc-state').textContent.includes('未运行')")
        expect(loc("#wb-api-url")).to_have_text("—")
        expect(loc("#wb-request-model")).to_have_text("—")
        expect(loc("#wb-copy-api")).to_be_disabled()
        expect(loc("#wb-copy-model")).to_be_disabled()
        assert "next-launch-model" not in loc("#page-workbenches").text_content()

        # Still able to open workbench while engine is offline!
        opencode_row.locator('[data-wb-action="open"]').click()
        assert fx.calls[-1] == ("POST", "/api/workbenches/open", {"id": "wb-opencode"})
        print("PASS connection card copy, missing/unverified/offline gating, offline manual launch")

        # Missing program state (default missing + non-default missing)
        for it in fx.items:
            if it["id"] in ("wb-custom-1", "wb-xss"):
                it["available"] = False
        loc("#wb-scan").click()
        expect(custom_row).to_contain_text("程序缺失")
        expect(custom_row.locator('[data-wb-action="open"]')).to_be_disabled()
        expect(custom_row.locator('[data-wb-action="default"]')).to_be_enabled()  # can clear broken default
        expect(loc('[data-wb-id="wb-xss"] [data-wb-action="open"]')).to_be_disabled()
        expect(loc('[data-wb-id="wb-xss"] [data-wb-action="default"]')).to_be_disabled()
        expect(loc("#wb-auto")).to_be_disabled()
        expect(loc("#wb-auto-status")).to_contain_text("程序缺失")

        loc('.nav-item[data-page="overview"]').click()
        expect(loc("#ov-workbench-missing")).to_be_visible()
        expect(loc("#ov-workbench-open")).to_be_disabled()
        expect(loc("#ov-workbench-other-open")).to_be_enabled()

        # Remove default clears default & auto-open
        loc("#ov-workbench-manage").click()
        custom_row.locator('[data-wb-action="remove"]').click()
        expect(loc('[data-wb-id="wb-custom-1"]')).to_have_count(0)
        expect(loc("#wb-default-summary")).to_have_text("未设置默认项")
        expect(loc("#wb-auto")).to_be_disabled()

        # Request error banner + retry recovery
        fx.fail_action["scan"] = (500, "模拟扫描失败")
        loc("#wb-scan").click()
        expect(loc("#wb-error")).to_be_visible()
        expect(loc("#wb-error-text")).to_have_text("模拟扫描失败")
        loc("#wb-error-retry").click()
        expect(loc("#wb-error")).to_be_hidden()

        # Auto-open toggle failure reverts checkbox
        opencode_row.locator('[data-wb-action="default"]').click()
        fx.fail_action["auto"] = (400, "无法开启自动打开")
        loc("#wb-auto").check()
        expect(loc("#wb-error-text")).to_have_text("无法开启自动打开")
        expect(loc("#wb-auto")).not_to_be_checked()
        loc("#wb-error-retry").click()
        expect(loc("#wb-error")).to_be_hidden()
        print("PASS missing app restrictions, remove default, request failure & recovery")

        # Narrow viewport overflow check (420px & 1280px), light/dark theme check, 4-language i18n check
        for width in (420, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            for card_sel in ("#page-workbenches .card",):
                assert loc(card_sel).evaluate_all("els => els.every(el => el.scrollWidth <= el.clientWidth + 1)")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
            loc('.nav-item[data-page="overview"]').click()
            assert loc("#ov-workbench").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            loc("#ov-workbench-manage").click()

        # Themes
        page.set_viewport_size({"width": 1280, "height": 900})
        loc("#q-theme").select_option("light")
        expect(loc("html")).to_have_attribute("data-theme", "light")
        light_bg = loc(".wb-item").first.evaluate("el => getComputedStyle(el).backgroundColor")
        loc("#q-theme").select_option("dark")
        expect(loc("html")).to_have_attribute("data-theme", "dark")
        dark_bg = loc(".wb-item").first.evaluate("el => getComputedStyle(el).backgroundColor")
        assert light_bg != dark_bg

        # Four locales
        expected_nav = {
            "zh-CN": "Agent 工作台",
            "zh-TW": "Agent 工作台",
            "en": "Agent Workbenches",
            "ja": "Agent ワークベンチ",
        }
        expected_open_btn = {
            "zh-CN": "打开默认工作台",
            "zh-TW": "開啟預設工作台",
            "en": "Open default workbench",
            "ja": "既定ワークベンチを開く",
        }
        for locale_code in ("zh-TW", "en", "ja", "zh-CN"):
            loc("#q-locale").select_option(locale_code)
            expect(loc("html")).to_have_attribute("lang", locale_code)
            expect(loc('.nav-item[data-page="workbenches"]')).to_have_text(expected_nav[locale_code])
            loc('.nav-item[data-page="overview"]').click()
            expect(loc("#ov-workbench-open")).to_have_text(expected_open_btn[locale_code])
            loc("#ov-workbench-manage").click()
            if locale_code == "en":
                expect(loc("#wb-pick")).to_have_text("Add app…")
                expect(loc(".wb-conn-card .card-head span").first).to_have_text("Current engine service")
                # Ensure no untranslated Chinese remains in static workbench UI under English
                assert not page.evaluate(
                    r"""() => {
                      const text = document.querySelector("#page-workbenches").innerText + "\n" +
                                   document.querySelector("#ov-workbench").innerText;
                      return /[\u4e00-\u9fff]/.test(text);
                    }"""
                ), "Found untranslated CJK text in English mode"
            elif locale_code == "ja":
                expect(loc("#wb-pick")).to_have_text("アプリを追加…")
            elif locale_code == "zh-TW":
                expect(loc("#wb-pick")).to_have_text("新增程式…")
        print("PASS narrow layout (420/1280), light/dark themes, four languages (zh-CN/zh-TW/en/ja)")

        # Keyboard activation: focus & Space on #wb-auto, Enter on #wb-scan
        loc("#wb-auto").focus()
        expect(loc("#wb-auto")).to_be_focused()
        loc("#wb-auto").press("Space")
        expect(loc("#wb-auto")).to_be_checked()
        expect(loc("#wb-auto")).to_be_enabled()
        loc("#wb-auto").press("Space")
        expect(loc("#wb-auto")).not_to_be_checked()
        expect(loc("#wb-auto")).to_be_enabled()
        scans_before = sum(1 for _, p, _ in fx.calls if p == "/api/workbenches/scan")
        loc("#wb-scan").focus()
        loc("#wb-scan").press("Enter")
        expect(loc("#toast")).to_contain_text("检测完成")
        assert sum(1 for _, p, _ in fx.calls if p == "/api/workbenches/scan") == scans_before + 1
        print("PASS keyboard focus and activation (Space / Enter)")

        # Mid-session transition to remote hides UI and clears leaked list
        fx.remote = True
        expect(loc("#page-workbenches")).to_be_hidden()
        expect(loc('.nav-item[data-page="workbenches"]')).to_be_hidden()
        expect(loc("#ov-workbench")).to_be_hidden()
        expect(loc("#wb-list .wb-item")).to_have_count(0)
        assert not errors, errors
        assert not fx.unexpected, fx.unexpected
        print("PASS mid-session remote transition clears list and hides entries")
    finally:
        page.close()


def test_concurrency_and_stale_response(browser):
    # Test 1: stale initial GET does not overwrite newer first-visit scan
    fx = WorkbenchFixture(workbenches_local=True, remote=False)
    fx.items = [
        {"id": "wb-old", "name": "Stale App", "path": r"C:\Old\old.exe", "source": "detected", "available": True}
    ]
    page, errors = new_page(browser, fx)
    try:
        page.add_init_script("""(() => {
          const origFetch = window.fetch.bind(window);
          window.__holdPath = "api/workbenches";
          window.__releaseHold = null;
          window.__held = false;
          window.fetch = async (input, init) => {
            const url = typeof input === "string" ? input : input.url;
            const resp = await origFetch(input, init);
            if (window.__holdPath && url.endsWith(window.__holdPath)) {
              window.__holdPath = "";
              window.__held = true;
              await new Promise((resolve) => { window.__releaseHold = resolve; });
            }
            return resp;
          };
        })();""")
        page.goto("https://fixture.invalid/#overview")
        page.wait_for_function("() => window.__held === true")
        fx.items = [
            {"id": "wb-fresh", "name": "Fresh App", "path": r"C:\New\fresh.exe", "source": "detected", "available": True}
        ]
        page.locator('.nav-item[data-page="workbenches"]').click()
        expect(page.locator('[data-wb-id="wb-fresh"]')).to_be_visible()
        page.evaluate("() => { window.__releaseHold && window.__releaseHold(); }")
        page.wait_for_timeout(150)
        expect(page.locator('[data-wb-id="wb-fresh"]')).to_be_visible()
        expect(page.locator('[data-wb-id="wb-old"]')).to_have_count(0)

        # Test 2: prevent concurrent double-click on open
        page.evaluate('() => { window.__held = false; window.__releaseHold = null; window.__holdPath = "api/workbenches/open"; }')
        open_btn = page.locator('[data-wb-id="wb-fresh"] [data-wb-action="open"]')
        open_btn.click()
        page.wait_for_function("() => window.__held === true")
        expect(open_btn).to_be_disabled()
        open_btn.click(force=True)
        page.evaluate("() => { window.__releaseHold && window.__releaseHold(); }")
        expect(open_btn).to_be_enabled()
        open_calls = [c for c in fx.calls if c[1] == "/api/workbenches/open"]
        assert len(open_calls) == 1, f"expected 1 open call, got {open_calls}"
        assert not errors, errors
        assert not fx.unexpected, fx.unexpected
        print("PASS stale response suppression and concurrent click guard")
    finally:
        page.close()


def test_direct_hash_local_and_overview_retry(browser):
    # Direct visit to #workbenches when local & authorized auto-scans once without redundant GET
    fx = WorkbenchFixture(workbenches_local=True, remote=False)
    page, errors = new_page(browser, fx)
    try:
        page.goto("https://fixture.invalid/#workbenches")
        expect(page.locator("#page-workbenches")).to_be_visible()
        expect(page.locator('[data-wb-id="wb-opencode"]')).to_be_visible()
        assert [c[:2] for c in fx.calls] == [("POST", "/api/workbenches/scan")]
        assert not errors and not fx.unexpected
    finally:
        page.close()

    # Overview GET failure shows actionable retry button and recovers cleanly
    fx2 = WorkbenchFixture(workbenches_local=True, remote=False)
    fx2.fail_get = "读取列表失败"
    fx2.default_id = "wb-opencode"
    page2, errors2 = new_page(browser, fx2)
    try:
        page2.goto("https://fixture.invalid/#overview")
        expect(page2.locator("#ov-workbench-name")).to_have_text("无法读取工作台")
        expect(page2.locator("#ov-workbench-sub")).to_have_text("读取列表失败")
        expect(page2.locator("#ov-workbench-open")).to_be_disabled()
        expect(page2.locator("#ov-workbench-retry")).to_be_visible()
        fx2.fail_get = ""
        page2.locator("#ov-workbench-retry").click()
        expect(page2.locator("#ov-workbench-name")).to_have_text("OpenCode Desktop")
        expect(page2.locator("#ov-workbench-open")).to_be_enabled()
        expect(page2.locator("#ov-workbench-retry")).to_be_hidden()
        assert not errors2 and not fx2.unexpected
    finally:
        page2.close()
    print("PASS direct #workbenches single scan and overview GET failure/retry recovery")


def main():
    with tempfile.TemporaryDirectory(dir=ROOT.parent) as tmp, patch.dict(
        os.environ, TEMP=tmp, TMP=tmp, TMPDIR=tmp
    ), sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=[
                "--disable-gpu",
                "--disable-webgl",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ],
        )
        try:
            test_hidden_for_legacy_remote_and_unauthorized(browser)
            test_direct_hash_local_and_overview_retry(browser)
            test_main_workbench_flows(browser)
            test_concurrency_and_stale_response(browser)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
