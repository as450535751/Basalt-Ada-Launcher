"""Render the actual run page with Playwright/Edge, intercepted requests and fake GPUs."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

from test_gpu_policy import api, cards, cfg, gpu, planner, profiles, proof
from launcher import planning


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"


class Fixture:
    def __init__(self):
        self.rows = cards(3)
        self.settings = deepcopy(cfg.DEFAULTS)
        self.settings.update(last_model="a.basalt", engine_dir="fixture-build", locale="zh-CN", _local={})
        self.models = []
        self.writes = []
        self.plans = []
        self.unexpected = []
        self.engine = dict(running=False, owned=False, phase="idle", port=8080)
        for key, values in {
            "a": dict(gpu=[1, 0], gpu_mode="split", gpu_share=[3, 1]),
            "b": dict(gpu="1,0", gpu_mode="pool", max_running="4,2"),
            "single": dict(gpu=1),
            "tensor": dict(gpu="1,0", gpu_mode="tensor"),
            "missing": dict(gpu="2,0", gpu_mode="peer"),
            "bad": dict(gpu=[1, 1], gpu_mode="split"),
            "all": dict(gpu="all", gpu_mode="pool", max_running="4,2"),
        }.items():
            name = f"{key}.basalt"
            self.settings["_local"][profiles.identity(name)] = dict(path=name, values=gpu.deployment({}, values))
            self.models.append(dict(id=key, path=name, name=key, size=4096, version=2, valid=True))

    def public(self):
        return api.public_settings(self.settings, gpus=self.rows)

    def route(self, route):
        request = route.request
        target = urlsplit(request.url)
        path = target.path
        if target.hostname != "fixture.invalid":
            self.unexpected.append("unexpected origin")
            return route.abort()
        if not path.startswith("/api/"):
            file = WEB / (path.lstrip("/") or "index.html")
            if not file.resolve().is_relative_to(WEB) or not file.is_file():
                return route.fulfill(status=404, body="")
            return route.fulfill(path=file)
        data = {"ok": True}
        hw = dict(gpus=self.rows, gpu_view=gpu.device_view(self.rows))
        if path == "/api/state":
            data.update(settings=self.public(), engine=self.engine, machine=hw, web={"port": 8799},
                        engine_variant="ada", model_meta={}, launcher_version="fixture")
        elif path == "/api/models":
            data.update(models=self.models, settings=self.public())
        elif path == "/api/hw":
            data.update(**hw)
        elif path == "/api/settings":
            body = request.post_data_json
            assert body["profile_for"] == self.settings["last_model"]
            self.writes.append(body["settings"])
            with patch.object(profiles, "discover", return_value=deepcopy(self.settings["_local"])):
                profiles.update(self.settings, body["settings"], 8799, reset=body.get("reset_profile") is True,
                                gpus=self.rows)
            data.update(settings=self.public())
        elif path == "/api/planning/quick":
            self.plans.append(profiles.select(self.settings, request.post_data_json["model"]))
            with patch.object(planner.telemetry, "snapshot", return_value=hw), \
                    patch.object(cfg, "load", return_value=self.settings), \
                    patch.object(planner.packinfo, "load", return_value={"ok": True, "arch": {}}):
                data.update(planning.service.post("quick", request.post_data_json, local=True))
        elif path == "/api/net":
            data["ips"] = []
        elif path == "/api/session":
            data.update(local=True, locale="zh-CN")
        elif path == "/api/hot-models":
            data["models"] = []
        elif path in ("/api/logs", "/api/engine-stats", "/api/heartbeat", "/api/activity"):
            data.update(ok=False)
        else:
            self.unexpected.append(path)
            return route.abort()
        return route.fulfill(json=data)


def verify(page, fx, expect):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", fx.route)
    page.set_default_timeout(6000)
    page.goto("https://fixture.invalid/#run")
    loc = page.locator
    mode = loc("#run-gpu-mode")
    share = loc("#run-gpu-share")
    slots = loc("#run-running")
    choices = loc("#run-gpus input:checked")
    order = lambda: choices.evaluate_all("(els) => els.map(el => el.value).join(',')")
    summary = loc(".plan-card")
    status = loc("#run-gpu-status")
    start = loc("#run-start")
    preview = loc("#run-preview")
    pick = loc("#run-model")

    def switch(name):
        with page.expect_response("**/api/settings"):
            pick.select_option(name + ".basalt")
        expect(pick).to_be_enabled()
        expect(pick).to_have_value(name + ".basalt")
        assert fx.settings["last_model"] == name + ".basalt"

    def saved():
        expect(loc("#run-saved")).to_contain_text("已自动保存")
        assert json.loads(preview.text_content()) == fx.public()["preview"]
        return fx.public()["preview"]["models"][0]

    expect(summary).to_contain_text("份额 3")
    loc(".run-detail > summary").first.click()
    assert order() == "1,0"
    assert "主卡 · GPU 1（物理 GPU 0）" in loc(".gpu-order-row").first.inner_text()
    for width in (420, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        assert loc(".gpu-order-row").evaluate_all("rows => rows.every(r => r.scrollWidth <= r.clientWidth + 1)")
    assert fx.plans[-1]["gpu"] == "1,0" and fx.plans[-1]["gpu_share"] == "3,1"
    assert not fx.writes
    assert mode.input_value() == "split" and share.input_value() == "3,1"
    expect(loc("#run-gpu-summary")).to_contain_text("tensor 未开放")
    print("PASS deployment, first card, logical mapping, planner arguments")

    loc("#run-gpus button").first.click()
    assert order() == "0,1" and share.input_value() == "1,3"
    entry = saved()
    assert (entry["gpu"], entry["gpu-share"], entry["gpu-mode"]) == ("0,1", "1,3", "split")
    assert "max_running" not in fx.writes[-1]
    print("PASS reorder with shares, autosave, preview")

    before = len(fx.writes)
    mode.select_option("pool")
    expect(status).to_contain_text("清空")
    expect(start).to_be_disabled()
    assert share.input_value() == "1,3" and len(fx.writes) == before
    loc("#run-gpu-clear").click()
    slots.fill("4,0")
    expect(status).to_contain_text("并发")
    slots.fill("4,2")
    entry = saved()
    assert entry["max-running"] == "4,2" and "gpu-share" not in entry
    expect(summary).to_contain_text("完整副本 · 并发 4")
    expect(summary).to_contain_text("完整副本 · 并发 2")
    expect(loc(".plan-tiers")).to_be_hidden()
    print("PASS explicit pool transition, forbidden weights, slot range, separate replicas")

    switch("b")
    assert order() == "1,0" and slots.input_value() == "4,2"
    loc("#run-gpus button").first.click()
    assert order() == "0,1" and slots.input_value() == "2,4"
    entry = saved()
    assert (entry["gpu"], entry["max-running"]) == ("0,1", "2,4")
    switch("a")
    assert slots.input_value() == "4,2"
    switch("b")
    assert slots.input_value() == "2,4"
    print("PASS per-device counts stay attached through reorder and model switching")

    switch("all")
    expect(loc("#run-gpu-all")).to_be_checked()
    assert order() == "0,1"
    slots.fill("6")
    entry = saved()
    assert entry["gpu"] == "all" and entry["max-running"] == 6
    loc("#run-gpus button").first.click()
    expect(loc("#run-gpu-all")).not_to_be_checked()
    assert saved()["gpu"] == "1,0"
    loc("#run-gpu-all").check()
    assert order() == "0,1" and saved()["gpu"] == "all"
    print("PASS dynamic all and explicit order, uniform pool slots")

    switch("single")
    expect(mode).to_be_disabled()
    expect(start).to_be_enabled()
    assert order() == "1" and slots.input_value() == "1"
    loc('#run-gpus input[value="0"]').check()
    assert order() == "1,0"
    expect(status).to_contain_text("明确选择")
    expect(start).to_be_disabled()
    mode.select_option("split")
    share.fill("2,1")
    assert saved()["gpu"] == "1,0"
    loc('#run-gpus input[value="0"]').uncheck()
    expect(status).to_contain_text("单卡")
    mode.select_option("")
    loc("#run-gpu-clear").click()
    entry = saved()
    assert entry["gpu"] == "1" and "gpu-mode" not in entry and "gpu-share" not in entry
    print("PASS single to multi requires explicit mode, return to single")

    switch("tensor")
    expect(mode).to_have_value("tensor")
    assert loc('#run-gpu-mode option[value="tensor"]').is_disabled()
    expect(status).to_contain_text("tensor 未开放")
    expect(start).to_be_disabled()
    expect(preview).to_contain_text("tensor")
    switch("missing")
    expect(status).to_contain_text("GPU 2 不可用")
    expect(start).to_be_disabled()
    assert order() == "2,0"
    switch("bad")
    expect(status).to_contain_text("重复")
    assert order() == ""
    expect(start).to_be_disabled()
    print("PASS imported tensor, unavailable or duplicate card: no substitution")

    loc('#run-gpus input[value="1"]').check()
    loc('#run-gpus input[value="0"]').check()
    assert saved()["gpu"] == "1,0"
    expect(status).to_be_hidden()
    print("PASS explicitly repair duplicate deployment without a GPU 0 default")

    fx.rows = cards(3, compute="12.0")
    fx.settings["_tensor_support"] = proof("tensor.basalt")
    switch("tensor")
    expect(start).to_be_enabled()
    assert not loc('#run-gpu-mode option[value="tensor"]').is_disabled()
    assert json.loads(preview.text_content())["models"][0]["gpu-mode"] == "tensor"
    fx.settings.pop("_tensor_support")
    expect(start).to_be_disabled()
    expect(status).to_contain_text("未开放")
    assert mode.input_value() == "tensor"
    print("PASS tensor enabled only with two proven cards, capability withdrawal")

    switch("b")
    fx.rows = [cards()[0]]
    expect(status).to_contain_text("不可用")
    expect(start).to_be_disabled()
    assert order() == "0,1" and slots.input_value() == "2,4"
    fx.rows = cards(3)
    expect(start).to_be_enabled()
    assert slots.input_value() == "2,4"
    print("PASS device loss and recovery preserve selection")

    # Adding a card to a vector must not carry over a count from another GPU.
    os.environ["CUDA_VISIBLE_DEVICES"] = "2,0,1"
    loc('#run-gpus input[value="2"]').check()
    assert slots.input_value() == "2,4,"
    expect(start).to_be_disabled()
    slots.fill("2,4,6")
    assert saved()["max-running"] == "2,4,6"
    loc("#run-gpus button").last.click()
    assert order() == "0,2,1" and slots.input_value() == "2,6,4"
    assert saved()["gpu"] == "0,2,1"
    print("PASS third card requires an explicit count; multi-step ordering")

    fx.engine.update(running=True, owned=True, phase="loaded",
                     active_config={"models": [{"gpu": "1,0", "gpu-mode": "split"}]})
    loc('.nav-item[data-page="overview"]').click()
    expect(loc("#ov-gpus .ov-gpu-item").first).to_contain_text("GPU 1（物理 GPU 0）")
    expect(loc("#ov-gpus .ov-gpu-role").first).to_have_text("主卡")
    loc('.nav-item[data-page="monitor"]').click()
    expect(loc("#hw-gpu-load-list .hw-gpu-item").first).to_contain_text("GPU 1（物理 GPU 0）")
    expect(loc("#hw-gpu-vram-list .hw-gpu-item").first).to_contain_text("主卡")
    fx.engine.update(external=True, owned=False, phase="external", active_config=None)
    loc('.nav-item[data-page="overview"]').click()
    expect(loc("#ov-gpus .ov-gpu-role")).to_have_count(0)
    print("PASS active service order, monitoring and unknown external service")
    assert not errors, errors
    assert not fx.unexpected, fx.unexpected
    print("PASS no page exceptions or unexpected requests")


def main():
    from playwright.sync_api import expect, sync_playwright
    with tempfile.TemporaryDirectory(dir=ROOT.parent) as tmp, patch.dict(
            os.environ, TEMP=tmp, TMP=tmp, TMPDIR=tmp, CUDA_VISIBLE_DEVICES="2,0"):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True, args=[
                "--disable-gpu", "--disable-webgl", "--disable-background-networking",
                "--disable-component-update", "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                page = browser.new_page(locale="zh-CN", service_workers="block", viewport={"width": 1280, "height": 900})
                verify(page, Fixture(), expect)
            finally:
                browser.close()


if __name__ == "__main__":
    main()
