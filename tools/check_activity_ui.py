"""Offline browser checks. Requires Playwright and Edge; no launcher or engine."""
import json
from datetime import datetime, timezone
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from launcher import activity
from tools.test_activity import FORMATTED, SAMPLE, record, text_records


def fixtures():
    call = dict(name="read_file", arguments={"limit": 4, "path": "fiction"})
    history = [dict(role="assistant", tool_calls=[dict(id="r", function=call)]),
               dict(role="tool", tool_call_id="r", content="tool-result-marker")]
    row = dict(id="000000000001", path=activity.PATHS[0], model="client-alias",
               state="completed", started_at=100, http_status=200, wallclock_s=0.85,
                input=json.dumps({"messages": history, "raw_request_marker": "raw-request-marker"}),
                response=json.dumps({"model": "served-alias", "raw_response_marker": "raw-response-marker"}),
               tool_calls=[call], timings=dict(prompt_ms=200, prompt_n=0, predicted_n=5, predicted_ms=120,
                                               draft_n=4, draft_n_accepted=0), first_token_s=0.38)
    stream = dict(row, id="000000000002", model="Org/Demo", stream=True, response=None, input=None,
                  first_token_s=None, path=activity.PATHS[1], tool_calls=[call] * 64, tools=[call] * 128)
    pending = dict(stream, state="generating", tool_calls=[], pending_tool_call=call,
                   input_truncated=True, input='{"messages":[')
    hidden = dict(row, id="000000000003", model="/folder/fiction", response={"model": "org/fiction.gguf"},
                  path=activity.PATHS[2], state="error", error="Invalid sample.")

    def snapshot(records, key=""):
        index = activity.listing({"requests": [None, *records, {"id": "bad"}]}, key)
        return dict(index=dict(index, ok=True, instance="first", port=1234, panel=1235, owned=False),
                    details={r["id"]: activity.detail(r, key) for r in records})

    def pair(text, **extra):
        return record(input={"messages": [dict(role="assistant", content=text)]}, output=text, **extra)

    marker = "fictional-marker"
    states = [pair(marker, response={"metadata": marker}, reasoning="设置 · 5 秒"), pair("（已隐藏）"),
              pair(""), pair(SAMPLE, state="generating", stream=True),
              pair(SAMPLE, input_truncated=True, output_truncated=True), pair(SAMPLE * 80, stream=True)]
    return dict(ready=snapshot([row, stream, hidden]), pending=snapshot([row, pending, hidden]),
                readable=snapshot([dict(r, id=f"{i:012x}") for i, r in enumerate(text_records())]),
                states=snapshot([dict(r, id=f"{i:012x}") for i, r in enumerate(states)], marker))


