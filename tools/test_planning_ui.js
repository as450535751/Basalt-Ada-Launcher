/* node --test tools/test_planning_ui.js. A minimal DOM with no network, browser profile or GPU. */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.style = {};
    this.attributes = {};
    this.children = [];
    this.hidden = false;
    this.disabled = false;
  }
  append(...els) { this.children.push(...els); }
  replaceChildren(...els) { this.text = ""; this.children = els; }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return (this.text || "") + this.children.map(el => el.textContent).join(""); }
  setAttribute(k, v) { this.attributes[k] = v; }
  addEventListener(type, handler) { this[type] = handler; }
  scrollIntoView() {}
  find(label) {
    if (this.hidden) return;
    if (this.tag === "button" && this.textContent === label) return this;
    for (const el of this.children) {
      const match = el.find(label);
      if (match) return match;
    }
  }
}
global.window = {};
global.document = {createElement: t => new Element(t)};
require("../web/planning.js");

const M = 1048576;
const native = {ok: true, plan: {source: "native", status: "no", reason: "short of memory",
  cards: [{index: 1, free: 1962*M, used: 1970*M, reserve: 0, headroom: -8*M}],
  host: {required: 1024*M, available: 4000*M, ple: 0}}};
const preview = {ok: true, revision: 7, proposal: {source: "历史样例", package: "Muse 13.86 GiB",
  engine: "0.12.0-ada.3", hardware: "4080 SUPER", note: "模拟数据",
  changes: [{field: "spec", before: 0, after: 16}, {field: "max_context", before: null, after: 131072}]}};

function harness() {
  const root = new Element("div"), recommend = new Element("button");
  const current = {model: "muse.basalt", revision: 1, engine: "Ada.3", devices: [[1, 16376, 2048]]};
  const calls = [], locks = [];
  const replies = {
    native: () => native, preview: () => preview, quick: () => ({ok: true, plan: {status: "estimate"}}),
    cancel: () => ({ok: true}), apply: () => ({ok: true, message: "已保存"}),
    undo: () => ({ok: true, message: "已撤回"}),
  };
  const panel = window.AdaPlanning.mount({root, recommend, state: () => current,
    api: async (path, body) => {
      const action = path.split("/").pop();
      calls.push([action, body]);
      return replies[action]();
    },
    reload: async () => { current.revision++; }, lock: value => { current.busy = value; locks.push(value); },
  });
  return {root, recommend, current, calls, locks, replies, panel, click: label => root.find(label).click()};
}

test("polls, edits, save and a quick refresh never launch native planning", async () => {
  const h = harness();
  for (let i = 0; i < 12; ++i) {
    h.current.dirty = true;
    h.current.revision++;
    h.panel.sync();
    await h.click("引擎预检");
    h.current.dirty = false;
    h.panel.sync();
  }
  assert.equal(h.calls.length, 0);
  await h.panel.quick();
  assert.deepEqual(h.calls, [["quick", {model: "muse.basalt"}]]);
  assert.match(h.root.textContent, /快速粗估 · 满上下文/);
});

test("manual action displays signed headroom, zero reserve, host and refusal", async () => {
  const h = harness();
  await h.click("引擎预检");
  assert.deepEqual(h.calls, [["native", {model: "muse.basalt", manual: true}]]);
  for (const text of ["GPU 1", "余量 -8 MiB", "预留 0 MiB", "主存需求 1,024 MiB", "short of memory"])
    assert.ok(h.root.textContent.includes(text), text);
  h.replies.native = () => ({ok: true, plan: {source: "native", status: "unknown", reason: "no memory plan"}});
  await h.click("引擎预检");
  assert.match(h.root.textContent, /引擎预检 · 用量未知.*no memory plan/);
  assert.doesNotMatch(h.root.textContent, /余量 -8/);
});

test("model A to B to A, engine, revision, VRAM and GPU changes discard stale native replies", async () => {
  for (const change of [{model: "qwen.basalt"}, {engine: "changed"}, {revision: 2},
                        {devices: [[1, 16376, 2056]]}, {devices: [[0, 16376, 2048]]}]) {
    const h = harness();
    let resolve;
    h.replies.native = () => new Promise(done => { resolve = done; });
    const first = h.click("引擎预检");
    await h.click("引擎预检");
    assert.equal(h.calls.length, 1);
    Object.assign(h.current, change);
    h.panel.sync();
    h.current.model = "muse.basalt";
    h.panel.sync();
    resolve(native);
    await first;
    assert.doesNotMatch(h.root.textContent, /short of memory|正在进行/);
    assert.equal(h.root.find("引擎预检").disabled, false);
  }
});

