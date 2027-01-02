"""Offline Edge test of runtime preparation, polling and version-specific diagnostics."""
from __future__ import annotations

import os
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from test_gpu_ui import Fixture
from launcher import engine_runtime as rt


class RuntimePage(Fixture):
    def __init__(self):
        super().__init__()
        self.local = True
        self.old = dict(path="engines/ada.3", name="ada.3", valid=True, version="0.12.0-ada.3", active=True,
                        source="ada", runtime="ready", size_mb=500)
        self.new = dict(path="engines/ada.4", name="ada.4", valid=True, version="0.12.0-ada.4", active=False,
                        source="ada", runtime="incomplete", runtime_error=rt.PARTIAL, size_mb=200)
        self.settings["engine_dir"] = self.old["path"]
        self.download = dict(running=True, phase="runtime", version=self.new["version"], message="正在运行引擎自检")
        self.repairs = []
        self.job = ""
        self.running = True
        self.failed = False
        self.checks = 0

    def route(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.invalid":
            return super().route(route)
        result = {"ok": True}
        if url.path == "/api/engines":
            result.update(engines=[self.new, self.old], runtime_local=self.local, download=self.download,
                          active=self.old if self.old["active"] else self.new)
        elif url.path == "/api/engines/download/status":
            self.checks += 1
            result.update(download=self.download)
        elif url.path == "/api/engines/activate":
            assert req.post_data_json["path"] == self.new["path"]
            self.settings["engine_dir"] = self.new["path"]
            self.new["active"], self.old["active"] = True, False
            result.update(message="已切换")
        elif url.path == "/api/fix/run":
            self.repairs.append(req.post_data_json)
            self.job = str(len(self.repairs))
            result.update(job=self.job)
        elif url.path == "/api/fix/status":
            result.update(target="runtime", job=self.job, progress=45, status="按引擎锁文件准备 Python 依赖",
                          running=self.running, phase="start" if self.running else "error" if self.failed else "done",
                          error=rt.INVALID_LOCK if self.failed else "")
            if not self.running:
                self.new.update(runtime="incomplete" if self.failed else "ready", runtime_error=result["error"])
                if not self.failed:
                    self.download.update(running=False, phase="done", message="运行环境已就绪", error="")
        else:
            return super().route(route)
        return route.fulfill(json=result)


def verify(page, fx):
    errors = []
    page.on("pageerror", lambda exc: errors.append(type(exc).__name__))
    page.on("dialog", lambda dialog: dialog.dismiss())
    page.route("**/*", fx.route)
    page.set_default_timeout(8000)
    page.goto("https://fixture.invalid/#engines")
    loc = page.locator
    button, status = loc("#eng-runtime"), loc("#eng-runtime-status")
    expect(loc("#eng-dl-text")).to_have_text("正在运行引擎自检")
    expect(loc("#eng-cancel")).to_be_hidden()
    fx.download.update(running=False, phase="incomplete", error=rt.PARTIAL)
    expect(loc("#eng-dl-text")).to_contain_text(rt.PARTIAL)
    assert fx.checks > 0
    expect(loc("#eng-body tr").first).to_contain_text(rt.PARTIAL)
    expect(status).to_have_text("运行环境已就绪")
    loc('[data-act="activate"]').click()
    expect(loc("#eng-cur-name")).to_have_text("ada.4")
    expect(status).to_have_text(rt.PARTIAL)
    assert not fx.repairs
    print("PASS resumed download polling, reason, explicit selection")

    button.click()
    expect(button).to_be_disabled()
    expect(status).to_contain_text("45%")
    assert fx.repairs == [dict(target="runtime", engine_dir=fx.new["path"])]
    fx.job = "different"
    expect(status).to_have_text("修复状态已变化，请重新检测")
    expect(button).to_be_enabled()
    fx.failed, fx.running = True, False
    button.click()
    expect(status).to_have_text(rt.INVALID_LOCK)
    expect(button).to_be_enabled()
    expect(loc("#eng-body tr").first).to_contain_text(rt.INVALID_LOCK)
    fx.failed = False
    button.click()
    expect(status).to_have_text("运行环境已就绪")
    expect(loc("#eng-dl-text")).to_have_text("运行环境已就绪")
    expect(loc("#eng-body tr").first).not_to_contain_text(rt.INVALID_LOCK)
    assert len(fx.repairs) == 3
    print("PASS progress, stale job ignored, retry, updated table and download status")

    fx.new.update(runtime="preparing")
    page.reload()
    expect(button).to_be_disabled()
    expect(status).to_have_text("正在准备运行环境")
    expect(loc('[data-act="activate"]')).to_be_disabled()
    fx.new.update(runtime="ready")
    expect(button).to_be_enabled()
    expect(status).to_have_text("运行环境已就绪")
    for width in (420, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        assert loc("#page-engines .card").first.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    fx.local = False
    loc("#eng-rescan").click()
    expect(button).to_be_hidden()
    fx.local = True
    fx.new.update(runtime="")
    with page.expect_response("**/api/engines"):
        loc("#eng-rescan").click()
    expect(button).to_be_hidden()
    assert not errors and not fx.unexpected
    print("PASS reload, switch disabled while preparing, narrow layout, remote and legacy UI")


def main():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, TEMP=tmp, TMP=tmp, TMPDIR=tmp,
                                                          CUDA_VISIBLE_DEVICES="2,0"), sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True, args=[
            "--disable-gpu", "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            page = browser.new_page(locale="zh-CN", service_workers="block", viewport={"width": 1280, "height": 900})
            verify(page, RuntimePage())
        finally:
            browser.close()


if __name__ == "__main__":
    main()
