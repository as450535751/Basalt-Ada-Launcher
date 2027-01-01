/* Independent run-page panel. No timers, form writes, storage or automatic native calls. */
(() => {
  "use strict";
  const titles = {
    estimate: "快速粗估 · 满上下文预算", fits: "引擎预检 · 预计可启动",
    ram: "引擎预检 · 可启动，部分专家需要主存", no: "引擎预检 · 拒绝启动",
    expired: "预检已过期", error: "预检失败 · 用量未知", timeout: "预检超时 · 用量未知",
    busy: "预检繁忙", unknown: "用量未知",
  };
  const names = {max_context: "最大上下文", kv: "KV 精度", spec: "投机窗口", ple_io: "PLE 读取"};
  const mib = n => {
    if (!Number.isFinite(n)) return "未知";
    const value = n / 1048576;
    if (value && Math.abs(value) < 0.1) return value < 0 ? "缺少不足 0.1 MiB" : "不足 0.1 MiB";
    return value.toLocaleString("zh-CN", {maximumFractionDigits: 1}) + " MiB";
  };
  function element(tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }
  function button(text, handler, cls = "mini") {
    const el = element("button", text, cls);
    el.type = "button";
    el.addEventListener("click", handler);
    return el;
  }
  function render(box, plan) {
    const status = plan.status;
    const lines = [element("b", (status === "unknown" ?
      (plan.source === "quick" ? "快速粗估 · " : "引擎预检 · ") : "") + (titles[status] || titles.unknown))];
    const line = text => lines.push(element("div", text));
    if (plan.reason) line(plan.reason);
    if (plan.options && status !== "expired") {
      const o = plan.options;
      line(`上下文 ${o["max-context"]} · ${o.kv} · 驻留 ${o["kv-resident"] ?? "默认"} · ` +
           `并发 ${o["max-running"] ?? 1} · spec ${o.spec ?? "默认"} · 视觉 ${o.vision ?? "off"}`);
    }
    let tight = false;
    for (const card of plan.cards || []) {
      if (card.role_label) {
        line(`GPU ${card.index} · ${card.role_label} · 容量 ${card.total_gib ? card.total_gib + " GiB" : "未知"} · 需求未知`);
        continue;
      }
      line(`GPU ${card.index} · 空闲 ${mib(card.free)} · 需求 ${mib(card.used)} · ` +
           `预留 ${mib(card.reserve)} · 余量 ${mib(card.headroom)}`);
      if (card.headroom < 0) tight = true;
    }
    const h = plan.host;
    if (h) {
      line(`主存需求${plan.parts ? "（已估部分）" : ""} ${mib(h.required)} · 可用 ${mib(h.available)}` +
           (h.reserve == null ? "" : ` · 系统预留 ${mib(h.reserve)}`) +
           (h.ple == null ? "" : ` · PLE ${mib(h.ple)}`));
      if (h.available != null && h.required != null && h.required + (h.reserve ?? 0) > h.available) tight = true;
    }
    const p = plan.parts;
    if (p) {
      line(`显存：权重 ${mib(p.weights)} · 专家 ${mib(p.experts)} · KV ${mib(p.kv)} · 工作区 ${mib(p.scratch)}`);
      line(`主存：专家 ${mib(p.host_experts)} · KV ${mib(p.host_kv)} · 检查点 ${mib(p.checkpoint)} · ` +
           `视觉 ${mib(p.vision)}；按需读盘：PLE ${mib(p.disk)}`);
      if (p.elastic) line(`自动驻留：最多 ${mib(p.elastic)} 全局 KV 可由显存转到主存。`);
    }
    if (tight) line("按上述预算余量不足，请核对当前负载。");
    for (const note of plan.notes || []) line(note);
    box.className = "plan-verdict " + (status === "no" ? "fail" :
      tight || !["estimate", "fits"].includes(status) ? "warn" : "");
    box.replaceChildren(...lines);
    box.hidden = false;
  }

  function mount({root, recommend, api, state, lock, reload}) {
    const head = element("div", null, "card-head");
    const actions = element("div", null, "head-actions");
    head.style.flexWrap = actions.style.flexWrap = "wrap";
    const quickButton = button("快速粗估", quick);
    const nativeButton = button("引擎预检", native);
    actions.append(quickButton, nativeButton);
    head.append(element("span", "显存与主存"), actions);
    const hint = element("p", "引擎预检会临时打开 GPU 上下文。结果仅对应当时的空闲显存，不会重启服务。", "plan-summary");
    const boxes = {};
    const types = ["quick", "native", "preview"];
    for (const type of types) {
      const box = boxes[type] = element("div", null, "plan-verdict");
      box.hidden = true;
      box.setAttribute("aria-live", "polite");
    }
    const undo = button("撤回上次推荐", () => commit("undo", saved.get(state().model)));
    root.replaceChildren(head, hint, boxes.quick, boxes.native, boxes.preview, undo);
    recommend.title = "预览推荐依据与差异";
    recommend.addEventListener("click", preview);
    const saved = new Map();
    const seq = {quick: 0, native: 0, preview: 0};
    let fingerprint, proposal, writing = false, checking = false;
    let delayedQuick = false;
    function sync() {
      const s = state();
      const next = JSON.stringify([s.model, s.revision, s.preview, s.engine, s.devices, s.dirty, s.switching, s.inactive]);
      if (next !== fingerprint) {
        fingerprint = next;
        proposal = null;
        for (const type of types) {
          ++seq[type];
          boxes[type].hidden = true;
          boxes[type].replaceChildren();
        }
      }
      const disabled = writing || !s.model || s.dirty || s.busy || s.switching || s.inactive || s.blocked;
      quickButton.disabled = undo.disabled = !!disabled;
      recommend.disabled = !!disabled || !!s.multi;
      nativeButton.disabled = !!disabled || checking || !!s.multi;
      nativeButton.title = s.multi ? "引擎预检仅支持明确指定的单卡，请查看逐卡说明。" : hint.textContent;
      undo.hidden = !saved.has(s.model);
      if (!disabled && delayedQuick) {
        delayedQuick = false;
        queueMicrotask(quick);
      }
      return !disabled;
    }
    function message(box, text) {
      box.hidden = false;
      box.className = "plan-verdict";
      box.textContent = text;
    }
    const send = (action, body) => api("/api/planning/" + action, body);
    async function read(type) {
      if (!sync() || (type === "native" && checking)) return;
      const model = state().model;
      const id = ++seq[type];
      const box = boxes[type];
      const manual = type === "native";
      if (manual) { checking = true; sync(); }
      if (type === "preview") proposal = null;
      message(box, manual ? "正在进行引擎预检…" : type === "quick" ? "正在粗估…" : "正在匹配历史验收记录…");
      try {
        const data = await send(type, manual ? {model, manual: true} : {model});
        sync();
        if (seq[type] !== id) return;
        if (!data?.ok) { message(box, data?.error || "读取失败，请重试。"); return; }
        if (type !== "preview") { render(box, data.plan); return; }
        if (!data.proposal) { message(box, data.message || "未找到匹配记录。"); return; }
        const p = data.proposal;
        proposal = {model, revision: data.revision};
        const current = proposal;
        box.replaceChildren(element("b", "推荐预览 · 仅影响下次启动"),
          element("div", p.source), element("div", `${p.package} · ${p.hardware} · Basalt-Ada ${p.engine}`),
          element("div", p.note));
        const list = element("ul");
        for (const row of p.changes) {
          list.append(element("li", `${names[row.field] || row.field}：${row.before ?? "未设置"} → ${row.after}`));
        }
        if (p.changes.length) {
          box.append(list, button("确认并保存差异", () => commit("apply", current), "btn small primary"));
        } else {
          box.append(element("div", "当前参数与推荐相同，无需保存。"));
        }
        box.append(button("取消", () => {
          if (proposal !== current || writing) return;
          proposal = null;
          box.hidden = true;
          box.replaceChildren();
          void send("cancel", current).catch(() => {});
        }));
        box.scrollIntoView({block: "nearest"});
      } catch {
        sync();
        if (seq[type] === id) message(box, "未取得结果，请检查连接后重试。");
      } finally {
        if (manual) checking = false;
        sync();
      }
    }
    function quick() {
      const s = state();
      if (s.switching && !writing) { delayedQuick = true; return; }
      return read("quick");
    }
    function native() { return read("native"); }
    function preview() { return read("preview"); }

    async function commit(action, ticket) {
      if (!sync() || !ticket || ticket.model !== state().model ||
          (action === "apply" && ticket !== proposal)) return;
      writing = true;
      ++seq.preview;
      lock(true);
      sync();
      let text;
      try {
        const data = await send(action, {...ticket, confirmed: true});
        if (!data?.ok) { text = data?.error || "未保存，请重新预览。"; return; }
        if (action === "apply") saved.set(ticket.model, ticket);
        else saved.delete(ticket.model);
        proposal = null;
        await reload();
        text = data.message;
      } catch {
        text = "无法确认保存状态，请刷新后核对。";
      } finally {
        writing = false;
        lock(false);
        sync();
        if (ticket.model === state().model) {
          message(boxes.preview, text);
          if (!proposal) void quick();
        }
      }
    }
    sync();
    return {sync, quick};
  }

  // Adapter to the launcher's existing run lock and automatic profile save.
  // Call from app.js after the run form exists, before binding any old plan controls.
  function mountRun({store, run, api, updateRunLock, reload, gpuEditor}) {
    return mount({
      root: document.querySelector(".plan-card"),
      recommend: document.querySelector("#run-recommend"),
      api, reload,
      lock(value) { run.busy = value; updateRunLock(); },
      state() {
        const s = store.settings || {};
        return {
          model: run.path === s.last_model ? run.path : "",
          revision: run.revision, preview: [s.preview?.models, s.preview?.engine, s.extra_args],
          engine: [s.engine_dir, store.engineVersion, s.python],
          devices: [store.hw?.gpu_view, (store.hw?.gpus || []).map(g =>
            [g.index, g.name, g.compute, g.vram_total_mib, g.vram_used_mib])],
          multi: gpuEditor.count() > 1 || s.gpu === "all",
          blocked: !!(s.gpu_error || s.profile_review?.errors?.length || s.profile_review?.launch_blockers?.length
            || gpuEditor.problem() || !document.querySelector("#run-model").value),
          dirty: run.dirty, busy: run.busy, switching: run.switching, inactive: store.page !== "run",
        };
      },
    });
  }
  window.AdaPlanning = {mount, mountRun};
})();
