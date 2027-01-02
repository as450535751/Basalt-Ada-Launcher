/* One monitor per visible launcher page. Only summaries are polled by default. */
window.createRequestMonitor = function (api) {
  const $ = (id) => document.getElementById("act-" + id);
  const labels = { queued: "排队", generating: "生成中", completed: "完成", error: "出错", unknown: "状态未知" };
  const reasons = {
    local: "仅可在本机回环地址查看请求监控。",
    starting: "引擎正在启动，等待 API 就绪。", stopping: "引擎正在停止。",
    offline: "Basalt API 离线或尚未就绪。", conflict: "未确认该端口提供 Basalt API。",
    no_panel: "API 在线。网页控制台已关闭或无法确认，请检查运行配置。",
    denied: "未获授权，请检查引擎访问凭据。", unsupported: "当前网页未提供兼容的请求监控接口。",
    changed: "服务实例已变化，正在重新确认。", large: "记录超过安全读取上限，已停止显示。",
    failed: "暂时无法读取请求监控，正在重试。", invalid: "请求标识无效。"
  };
  const detailReasons = {
    large: "这条详情超过安全读取上限。可查看其他请求。",
    unsupported: "无法解析这条详情。可刷新重试或查看其他请求。",
    failed: "这条详情暂时不可用。可刷新重试或查看其他请求。"
  };
  const historyNotes = {
    truncated: "请求体已截断，历史调用和回传不可判定。",
    missing: "引擎未提供请求体，历史调用和回传不可判定。",
    unreadable: "请求体无法解析或缺少消息，历史调用和回传不可判定。",
    partial: "仅显示部分历史，其他历史调用和回传不可判定。"
  };
  const textNotes = {
    protected: "启动器已隐藏可能含敏感信息的正文。",
    placeholder: "上游记录中只有隐藏占位符。",
    shortened: "预览已截短，字符数按原文计算。",
    pending: "请求尚未结束，完成后显示正文。",
    truncated: "引擎记录已截断，未显示不完整的正文。",
    empty: "没有可显示的正文。"
  };
  const fieldLabels = { input: "请求体", output: "回答", reasoning: "思考", response: "响应体", tools: "工具清单", tool_calls: "本次调用" };
  const timingLabels = {
    prompt_ms: "预填充耗时", prompt_n: "新处理的提示 token", prompt_per_second: "预填充速度",
    predicted_ms: "解码耗时", predicted_n: "生成 token", predicted_per_second: "解码速度",
    draft_n: "草稿 token", draft_n_accepted: "已接受的草稿 token"
  };
  const timingStats = obj => Object.entries(obj).map(([k, v]) => {
    const unit = k.endsWith("_ms") ? " ms" : k.endsWith("_per_second") ? " tok/s" : "";
    return `${timingLabels[k] ? timingLabels[k] + " · " : ""}${k}: ${v}${unit}`;
  }).join("\n");
  const requestModel = r => `请求模型：${r.model || "未提供"}`;
  const responseModel = d => `响应模型：${d.response_model || "未确认"}`;
  const recorded = (count, limited) => `已记录 ${count} 项${limited ? "，可能不完整" : ""}`;
  const sameRecord = (a, b) => a && b && ["id", "start", "path", "model"].every(k => a[k] === b[k]);
  const live = (r) => ["queued", "generating"].includes(r.state);
  const time = (v, full = false) => v == null ? "—" : new Date(v * 1000)[full ? "toLocaleString" : "toLocaleTimeString"]("zh-CN", { hour12: false });
  function duration(r) {
    if (r.seconds != null) return r.seconds < 1 ? `${Math.round(r.seconds * 1000)} ms` : `${r.seconds.toFixed(2)} s`;
    if (!live(r)) return "—";
    return r.start == null ? "进行中" : `约 ${Math.max(0, Math.floor(Date.now() / 1000 - r.start))} s`;
  }
  const stats = (obj) => Object.entries(obj).map(([k, v]) => `${k}: ${v}`).join("\n");
  let shown = false, timer, controller, generation = 0, service = "", observed = "";
  let rows = [], selected = "", detail = null, detailError = "", view = "read", filter = "all", listKey = "", unavailable = "";

  function node(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function drawList(note = unavailable) {
    const q = $("search").value.trim().toLowerCase();
    const matches = (r, f) => f === "all" || (f === "active" ? live(r) : r.state === f);
    for (const btn of $("filters").children) {
      const f = btn.dataset.filter;
      btn.setAttribute("aria-pressed", f === filter);
      btn.querySelector("b").textContent = rows.filter(r => matches(r, f)).length || "";
    }
    const visible = rows.filter(r => matches(r, filter) &&
      `${r.model} ${r.path} ${r.id} ${r.http ?? ""}`.toLowerCase().includes(q));
    const signature = JSON.stringify([visible, selected, note, rows.length]);
    if (signature === listKey) {
      for (const r of visible.filter(live)) {
        $("rows").querySelector(`[data-rid="${r.id}"] .act-duration`).textContent = duration(r);
      }
      return;
    }
    listKey = signature;
    const list = $("rows"), focus = document.activeElement?.dataset.rid, top = list.scrollTop;
    const fragment = document.createDocumentFragment();
    if (!visible.length) {
      fragment.append(node("div", "empty hint", note || (rows.length ? "没有匹配的请求" : "暂无对话请求")));
    }
    for (const r of visible) {
      const row = node("button", "act-row");
      row.dataset.rid = r.id;
      row.setAttribute("aria-pressed", selected === r.id);
      const title = node("div", "act-line");
      const state = `${labels[r.state]}${r.http ? " · " + r.http : ""}`;
      const model = node("strong", "", requestModel(r));
      model.title = model.textContent;
      title.append(model, node("span", "act-state " + r.state, state));
      const path = node("div", "act-line hint");
      path.append(node("span", "mono", r.path), node("span", "act-duration", duration(r)));
      const meta = node("div", "act-line hint");
      meta.append(node("span", "mono", r.id), node("span", "", time(r.start)));
      row.append(title, path, meta);
      fragment.append(row);
    }
    list.replaceChildren(fragment);
    list.scrollTop = top;
    if (focus) list.querySelector(`[data-rid="${focus}"]`)?.focus({ preventScroll: true });
  }

  function block(label, text, cls = "", parent = $("body")) {
    const section = node("div", "act-block " + cls);
    const body = node("div", "", text);
    section.append(node("strong", "", label), body);
    parent.append(section);
    return body;
  }

  // Only interface labels and explanations participate in launcher translation.
  function literal(tag, cls, text) {
    const value = node(tag, cls, text);
    value.translate = false;
    return value;
  }

  function textBlock(label, text, status, cls, parent) {
    const body = block(label, null, cls, parent);
    if (text && status !== "protected") body.append(literal("div", "act-text", text));
    if (textNotes[status]) body.append(node("div", "hint act-note", textNotes[status]));
  }

  function turns(items, parent) {
    for (const t of items) textBlock(`${t.role} · ${t.chars} 字符`, t.text, t.status, "act-turn", parent);
  }

  function rawBlock(label, text) {
    if (!text) return block(label, "没有可显示的完整 JSON。");
    const section = node("details", "act-block act-raw");
    const title = node("summary", "", label);
    title.append(node("span", "hint", "可能含敏感信息"));
    // Keep raw payloads out of search and copy until explicitly opened.
    section.append(title);
    section.ontoggle = () => {
      const existing = section.querySelector("pre");
      if (!section.open) existing?.remove();
      else if (section.isConnected && !existing) section.append(literal("pre", "act-raw-text", text));
    };
    $("body").append(section);
  }

  function drawDetail(note = "") {
    const d = detail;
    $("empty").hidden = !!selected;
    $("selected").hidden = !selected;
    $("empty").firstElementChild.textContent = note || "选择一条请求查看详情";
    $("id").textContent = selected;
    $("meta").textContent = d ?
      `${requestModel(d)} · ${responseModel(d)} · ${time(d.start, true)} · ${labels[d.state]} · HTTP ${d.http ?? "—"} · ${duration(d)}` :
      (selected ? detailReasons[detailError] || "正在读取详情…" : "");
    $("error").hidden = d?.state !== "error";
    $("error").textContent = d?.state === "error" ? d.error || "引擎未返回错误说明。" : "";
    $("tabs").hidden = !d;
    $("tabs").querySelector("b").textContent = d?.events.length || "";
    const top = $("body").scrollTop;
    $("body").replaceChildren();
    if (!d) return;
    for (const btn of $("tabs").children) btn.setAttribute("aria-pressed", btn.dataset.view === view);
    const historyNote = historyNotes[d.history_status];
    const toolCount = recorded(d.offered.length, d.tools_limited);
    if (historyNote) block("请求历史", historyNote);
    const clipped = d.truncated.filter(k => k !== "input" || !historyNote).map(k => fieldLabels[k]);
    if (d.shortened) clipped.push("历史条目");
    if (clipped.length) block("部分记录已截断", clipped.join("、"));
    if (view === "read") {
      turns(d.turns);
      if (!d.turns.length) block("请求", "没有可显示的文本。工具调用与结果请查看「工具活动」。");
      textBlock("回答", d.output, d.output_status, "answer");
      if (d.input_raw) rawBlock("原始请求 JSON", d.input_raw);
      if (d.reasoning_raw) rawBlock("完整思考", d.reasoning_raw);
      if (d.response_raw) rawBlock("原始响应 JSON", d.response_raw);
    } else if (view === "tools") {
      const kinds = { history: "请求历史 · 调用意图", result: "请求历史 · 客户端回传", call: "本次响应 · 调用意图", pending: "生成预览 · 尚未完成" };
      if (d.calls_limited || d.tools_limited) {
        const calls = d.events.filter(e => e.kind === "call").length;
        block("记录范围", `本次调用意图：${recorded(calls, d.calls_limited)}\n客户端工具：${toolCount}`);
      }
      for (const [i, e] of d.events.entries()) {
        const name = e.name || "名称未提供";
        const relation = e.related ? ` · 对应 #${e.related}` : (e.kind === "result" ? " · 对应调用未确认" : "");
        const result = e.kind === "result" ? (e.error ? "客户端标记出错 · 内容已隐藏" : "内容已隐藏") : stats(e.bounds);
        block(`#${i + 1}  ${kinds[e.kind]}${relation}`, `${e.read ? "读取 · " : ""}${name}${result ? "\n" + result : ""}`, e.read ? "read" : "");
      }
      if (!d.events.length && !historyNote) block("工具活动", "该记录中没有可见的工具调用或回传结果。");
      block(d.tools_limited || d.calls_limited ? "客户端提供的工具" : `客户端提供的工具 · ${toolCount}`,
        d.offered.map(t => `${t.name || "—"} · ${t.parameters} 个参数`).join("\n") || "无可见工具");
      block("如何判断", "读取按工具名称标注。调用代表模型提出的请求，回传由客户端提供；实际执行情况需在客户端核对。");
    } else if (view === "input") {
      block(d.path, `${requestModel(d)} · ${d.stream ? "流式" : "非流式"}${d.format ? " · " + d.format : ""}`);
      block("请求体", d.input_parsed ? `${d.input_size ? d.input_size + " 字符" : "JSON"} · ${d.turns.length} 个可见文本片段 · 工具${toolCount}` :
        (historyNote ? "无可显示的完整请求体。" : "无法解析，省略正文。"));
      block("生成参数", stats(d.request) || "未提供");
      turns(d.turns, block("消息预览", d.turns.length ? "" : "无可见消息", "act-preview"));
      rawBlock("原始请求 JSON", d.input_raw);
    } else {
      block(responseModel(d), d.response_parsed ? `响应体 JSON${d.response_size ? " · " + d.response_size + " 字符" : ""}` :
        (live(d) ? "等待完整响应。" : "没有可解析的完整响应体。"));
      textBlock("输出", d.output, d.output_status, "answer");
      rawBlock("原始响应 JSON", d.response_raw);
      if (d.reasoning_raw) rawBlock("完整思考", d.reasoning_raw);
      block("完成时间", time(d.end, true));
      block("首 token 延迟", `${d.first_token == null ? "未提供" : d.first_token + " s"}\n从引擎记录请求开始计时，首个片段可能是思考或工具调用，可见回答可能更晚。`);
      block("用量与计时", [stats(d.usage), timingStats(d.timings)].filter(Boolean).join("\n") || "未提供");
    }
    $("body").scrollTop = top;
  }

  function stop() {
    ++generation;
    clearTimeout(timer);
    controller?.abort();
  }

  function clearSelection(note = "") {
    selected = detailError = "";
    detail = null;
    drawDetail(note);
  }

  function reset(note = "") {
    unavailable = note;
    service = "";
    rows = [];
    $("source").textContent = "正在确认服务…";
    $("status").textContent = "";
    clearSelection();
    drawList(note);
  }

  async function poll(force = false) {
    stop();
    if (!shown || document.hidden) return;
    const round = generation;
    const request = new AbortController();
    controller = request;
    const deadline = setTimeout(() => request.abort(), 12500);
    // Leave a rejected detail closed to automatic retries, especially an oversized one.
    const fetchDetail = selected && (force || (!detailError && (!detail || live(detail))));
    const query = fetchDetail ? "?" + new URLSearchParams({ id: selected, instance: service }) : "";
    let data;
    try {
      data = await api("/api/activity" + query, undefined, request.signal);
    } catch { data = {}; }
    finally { clearTimeout(deadline); }
    if (round !== generation) return;
    if (!data?.ok || !Array.isArray(data.rows) || !data.instance) {
      const message = data?.auth ? "启动器登录已过期。" : reasons[data?.reason] || reasons.failed;
      reset(message);
      $("source").textContent = data?.port ? `API ${data.port}` : "请求监控不可用";
      if (data?.reason !== "local") timer = setTimeout(poll, data?.reason === "changed" ? 300 : 3500);
      return;
    }
    if (service && service !== data.instance) reset();
    unavailable = !data.rows.length && data.skipped ? "本次没有可显示的有效摘要。" : "";
    service = data.instance;
    const previous = rows.find(r => r.id === selected);
    rows = data.rows;
    const current = rows.find(r => r.id === selected);
    $("source").textContent = `${data.owned ? "启动器管理" : "外部服务"} · API ${data.port} · 网页 ${data.panel}`;
    $("status").textContent = `${time(Date.now() / 1000)} 更新 · 显示 ${rows.length} / ${data.total} 条` +
      (data.skipped ? ` · 跳过 ${data.skipped} 条异常记录` : "") +
      (data.capacity != null ? ` · 引擎容量 ${data.capacity}` : "");
    if (selected && (data.expired || !current)) {
      clearSelection("记录已过期或不在最近列表中");
    } else if (selected && (!sameRecord(previous, current) || (data.detail && !sameRecord(data.detail, current)))) {
      clearSelection("记录已变化，请重新选择");
    } else if (selected && fetchDetail) {
      detail = data.detail || null;
      detailError = detail ? "" : data.detail_error || "failed";
      drawDetail();
    }
    drawList();
    timer = setTimeout(poll, rows.some(live) ? 900 : 2500);
  }

  function select(rid) {
    selected = rid;
    detail = null;
    detailError = "";
    view = "read";
    drawDetail();
    drawList();
    poll();
    if (rid && matchMedia("(max-width:980px)").matches) $("selected").parentElement.scrollIntoView({ block: "nearest" });
  }

  $("rows").addEventListener("click", e => {
    const row = e.target.closest("[data-rid]");
    if (row) select(row.dataset.rid);
  });
  $("close").onclick = () => select("");
  $("refresh").onclick = () => poll(true);
  $("search").oninput = () => { $("rows").scrollTop = 0; drawList(); };
  for (const btn of $("filters").children) btn.onclick = () => {
    filter = btn.dataset.filter;
    $("rows").scrollTop = 0;
    drawList();
  };
  for (const btn of $("tabs").children) btn.onclick = () => {
    view = btn.dataset.view;
    $("body").scrollTop = 0;
    drawDetail();
  };
  function restart() {
    stop();
    filter = "all";
    $("search").value = "";
    reset();
    if (shown && !document.hidden) poll();
  }
  document.addEventListener("visibilitychange", () => { if (shown) restart(); });
  window.addEventListener("pagehide", () => { stop(); reset(); });
  window.addEventListener("pageshow", e => { if (shown && e.persisted) restart(); });
  const identity = e => [e?.instance, e?.port, e?.online, e?.panel?.port].join("|");
  return {
    show(active, engine) {
      if (shown === active) return;
      shown = active;
      observed = identity(engine);
      restart();
    },
    observe(engine) {
      if (shown && identity(engine) !== observed) {
        observed = identity(engine);
        restart();
      }
    }
  };
};