test("late quick and preview responses cannot replace newer ones", async () => {
  const h = harness();
  let resolve;
  h.replies.preview = () => new Promise(done => { resolve = done; });
  const pending = h.recommend.click();
  h.current.revision++;
  h.panel.sync();
  resolve(preview);
  await pending;
  assert.equal(h.root.find("确认并保存差异"), undefined);
  h.replies.quick = () => new Promise(done => { resolve = done; });
  const first = h.panel.quick();
  h.replies.quick = () => ({ok: true, plan: {status: "estimate", reason: "new result"}});
  await h.panel.quick();
  resolve({ok: true, plan: {status: "estimate", reason: "old result"}});
  await first;
  assert.match(h.root.textContent, /new result/);
  assert.doesNotMatch(h.root.textContent, /old result/);
});

test("preview is read-only, exposes provenance and differences; cancel retires the old button", async () => {
  const h = harness();
  await h.recommend.click();
  assert.deepEqual(h.calls.map(([a]) => a), ["preview"]);
  for (const text of ["历史样例", "Muse 13.86", "4080 SUPER", "0.12.0-ada.3", "0 → 16", "未设置 → 131072"])
    assert.ok(h.root.textContent.includes(text), text);
  const stale = h.root.find("确认并保存差异");
  await h.click("取消");
  await stale.click();
  assert.deepEqual(h.calls.map(([a]) => a), ["preview", "cancel"]);
  assert.equal(h.root.find("确认并保存差异"), undefined);
  assert.equal(h.current.revision, 1);
});

test("only explicit confirmation writes, undo follows the model, no GPU plan", async () => {
  const h = harness();
  await h.recommend.click();
  await h.click("确认并保存差异");
  const payload = {model: "muse.basalt", revision: 7, confirmed: true};
  assert.deepEqual(h.calls[1], ["apply", payload]);
  assert.match(h.root.textContent, /已保存/);
  h.current.model = "qwen.basalt";
  h.panel.sync();
  assert.equal(h.root.find("撤回上次推荐"), undefined);
  h.current.model = "muse.basalt";
  h.panel.sync();
  await h.click("撤回上次推荐");
  assert.deepEqual(h.calls.find(([action]) => action === "undo"), ["undo", payload]);
  assert.deepEqual(h.locks, [true, false, true, false]);
  assert.ok(!h.calls.some(([action]) => action === "native"));
  assert.equal(h.root.find("撤回上次推荐"), undefined);
  assert.match(h.root.textContent, /已撤回/);
});

test("no changes, no match, failed save and network errors", async () => {
  const h = harness();
  h.replies.preview = () => ({...preview, proposal: {...preview.proposal, changes: []}});
  await h.recommend.click();
  assert.equal(h.root.find("确认并保存差异"), undefined);
  h.replies.preview = () => ({ok: true, proposal: null});
  await h.recommend.click();
  assert.match(h.root.textContent, /未找到匹配/);
  h.replies.preview = () => preview;
  h.replies.apply = () => ({ok: false, error: "save failed"});
  await h.recommend.click();
  await h.click("确认并保存差异");
  assert.equal(h.root.find("撤回上次推荐"), undefined);
  assert.match(h.root.textContent, /save failed/);
  h.replies.native = () => { throw new Error("demo"); };
  await h.click("引擎预检");
  assert.equal(h.root.find("引擎预检").disabled, false);
  assert.match(h.root.textContent, /检查连接/);
});

test("run adapter invalidates on form/page/device change, defers quick until switch completes", async () => {
  const run = {path: "muse.basalt", switching: true, revision: 1};
  const store = {settings: {last_model: run.path, preview: {engine: {spec: 16}}},
    page: "run", hw: {gpus: [{index: 1, name: "GPU", vram_total_mib: 16376, vram_used_mib: 2048}]}};
  const root = new Element("div"), recommend = new Element("button");
  document.querySelector = sel => ({".plan-card": root, "#run-recommend": recommend,
    "#run-model": {value: run.path}})[sel];
  const calls = [];
  const panel = window.AdaPlanning.mountRun({run, store, gpuEditor: {count: () => 1, problem: () => ""},
    api: async path => {
    calls.push(path); return path.endsWith("/native") ? native : {ok: true, plan: {status: "estimate"}};
  }, reload: async () => {}, updateRunLock() {}});
  panel.quick();
  assert.equal(calls.length, 0);
  run.switching = false;
  panel.sync();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ["/api/planning/quick"]);
  await root.find("引擎预检").click();
  assert.match(root.textContent, /short of memory/);
  store.hw.gpus[0].vram_used_mib += 8;
  panel.sync();
  assert.doesNotMatch(root.textContent, /short of memory/);
  store.page = "overview";
  panel.sync();
  assert.equal(recommend.disabled, true);
  store.page = "run";
  store.settings.last_model = "qwen.basalt";
  panel.sync();
  assert.equal(root.find("引擎预检").disabled, true);
  assert.equal(calls.length, 2);
});
