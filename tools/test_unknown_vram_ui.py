"""Exercise the shipped overview, monitor and planning panel using synthetic GPU rows."""
import os
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

from test_gpu_ui import Fixture, ROOT, WEB, cfg, planning, profiles
from test_unknown_vram import cards, row, sample


class VramFixture(Fixture):
    def __init__(self):
        super().__init__()
        self.settings.update(last_model="single.basalt")
        local = self.settings["_local"][profiles.identity("single.basalt")]
        local["values"].update(kv="nvfp4", max_context=131072, spec=0)
        self.rows = cards(row("N/A"), row(2048, index=0))
        self.service = planning.Planning()
        self.actions = []

    def route(self, route):
        req = route.request
        target = urlsplit(req.url)
        if target.hostname != "fixture.invalid":
            return super().route(route)
        if target.path == "/app.js":
            # Drive the real polling code deterministically. No hook in the shipped files.
            js = (WEB / "app.js").read_text("utf-8")
            before, end = js.rsplit("})();", 1)
            hook = """window.hwTest = {
              read: async () => { hwSampleAt = 0; await refreshHw(); },
              history: id => gpuHistory(id).vram,
              chart: drawMultiLineChart,
            };"""
            return route.fulfill(body=before + hook + "})();" + end, content_type="application/javascript")
        if target.path.startswith("/api/planning/"):
            action = target.path.split("/")[-1]
            self.actions.append(action)
            if action not in ("quick", "native", "preview"):
                self.unexpected.append(action)
                return route.abort()
            with patch.object(cfg, "load", return_value=self.settings), \
                    patch.object(planning, "_stamp", return_value=None), \
                    patch.object(planning.telemetry, "snapshot", return_value=dict(gpus=self.rows, memory=sample.RAM)), \
                    patch.object(planning.packinfo, "load", return_value=sample.QWEN), \
                    patch.object(planning.engines, "active_engine", return_value=sample.ENGINE), \
                    patch.object(planning.gpu_plan, "supported", side_effect=AssertionError("unexpected preflight")):
                result = self.service.post(action, req.post_data_json, local=True)
            return route.fulfill(json=result)
        return super().route(route)


def verify(page, fx, expect):
    errors = []
    page.on("pageerror", lambda e: errors.append(e.name))
    page.route("**/*", fx.route)
    page.add_init_script("window.setInterval = () => 0")
    page.set_default_timeout(5000)
    page.goto("https://fixture.invalid/#overview")
    loc = page.locator
    summary = loc("#ov-vram-text")
    expect(summary).to_contain_text("未知 / 32,768 MiB")
    expect(loc("#ov-vram-bar")).to_be_hidden()
    expect(loc(".ov-gpu-mem").first).to_have_text("未知 / 16,384 MiB")
    expect(loc(".ov-gpu-mem").last).to_have_text("2,048 / 16,384 MiB")
    expect(loc(".ov-gpu-bar")).to_have_count(1)
    print("PASS overview: unknown total usage, separate healthy card")

    def sample_usage(used):
        fx.rows[0]["vram_used_mib"] = used
        page.evaluate("hwTest.read()")

    sample_usage(0)
    expect(summary).to_contain_text("2,048 / 32,768 MiB")
    expect(loc("#ov-vram-bar")).to_be_visible()
    expect(loc(".ov-gpu-mem").first).to_have_text("0 / 16,384 MiB")
    loc('.nav-item[data-page="monitor"]').click()
    first = loc("#hw-gpu-vram-list .hw-gpu-item").first
    last = loc("#hw-gpu-vram-list .hw-gpu-item").last
    expect(first).to_contain_text("空闲 16.0 GiB · 占用 0%")
    for bad in (None, "", "0", -1, 16385, False):
        sample_usage(bad)
        expect(first).to_contain_text("未知 / 16.0 GiB")
        expect(first).not_to_contain_text("空闲")
        expect(first.locator(".bar")).to_have_count(0)
        expect(last).to_contain_text("空闲 14.0 GiB")
    del fx.rows[0]["vram_used_mib"]
    page.evaluate("hwTest.read()")
    expect(first).to_contain_text("未知")
    sample_usage(4096)
    expect(first).to_contain_text("空闲 12.0 GiB · 占用 25%")
    sample_usage(16384)
    expect(first).to_contain_text("空闲 0.0 GiB · 占用 100%")
    assert page.evaluate("hwTest.history(1)") == [None, 0, *([None] * 7), 4, 16]
    assert all(v == 2 for v in page.evaluate("hwTest.history(0)"))
    print("PASS monitor: mixed samples, gaps, zero, ordinary and full usage")

    # A single GPU must also use the gap-aware path; no endpoint at a missing sample.
    strokes = page.evaluate("""() => {
      const cv = document.createElement('canvas'), ctx = cv.getContext('2d'), calls = [];
      for (const op of ['moveTo', 'lineTo', 'arc']) ctx[op] = () => calls.push(op);
      const draw = values => {
        calls.length = 0;
        hwTest.chart(cv, [{values, color:'#4176e6'}], {max:16});
        return calls.slice(6);  // exclude the three grid lines
      };
      return [draw([4,null,0]), draw([4,3,null]), draw([null])];
    }""")
    assert strokes == [["moveTo", "moveTo", "arc"], ["moveTo", "lineTo"], []], strokes
    fx.rows[0]["vram_total_mib"] = None
    sample_usage(0)
    expect(loc("#hw-vram-meta")).to_have_text("未知")
    expect(first).not_to_contain_text("GiB")
    expect(loc("#dt-machine")).not_to_contain_text("null")
    print("PASS chart: no interpolated zeros or false endpoint; missing capacity")

    fx.rows[0] = cards(row("N/A"))[0]
    sample_usage(None)
    loc('.nav-item[data-page="run"]').click()
    panel = loc(".plan-card")
    expect(panel).to_contain_text("快速粗估 · 用量未知")
    expect(panel).not_to_contain_text("空闲 16,384 MiB")
    panel.get_by_role("button", name="引擎预检").click()
    expect(panel).to_contain_text("引擎预检 · 用量未知")
    loc("#run-recommend").click()
    expect(panel.locator(".plan-verdict").last).to_contain_text("显存")
    expect(panel).not_to_contain_text("确认并保存差异")
    sample_usage(0)
    panel.get_by_role("button", name="快速粗估").click()
    expect(panel).to_contain_text("空闲 16,384 MiB")
    loc("#run-recommend").click()
    expect(panel).to_contain_text("确认并保存差异")
    sample_usage(None)
    expect(panel).not_to_contain_text("确认并保存差异")
    expect(panel).not_to_contain_text("空闲 16,384 MiB")
    assert fx.actions.count("native") == 1 and fx.actions.count("preview") == 2
    assert not fx.writes and not fx.unexpected and not errors, (fx.unexpected, errors)
    print("PASS planning: unknown, recovery and invalidation, no writes or external requests")


def main():
    from playwright.sync_api import expect, sync_playwright
    with tempfile.TemporaryDirectory(dir=ROOT.parent) as tmp, patch.dict(
            os.environ, TEMP=tmp, TMP=tmp, TMPDIR=tmp, CUDA_VISIBLE_DEVICES=""):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True, args=[
                "--disable-gpu", "--disable-webgl", "--disable-background-networking",
                "--disable-component-update", "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                page = browser.new_page(locale="zh-CN", service_workers="block", viewport={"width": 1280, "height": 900})
                verify(page, VramFixture(), expect)
            finally:
                browser.close()


if __name__ == "__main__":
    main()