def check(page):
    web = ROOT / "web"
    html = (web / "index.html").read_text("utf8")
    start = html.index('<section class="page" id="page-activity"')
    end = html.index("<!--", start)
    page.set_content('<main class="main"><div class="scroll">' + html[start:end] + "</div></main>")
    for name in ("style.css", "activity.css"):
        page.add_style_tag(content=(web / name).read_text("utf8"))
    page.add_script_tag(content=(web / "activity.js").read_text("utf8"))
    page.clock.install(time=datetime(2027, 1, 1, tzinfo=timezone.utc))
    page.clock.pause_at(datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc))
    js, find = page.evaluate, page.locator
    js("""samples => {
      window.samples = samples;
      window.data = samples.ready;
      window.engine = {instance: 'first', port: 1234, model: 'current', online: true};
      window.calls = [];
      window.monitor = createRequestMonitor(async (url, body, signal) => {
        const [path, query] = url.split('?');
        const params = new URLSearchParams(query), id = params.get('id');
        calls.push({path, id, instance: params.get('instance')});
        if (window.rejectCall) throw Error('offline');
        if (window.reason === 'login') return {ok:false, auth:true};
        if (window.reason) return {ok:false, reason:window.reason};
        const answer = {...data.index};
        if (id && window.failure) answer.detail_error = window.failure;
        else if (id) answer.detail = data.details[id];
        if (window.hold) await new Promise(resolve => { window.release = resolve; });
        return answer;
      });
      document.querySelector('#page-activity').hidden = false;
      monitor.show(true, engine);
    }""", fixtures())
    rows = find(".act-row")

    def text(name):
        return find("#act-" + name).text_content()

    def tab(view):
        find(f'[data-view="{view}"]').click()

    def open_raw(index=0):
        section = find(".act-raw").nth(index)
        section.locator("summary").click()
        body = section.locator("pre")
        body.wait_for(state="visible")
        return body.text_content()

    def cleared():
        assert not text("body") and not text("id") and not text("error")
        assert "served-alias" not in text("meta") and not text("tabs b")

    def details():
        return js("calls.filter(c => c.id).length")

    assert rows.count() == 3 and "跳过 2 条" in text("status")
    assert "请求模型：client-alias" in text("rows") and "Org/Demo" in text("rows")
    assert "served-alias" not in text("rows") and "fiction" not in text("rows")
    page.clock.fast_forward(3000)
    assert details() == 0 and js("calls.length") == 2
    rows.first.click()
    assert "响应模型：served-alias" in text("meta") and "请求模型：client-alias" in text("meta")
    assert js("calls.at(-1).instance") == "first"
    tab("response")
    assert "raw-response-marker" not in text("body") and "raw-response-marker" in open_raw()
    assert all(t in text("body") for t in ("0.38 s", "首 token", "思考", "工具", "prompt_n: 0",
                                           "predicted_ms: 120", "predicted_n: 5", "draft_n_accepted: 0"))
    tab("tools")
    assert all(t in text("body") for t in ("调用意图", "客户端回传", "对应 #1", "读取 · read_file", "limit: 4"))
    assert "tool-result-marker" not in text("body")
    tab("input")
    assert "请求模型：client-alias" in text("body") and "raw-request-marker" in open_raw()
    find(".act-raw summary").click()
    find(".act-raw pre").wait_for(state="detached")
    assert "raw-request-marker" not in text("body")
    page.clock.fast_forward(3000)
    assert details() == 1
    yield "summary only, skipped rows, distinct aliases, timing and tool metadata"

    js("window.failure = 'large'")
    find("#act-refresh").click()
    assert rows.count() == 3 and "上限" in text("meta")
    assert not text("body") and "served-alias" not in text("meta") and not text("tabs b")
    page.clock.fast_forward(3000)
    assert details() == 2
    js("window.failure = 'unsupported'")
    find("#act-refresh").click()
    assert rows.count() == 3 and "解析" in text("meta")
    js("window.failure = 'failed'")
    find("#act-refresh").click()
    assert rows.count() == 3 and "暂时不可用" in text("meta")
    js("window.failure = ''")
    find("#act-refresh").click()
    assert "served-alias" in text("meta")
    find("#act-close").click()
    cleared()
    yield "local detail failure, no automatic retry, manual recovery and collapse"

    js("data = samples.pending")
    rows.nth(1).click()
    tab("tools")
    assert "生成预览" in text("body") and "历史调用和回传不可判定" in text("body")
    assert "响应模型：未确认" in text("meta") and "current" not in text("meta")
    js("data = samples.ready")
    page.clock.fast_forward(1000)
    assert "本次响应 · 调用意图" in text("body") and "生成预览" not in text("body")
    assert all(f"已记录 {n} 项，可能不完整" in text("body") for n in (128, 64))
    assert "历史调用和回传不可判定" in text("body")
    tab("response")
    assert "首 token" in text("body") and "未提供" in text("body") and "0.38 s" not in text("body")
    assert "响应模型：未确认" in text("meta")
    page.set_viewport_size({"width": 540, "height": 820})
    tab("tools")
    assert js("document.documentElement.scrollWidth <= innerWidth")
    find('[data-filter="error"]').click()
    assert rows.count() == 1
    rows.first.click()
    assert "已隐藏" in text("meta") and "org/fiction.gguf" not in find("#page-activity").text_content()
    assert "org/fiction.gguf" in open_raw(1)
    assert "Invalid sample." in text("error")
    find('[data-filter="all"]').click()
    find("#act-search").fill("Org/Demo")
    assert rows.count() == 1
    find("#act-search").fill("")
    yield "stream preview, unknown history and model, limits, privacy, filters and narrow viewport"

    js("window.hold = true")
    rows.first.click()
    js("window.hold = false")
    rows.nth(1).click()
    js("release()")
    assert "Org/Demo" in text("meta") and "served-alias" not in text("meta")
    js("""data = structuredClone(samples.ready);
          data.index.rows[1].start = data.details['000000000002'].start = 200;""")
    find("#act-refresh").click()
    cleared()
    assert "记录已变化" in text("empty")
    rows.first.click()
    js("data = structuredClone(samples.ready); data.index.rows = []")
    page.clock.fast_forward(3000)
    cleared()
    assert "有效摘要" in text("rows") and "已过期" in text("empty")
    js("data = samples.ready")
    find("#act-refresh").click()
    yield "late detail after selection, reused id, expiry and entirely invalid row set"

    for reason in ("denied", "login", "changed", "offline", "disconnect"):
        rows.first.click()
        assert "served-alias" in text("meta")
        js("reason => { window.reason = reason; window.rejectCall = reason === 'disconnect'; }", reason)
        find("#act-refresh").click()
        cleared()
        assert rows.count() == 0
        if reason in ("denied", "login"):
            assert ("登录已过期" if reason == "login" else "未获授权") in text("rows")
        js("window.rejectCall = false; window.reason = ''")
        find("#act-refresh").click()
    rows.first.click()
    js("data.index.instance = 'second'")
    page.clock.fast_forward(3000)
    cleared()
    rows.first.click()
    js("monitor.observe({...engine, instance: 'second'})")
    cleared()
    yield "denial, disconnect, offline and both instance change paths"

    rows.first.click()
    js("window.hold = true")
    find("#act-refresh").click()
    js("""Object.defineProperty(document, 'hidden', {configurable:true, value:true});
          document.dispatchEvent(new Event('visibilitychange')); window.hold = false; release();""")
    cleared()
    n = js("calls.length")
    page.clock.fast_forward(16000)
    assert js("calls.length") == n
    js("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
    rows.first.click()
    js("window.dispatchEvent(new Event('pagehide'))")
    cleared()
    js("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
    rows.first.click()
    js("monitor.show(false,engine)")
    cleared()
    n = js("calls.length")
    page.clock.fast_forward(16000)
    assert js("calls.length") == n and js("calls.every(c => c.path === '/api/activity')")
    yield "hidden tab, late response, pagehide, page restore and navigation"

    def show(name):
        js("name => { monitor.show(false,engine); data = samples[name]; monitor.show(true,engine); }", name)
        cleared()
        assert SAMPLE not in text("rows") and FORMATTED not in text("rows")

    def literal(selector, expected):
        item = find(selector)
        assert item.is_visible() and item.text_content() == expected
        assert item.evaluate("el => !el.translate && !el.childElementCount && getComputedStyle(el).whiteSpace === 'pre-wrap'")
        assert not js("!!window.sampleRan") and not find("#act-body script, #act-body b").count()

    show("readable")
    assert rows.count() == 6
    for i, source in enumerate(text_records()):
        rows.nth(i).click()
        assert find(".act-turn > strong").text_content() == "assistant · 22 字符"
        literal(".act-turn .act-text", SAMPLE)
        literal(".answer .act-text", FORMATTED)
        assert not find(".act-note, .act-raw[open]").count()
        tab("input")
        literal(".act-preview .act-text", SAMPLE)
        assert find(".act-preview .act-turn > strong").text_content() == "assistant · 22 字符"
        assert json.loads(open_raw()) == json.loads(source["input"])
        tab("response")
        literal(".answer .act-text", FORMATTED)
        if source["stream"]:
            assert not find(".act-raw-text").count() and "没有可显示的完整 JSON" in text("body")
        else:
            assert json.loads(open_raw()) == json.loads(source["response"])
        assert js("document.documentElement.scrollWidth <= innerWidth")
    yield "literal 22-character history, formatted answers, all three protocols, streams and response bodies"

    show("states")
    for i, note in enumerate(("启动器已隐藏", "上游记录", "没有可显示的正文", "完成后显示正文", "引擎记录已截断")):
        rows.nth(i).click()
        for view in ("read", "input", "response"):
            tab(view)
            assert "fictional-marker" not in text("body")
            if view != "input":
                assert note in find(".answer .act-note").text_content()
                if i == 1:
                    literal(".answer .act-text", "（已隐藏）")
                else:
                    assert not find(".answer .act-text").count()
            if view != "response" and i < 2:
                assert note in find(".act-turn .act-note").text_content()
            if i == 4:
                assert "请求体已截断" in text("body") and SAMPLE not in text("body")
    rows.nth(5).click()
    literal(".act-turn .act-text", (SAMPLE * 80)[:1000])
    assert "预览已截短" in text("body") and "1760 字符" in text("body")
    literal(".answer .act-text", SAMPLE * 80)
    tab("response")
    literal(".answer .act-text", SAMPLE * 80)
    yield "protected, upstream placeholder, missing, pending, truncated, bounded history and complete stream"

    # Run the launcher's own observer and real dictionaries, entirely in memory.
    dictionaries = {f"i18n/{f.name}": json.loads(f.read_text("utf8")) for f in (web / "i18n").glob("*.json")}
    page.add_script_tag(content=(web / "i18n.js").read_text("utf8"))
    js("""dicts => new Promise(resolve => {
      window.fetch = async path => ({ok:true, json:async () => path === 'api/session' ? {locale:'zh-CN'} : dicts[path]});
      document.addEventListener('i18n:change', () => resolve(true), {once:true});
      document.dispatchEvent(new Event('DOMContentLoaded'));
    })""", dictionaries)
    show("readable")
    rows.nth(1).click()
    for locale in ("en", "ja", "zh-TW", "zh-CN"):
        js("locale => I18N.setLocale(locale, {persist:false})", locale)
        assert js("I18N.t('设置') !== '设置'") == (locale != "zh-CN")
        literal(".act-turn .act-text", SAMPLE)
        literal(".answer .act-text", FORMATTED)
        tab("input")
        literal(".act-preview .act-text", SAMPLE)
        assert find(".act-preview > strong").text_content() == js("I18N.t('消息预览')")
        open_raw()
        literal(".act-raw-text", js("data.details[calls.at(-1).id].input_raw"))
        tab("response")
        literal(".answer .act-text", FORMATTED)
        open_raw()
        literal(".act-raw-text", js("data.details[calls.at(-1).id].response_raw"))
        tab("read")
    show("states")
    rows.first.click()
    js("I18N.setLocale('en', {persist:false})")
    assert "launcher hid" in find(".answer .act-note").text_content()
    assert open_raw(1) == "设置 · 5 秒"
    js("monitor.show(false,engine)")
    cleared()
    yield "real translation observer and four locales preserve message, answer, raw JSON and reasoning text"


def main():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        try:
            page = browser.new_page(offline=True, viewport={"width": 1280, "height": 860})
            errors, requests = [], []
            page.on("pageerror", lambda _: errors.append(True))
            page.on("request", lambda _: requests.append(True))
            page.set_default_timeout(3000)
            checks = list(check(page))
            assert not errors and not requests
            print(json.dumps(dict(browser=browser.version, checks=checks, errors=len(errors), network=len(requests))))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
