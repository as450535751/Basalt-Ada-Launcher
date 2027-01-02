/* Basalt 启动器 · 前端 */
(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  /** 读当前主题的 CSS 变量，供 canvas 画图用 */
  function cssVar(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  const chats = window.createChatSessions();
  const store = {
    settings: {},
    engine: null,
    machine: null,
    models: [],
    engines: {},
    detect: null,
    logLines: [],
    logCursor: 0,
    page: "overview",
    lastPing: 0,
    get chat() { return chats.current; },
  };

  const PAGE_TITLES = { overview: "概览", engines: "引擎管理", models: "模型管理", run: "运行", workbenches: "Agent 工作台", chat: "对话测试", activity: "请求监控", monitor: "监测", settings: "设置" };

  /* ---------------- 基础 ---------------- */
  /** 绑定事件；元素不存在时安静跳过，避免一个缺失把后面所有绑定拖死。 */
  function on(selector, event, handler) {
    const el = $(selector);
    if (el) el.addEventListener(event, handler);
    return el;
  }

  /** 复制文本：Clipboard API → execCommand → 选中后提示手动复制 */
  async function copyText(text, okMessage, sourceEl) {
    const msg = okMessage || "已复制";
    const value = String(text || "");
    if (!value || value.includes("未设置") || value.startsWith("（")) {
      toast("没有可复制的内容", true);
      return false;
    }
    // 本机界面：让启动器直接写 Windows 剪贴板，绕开浏览器权限
    try {
      const res = await api("/api/clipboard", { text: value });
      if (res && res.ok) {
        toast(msg);
        return true;
      }
    } catch (e) { /* 远端或失败，继续 */ }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        window.focus();
        await navigator.clipboard.writeText(value);
        toast(msg);
        return true;
      }
    } catch (e) { /* 走退路 */ }
    try {
      const ta = document.createElement("textarea");
      ta.value = value;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "-1000px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, value.length);
      const ok = document.execCommand("copy");
      ta.remove();
      if (ok) {
        toast(msg);
        return true;
      }
    } catch (e) { /* 继续 */ }
    if (sourceEl) {
      try {
        if (sourceEl.select) {
          sourceEl.focus();
          sourceEl.select();
        } else {
          const range = document.createRange();
          range.selectNodeContents(sourceEl);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
        }
      } catch (e) { /* 忽略 */ }
    }
    toast("浏览器拦住了自动复制，已选中文本，按 Ctrl+C 复制", true);
    return false;
  }

  async function api(path, body, signal) {
    const headers = {};
    const opts = { headers, credentials: "same-origin", signal };
    const url = String(path).replace(/^\/+/, "");   // 走相对路径：支持 /<访问码>/ 前缀
    if (body !== undefined) {
      opts.method = "POST";
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(url, opts);
    if (resp.status === 401) {
      let data = {};
      try { data = await resp.json(); } catch { /* 忽略 */ }
      // 页面本身会被服务端挡住，这里只兜底会话过期的情况
      if (data.auth_required && !location.pathname.endsWith("/login")) {
        const next = encodeURIComponent(location.pathname + location.search);
        location.replace("login?next=" + next);
      }
      return { ok: false, auth: true, error: data.error || "需要登录" };
    }
    // 错误响应中的旧快照不能重新开放对话和测试请求。
    if (resp.status >= 400 && url.split("?")[0] === "api/state") return { ok: false };
    let data = {};
    try { data = await resp.json(); } catch { /* 空响应 */ }
    // 只有停止接口明确确认进程已退出，才可以继续切换引擎。
    if (url === "api/engine/stop" && (resp.status !== 200 || data?.ok !== true)) {
      return { ok: false, error: data?.error || "未确认引擎已停止，请刷新后再确认" };
    }
    if (!resp.ok && (url === "api/workbenches" || url.startsWith("api/workbenches/"))) {
      return { ok: false, status: resp.status, error: data?.error || "请求失败，请检查启动器连接" };
    }
    return data;
  }

  let toastTimer = null;
  function toast(message, bad = false) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.toggle("bad", !!bad);
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
  }

  function fmtBytes(n) {
    if (!n) return "—";
    const g = n / 1024 ** 3;
    if (g >= 1) return g.toFixed(2) + " GiB";
    return (n / 1024 ** 2).toFixed(1) + " MiB";
  }
  function fmtUptime(sec) {
    if (!sec) return "—";
    sec = Math.floor(sec);
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return h ? `${h} 时 ${m} 分` : (m ? `${m} 分 ${s} 秒` : `${s} 秒`);
  }
  function fmtNum(n, digits = 1) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    return Number(n).toFixed(digits).replace(/\.0+$/, "");
  }
  const STATE_TEXT = {
    idle: "未运行", starting: "启动中", ready: "服务在线", loaded: "已加载",
    stopping: "停止中", error: "出错", external: "外部服务在线", conflict: "端口冲突", checking: "检测中",
  };
  function modelState(e) {
    if (e.phase === "stopping") return "停止中";
    if (e.instance_verified === false) return "状态未确认";
    if (e.error) return e.online ? "加载失败" : "API 不可用";
    if (e.loading || e.phase === "starting") return e.online ? "加载中" : "启动中";
    return e.loaded ? e.model : serviceView.state(e) || "模型未加载";
  }

  function listenerText(e) {
    const web = store.web || {};
    const owner = e.external ? "外部 Basalt" : e.owned ? "启动器管理" : "未连接";
    const address = e.host ? `${e.host}:${e.port}` : `端口 ${e.port || "—"}`;
    const pid = e.listener_pid ? ` · PID ${e.listener_pid}` : "";
    return `${owner} · ${address}${pid} · 启动器 ${web.host || "—"}:${web.port || "—"}`;
  }

  function renderPanel(prefix, e) {
    const panel = e.panel || {};
    const link = $(`#${prefix}-panel`);
    const remote = store.web?.remote;
    const show = !!panel.available && !remote;
    link.hidden = !show;
    if (show) link.href = panel.url;
    else link.removeAttribute("href");
    $(`#${prefix}-panel-note`).textContent = panel.available
      ? `${panel.note} · ${panel.host}:${panel.port}${remote ? " · 请在服务主机打开" : ""}`
      : panel.note || "等待确认网页控制台";
  }

  // 上下文常用值；KV 按引擎的 int8 存储估算（1,056 字节/token）
  const CONTEXT_PRESETS = [8192, 16384, 32768, 65536, 131072, 196608, 262144, 524288, 1048576];
  const CONTEXT_LABELS = {
    8192: "8,192（默认）",
    16384: "16,384",
    32768: "32,768",
    65536: "65,536（64K）",
    131072: "131,072（128K）",
    196608: "196,608（192K）",
    262144: "262,144（256K）",
    524288: "524,288（512K）",
    1048576: "1,048,576（1M，模型上限）",
  };

  function fillContextSelect(sel, current) {
    if (!sel) return;
    const value = Number(current) || 131072;
    const values = new Set(CONTEXT_PRESETS);
    values.add(value);
    sel.innerHTML = "";
    [...values].sort((a, b) => a - b).forEach((v) => {
      const opt = document.createElement("option");
      opt.value = String(v);
      opt.textContent = CONTEXT_LABELS[v] || Number(v).toLocaleString();
      sel.appendChild(opt);
    });
    sel.value = String(value);
  }

  function ctxNote() {
    return "上下文与 KV 占用取决于模型架构，实际容量以引擎为准。";
  }


  /* ---------------- 主题（白天 / 夜间 / 跟随系统） ---------------- */
  const THEME_MQ = window.matchMedia("(prefers-color-scheme: dark)");

  function themeMode() {
    return (store.settings && store.settings.theme) || "auto";
  }

  function applyTheme() {
    const mode = themeMode();
    const dark = mode === "dark" || (mode === "auto" && THEME_MQ.matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    try { localStorage.setItem("basalt.theme", mode); } catch (e) {}
    renderThemePicker();
    const label = $("#st-theme-state");
    if (label) {
      const now = dark ? "夜间" : "白天";
      label.textContent = mode === "auto" ? `跟随系统 · 当前${now}` : now;
    }
  }

  /** 侧栏快捷配置与当前设置保持一致 */
  function syncQuickControls() {
    const s = store.settings || {};
    const qTheme = $("#q-theme");
    if (qTheme) {
      const v = s.theme || "auto";
      if (qTheme.value !== v) qTheme.value = v;
    }
    const qLocale = $("#q-locale");
    if (qLocale) {
      const v = s.locale || "auto";
      if (qLocale.value !== v) qLocale.value = v;
    }
  }

  /** 设置页里的外观按钮高亮 */
  function renderThemePicker() {
    const mode = themeMode();
    $$("[data-theme-opt]").forEach((btn) => {
      btn.classList.toggle("on", btn.dataset.themeOpt === mode);
    });
  }

  async function setTheme(mode) {
    const res = await api("/api/settings", { settings: { theme: mode } });
    if (!res.ok) { toast(res.error || "保存失败", true); return; }
    store.settings = res.settings;
    applyTheme();
  }

  /* ---------------- 导航 ---------------- */
  const activity = window.createRequestMonitor(api);
  const metricsView = window.createMetricsView($, t, fmtNum);
  const workbenches = window.createWorkbenchesView
    ? window.createWorkbenchesView({ api, toast, copyText, go, t, stateText: STATE_TEXT, modelState })
    : { isEnabled: () => false, sync() {}, observeEngine() {}, observeUnavailable() {}, onPage() {} };
  function go(page) {
    if (!PAGE_TITLES[page] || (page === "workbenches" && !workbenches.isEnabled())) page = "overview";
    if (store.page === "run" && page !== "run" && run.dirty) saveRunNow();
    store.page = page;
    planningPanel?.sync();
    $$(".nav-item").forEach((btn) => btn.classList.toggle("active", btn.dataset.page === page));
    $$(".page").forEach((el) => { el.hidden = el.id !== "page-" + page; });
    $("#page-title").textContent = PAGE_TITLES[page];
    if (page === "engines") loadEngines();
    if (page === "models") loadModels();
    if (page === "monitor") startMonitorLoop(); else stopMonitorLoop();
    activity.show(page === "activity", store.engine);
    if (page === "settings") { fillSettings(); loadDetect(); }
    if (page === "run" && !run.dirty && !run.switching) fillRun();
    modelTools?.sync();
    if (page === "chat") renderChatPage();
    if (page === "overview") renderOverview();
    workbenches.onPage(page);
  }
  $$(".nav-item").forEach((btn) => btn.addEventListener("click", () => { go(btn.dataset.page); location.hash = btn.dataset.page; }));

  /* ---------------- 状态轮询 ---------------- */
  let pollId = 0, polling = false;
  const serviceView = window.createServiceView(store, ({ instance, target }) => {
    // 选择时就隔离旧对话。等待确认期间写给新目标的草稿不应在轮询返回时被清掉。
    if (chats.setTarget(instance, target)) changeChat(false);
    poll();
  }, t);
  function syncService(e) {
    const prev = store.engine || {};
    store.engine = e;
    const unverifiedTarget = serviceView.observe(e, prev);
    activity.observe(e);
    workbenches.observeEngine(e);
    const switched = prev.instance !== e.instance;
    if (switched || prev.log_source !== e.log_source || prev.panel?.url !== e.panel?.url) {
      resetLogs();
    }
    if (switched || prev.model !== e.model || prev.loaded !== e.loaded || prev.loading !== e.loading ||
        prev.online !== e.online || prev.request_model !== e.request_model || prev.phase !== e.phase ||
        prev.model_state !== e.model_state || prev.target_model !== e.target_model) {
      store.ens = null;
      ensHistory.length = 0;
      ++monitorId;
      if (store.page === "monitor") { renderEngineStats(); renderExpertMap(); }
      if (switched || prev.request_model !== e.request_model) $("#dt-test-body").hidden = true;
      if (store.page === "settings" && e.instance) loadDetect();
    }
    if (!testing) $("#dt-test").disabled = !serviceView.canSend(e);
    if (chats.sync(e, unverifiedTarget)) changeChat(false);
    else {
      if (chatRequest?.reply) {
        finishChat();
        if (!chatRequest) return;  // 完成回复时已重绘。
      }
      // 连接状况变化时只重绘，不清空草稿、在途请求或已保存的历史。
      if (chats.confirmed(prev) !== chats.confirmed(e)) renderChatPage(false);
      else updateChatHeader();
    }
  }

  async function poll() {
    const id = ++pollId;
    polling = id;
    const data = await api(serviceView.path("/api/state")).catch(() => null);
    if (polling === id) polling = false;
    if (id !== pollId) return;
    if (!data?.ok || !data.engine || !data.settings) {
      syncService({ phase: "error", port: store.engine?.port || store.settings.port,
        instance_verified: false, error: "启动器连接中断" });
      workbenches.observeUnavailable(Boolean(data?.auth));
      modelTools?.observe(null);
      store.modelMeta = {};
      renderHeader();
      renderOverview();
      renderRunAddresses();
      updateRunLock();
      return;
    }
    const changed = store.settings.last_model !== data.settings.last_model ||
      store.settings.port !== data.settings.port ||
      store.settings.profile_review?.revision !== data.settings.profile_review?.revision ||
      JSON.stringify(store.settings.preview) !== JSON.stringify(data.settings.preview) ||
      ["gpu", "gpu_share", "gpu_mode", "max_running", "gpu_error"].some(k =>
        String(store.settings[k]) !== String(data.settings[k]));
    store.settings = data.settings || store.settings;
    store.web = data.web || {};
    modelTools?.observe(store.web.remote === false ? store.web.model_idle : null);
    syncService(data.engine);
    workbenches.sync(store.web, data.engine);
    store.machine = data.machine || null;
    store.engineVersion = data.engine_version || "";
    store.engineVariant = data.engine_variant || "unknown";
    const ada = data.engine_variant === "ada";
    $("#run-gpu-note").textContent = ada
      ? "Basalt-Ada 主卡需要 Ada Lovelace（算力 8.9 / sm_89）；混用其他架构副卡需确认构建支持。"
      : data.engine_variant === "official" ? "Basalt 主卡需要 Blackwell（算力 12.0 / 12.1）。"
      : "本地引擎分支未确认，请核对构建的显卡要求";
    $("#run-ada-note").hidden = !ada;
    if (store.updateTs !== data.update_checked_ts) {
      store.updateTs = data.update_checked_ts;
      if (store.page === "engines") loadEngines();
    }
    $("#eng-new").hidden = !data.engine_update_available;
    store.launcherVersion = data.launcher_version || store.launcherVersion || "";
    store.pythonEnv = data.python_env || store.pythonEnv || {};
    store.dataDir = data.data_dir || store.dataDir || "";
    store.modelMeta = data.model_meta || {};
    store.autostartInfo = data.autostart || store.autostartInfo || {};
    const phase = (data.engine || {}).phase;
    if (phase !== store.lastPhase) {
      store.lastPhase = phase;
      store.phaseSince = Date.now();
    }
    applyTheme();
    syncQuickControls();
    if (window.I18N) {
      // 只在「设置里的语言」发生变化时同步，避免每次轮询把用户刚切的语言顶回去
      const setting = (store.settings || {}).locale || "auto";
      if (setting !== store.localeSetting) {
        store.localeSetting = setting;
        const want = window.I18N.resolve(setting);
        if (want !== window.I18N.locale) window.I18N.setLocale(want);
      }
    }
    renderHeader();
    if (store.page === "overview") renderOverview();
    if (store.page === "run") {
      if (changed && !run.dirty && !run.switching && !run.busy) fillRun();
      else { renderRunAddresses(); updateRunLock(); }
    }
    if (store.page === "settings" && !store.settingsFilled) fillSettings();
  }

  function renderAbout() {
    const set = (id, text) => { const el = $(id); if (el) el.textContent = text || "—"; };
    set("#about-app", store.launcherVersion ? "v" + store.launcherVersion : "—");
    set("#about-engine", store.engineVersion ? "Basalt " + store.engineVersion : "—");
    const py = store.pythonEnv || {};
    set("#about-python", py.version ? `${py.version}（${py.source || "自动"}）` : "—");
    set("#about-data", store.dataDir || "—");
  }

  function renderHeader() {
    const e = store.engine || {};
    const names = STATE_TEXT;
    const phase = e.phase || "idle";
    const state = e.external_sleep || e.paused ? modelState(e) : names[phase] || phase;
    $("#top-state").innerHTML = `<span class="dot dot-${phase}"></span>${escapeHtml(state)}`;
    serviceView.versions(e);
    const brandVer = $("#brand-app-ver");
    if (brandVer) brandVer.textContent = store.launcherVersion || "—";
    renderAbout();
    $("#top-model").textContent = e.running || e.instance_verified === false ? modelState(e)
      : store.settings.alias || "未选择模型";
    const dot = $("#side-dot");
    dot.className = "dot dot-" + (phase === "external" ? "loaded" : phase);
    $("#side-status-main").textContent = state;
    let sub = "等待启动";
    if (phase === "loaded") sub = `API ${e.port} · ${modelState(e)}`;
    else if (phase === "starting" || phase === "ready") sub = `API ${e.port} · ${modelState(e)}`;
    else if (phase === "error" || phase === "conflict") sub = (e.error || "启动失败").slice(0, 40);
    else if (phase === "external") sub = `API ${e.port} · ${modelState(e)}`;
    else if (phase === "stopping") sub = `API ${e.port} · 停止中`;
    $("#side-status-sub").textContent = sub;
  }

  /* ---------------- 概览 ---------------- */
  // Keep missing measurements distinct from an idle card, including in totals.
  function vramReading(g) {
    const {vram_total_mib: total, vram_used_mib: used} = g;
    if (!Number.isSafeInteger(total) || total <= 0 || total >= 2 ** 33) {
      return {total: null, used: null};
    }
    return {total, used: Number.isSafeInteger(used) && used >= 0 && used <= total ? used : null};
  }

  function vramTotals(gpus) {
    const readings = gpus.map(vramReading);
    const sum = key => readings.length && readings.every(r => r[key] !== null)
      ? readings.reduce((n, r) => n + r[key], 0) : null;
    return {total: sum("total"), used: sum("used")};
  }

  function vramLabel({total, used}) {
    if (total === null) return t("未知");
    return `${used === null ? t("未知") : used.toLocaleString()} / ${total.toLocaleString()} MiB`;
  }

  function renderOverview() {
    const e = store.engine || {};
    const live = e.live || {};
    const last = e.loaded && !e.loading && live.model === e.model ? live.last || {} : {};
    const m = store.machine || {};
    const gpus = window.BasaltGpu.ordered(store.hw || m, e, store.settings);
    const phase = e.phase || "idle";
    const settings = store.settings || {};
    const port = e.running ? e.port : settings.port;
    const ctx = live.context || {};

    // —— 引擎（Basalt）：版本、进程、端口、运行时长
    const pid = e.pid ? `pid ${e.pid}` : "pid —";
    // 自己启动的引擎用启动器记录的时长；外部引擎才问 /v1/status
    const up = fmtUptime(e.uptime || live.uptime_s);
    let engineMeta;
    if (phase === "loaded") engineMeta = `运行中 · ${pid} · 已运行 ${up}`;
    else if (phase === "ready") engineMeta = `服务在线 · ${modelState(e)} · ${pid}`;
    else if (phase === "starting") {
      const secs = store.phaseSince ? Math.round((Date.now() - store.phaseSince) / 1000) : 0;
      const prog = loadProgress();
      engineMeta = `启动中${prog ? ` · ${prog}` : ""} · ${pid} · 已等待 ${secs} 秒`;
      if (secs > 180) engineMeta += "（偏久：看下面日志，内存/显存不足时会慢）";
    }
    else if (phase === "stopping") engineMeta = "正在停止…";
    else if (phase === "external") engineMeta = `外部服务在线 · ${serviceView.current(e) || modelState(e)}`
      + ((e.uptime || live.uptime_s) ? ` · 已运行 ${up}` : "");
    else if (phase === "error" || phase === "conflict") engineMeta = `${STATE_TEXT[phase]}：${e.error || "启动失败"}`;
    else if (phase === "checking") engineMeta = "正在确认服务…";
    else engineMeta = `未启动 · ${settings.lan ? "已配置局域网访问" : "仅本机"}`;
    $("#ov-engine-meta").textContent = engineMeta;
    $("#ov-ports").textContent = `API 端口 ${port} · 启动器界面 ${store.web?.port || "—"}`
      + (e.owned && port !== settings.port ? ` · 下次 API ${settings.port}` : "");
    $("#ov-listener").textContent = listenerText(e);
    renderPanel("ov", e);

    // —— 模型（Qwen）：体积、格式、上下文、量化、文件
    const meta = store.modelMeta || {};
    const modelName = e.running ? e.model : meta.alias || meta.name || "";
    const showState = e.instance_verified === false || (e.running && (!e.loaded || e.loading));
    $("#ov-model").textContent = showState ? modelState(e) : modelName || "未选择模型";
    const bits = [];
    if (showState) {
      bits.push(serviceView.hint(e));
    } else if (modelName) {
      if (meta.exists) {
        if (meta.size) bits.push(fmtBytes(meta.size));
        if (meta.version) bits.push(`格式 v${meta.version}`);
        if (!e.online) {
          const ctxN = ctx.max_positions || meta.max_context;
          if (ctxN) bits.push(`上下文 ${Number(ctxN).toLocaleString()}`);
          if (meta.kv) bits.push(`KV ${meta.kv}`);
          if (meta.vision && meta.vision !== "off") bits.push(`视觉 ${meta.vision}`);
        }
        bits.push(e.loaded ? "已加载" : "下次启动");
      } else {
        bits.push(e.external ? "已加载 · 未匹配到本地文件" : "文件不存在");
      }
    } else {
      bits.push("到「模型管理」导入 .basalt");
    }
    $("#ov-model-meta").textContent = bits.join(" · ");
    $("#ov-residents").textContent = e.online && e.loaded_models?.length > 1
      ? `${t("同时驻留")} · ${e.loaded_models.join(" / ")}` : "";
    $("#ov-capabilities").textContent = e.instance_verified !== false && e.online && e.target_model && e.model_state !== "missing"
      ? serviceView.capabilities(e) : "";
    $("#ov-model-path").textContent = e.loading || e.instance_verified === false ? "" : meta.path || "";

    $("#ov-start").disabled = !!e.running || ["conflict", "checking"].includes(e.phase) || run.busy || run.switching;
    $("#ov-stop").disabled = !stopInstance(e) || run.busy || run.switching;
    $("#ov-restart").disabled = $("#ov-stop").disabled;
    $("#ov-restart").title = `下次启动：${settings.alias || "未选择模型"} · API ${settings.port}`;

    metricsView.overview(last);

    const vram = vramTotals(gpus);
    $("#ov-vram-text").textContent = gpus.length
      ? vramLabel(vram)
        + (gpus.length > 1 ? t("· {n} 卡合计", { n: gpus.length }) : "")
      : "—";
    const bar = $("#ov-vram-bar");
    bar.parentElement.hidden = vram.used === null;
    bar.style.width = vram.used === null ? "" : (vram.used / vram.total) * 100 + "%";
    const ramTotal = (live.ram && live.ram.total_gib) || (m.ram_total ? m.ram_total / 1024 ** 3 : 0);
    const ramUsed = (live.ram && live.ram.used_gib) || (m.ram_total ? (m.ram_total - m.ram_available) / 1024 ** 3 : 0);
    $("#ov-ram-text").textContent = ramTotal ? `${fmtNum(ramUsed, 1)} / ${fmtNum(ramTotal, 1)} GiB` : "—";
    $("#ov-ram-bar").style.width = ramTotal ? Math.min(100, (ramUsed / ramTotal) * 100) + "%" : "0%";
    const gpuBox = $("#ov-gpus");
    if (gpuBox) {
      if (!gpus.length) {
        gpuBox.innerHTML = '<div class="gpu-line">没有检测到 NVIDIA 显卡</div>';
      } else {
        gpuBox.innerHTML = gpus.map((g, i) => {
          const reading = vramReading(g);
          const role = g.role;
          const cls = role ? (g.rank === 0 ? "ov-gpu-item main" : "ov-gpu-item second") : "ov-gpu-item";
          const power = (g.power_w !== undefined && g.power_w !== null)
            ? ` · ${fmtNum(g.power_w, 0)} W`
            : (g.rank === 0 && live.gpu && live.gpu.power_w ? ` · ${fmtNum(live.gpu.power_w, 0)} W` : "");
          return `<div class="${cls}">`
            + `<div class="ov-gpu-top"><span class="ov-gpu-title">`
            + (role ? `<span class="ov-gpu-role">${escapeHtml(role)}</span>` : "")
            + `${escapeHtml(g.deviceLabel)} · ${escapeHtml(g.name || "NVIDIA GPU")}</span>`
            + `<span class="ov-gpu-mem">${escapeHtml(vramLabel(reading))}</span></div>`
            + (reading.used === null ? "" :
              `<div class="bar ov-gpu-bar"><i style="width:${reading.used / reading.total * 100}%"></i></div>`)
            + `<div class="ov-gpu-stats">${fmtNum(g.temp_c, 0)}°C · GPU ${escapeHtml(t("占用"))} ${fmtNum(g.util, 0)}%${power}</div></div>`;
        }).join("");
      }
    }

    drawSpark(e.loaded && !e.loading && live.model === e.model ? e.samples || [] : []);
    renderLogPreview();
  }

  /* ---------------- 热门 .basalt 模型（魔搭） ---------------- */
  async function loadHot(force) {
    const data = await api("/api/hot-models" + (force ? "?refresh=1" : ""));
    store.hot = data;
    renderHot();
  }

  function renderHot() {
    const list = $("#hot-list");
    const state = $("#hot-state");
    const source = $("#hot-source");
    const note = $("#hot-note");
    if (!list) return;
    const data = store.hot || {};
    const requested = data.requested || data.source || "huggingface";
    source.textContent = requested === "modelscope" ? "魔搭" : "HuggingFace";

    const notes = [];
    if (data.note) notes.push(data.note);
    if (requested === "modelscope" && data.token_set === false) notes.push("还没填魔搭访问令牌，在「设置 → 模型榜单来源」里填一次");
    if (notes.length) {
      note.hidden = false;
      note.textContent = notes.join("；");
    } else {
      note.hidden = true;
    }

    if (!data.ok || data.reason === "error") {
      state.textContent = "拉取失败";
      list.innerHTML = `<div class="empty-sub">${escapeHtml(data.error || "接口暂时不可用，稍后再试")}</div>`;
      return;
    }

    const items = data.items || [];
    if (!items.length) {
      state.textContent = "没有结果";
      list.innerHTML = `<div class="empty-sub">这个来源上没搜到 .basalt 模型。</div>`;
      return;
    }

    state.textContent = data.cached ? "缓存" : "按下载量";
    list.innerHTML = items.map((it, i) => `
      <a class="hot-row" href="${escapeHtml(it.url)}" target="_blank" rel="noreferrer" title="${escapeHtml(it.id)}">
        <span class="hot-rank">${i + 1}</span>
        <span class="hot-main">
          <span class="hot-name">${escapeHtml(it.name)}</span>
          <span class="hot-sub">${escapeHtml(it.namespace)}${it.size ? " · " + fmtBytes(it.size) : ""}${it.hot ? " · 热门" : ""}</span>
        </span>
        <span class="hot-stat">↓ ${Number(it.downloads || 0).toLocaleString()} · ★ ${it.stars || 0}</span>
      </a>`).join("");
  }

  function drawSpark(samples) {
    const cv = $("#ov-spark");
    if (!cv || !cv.getContext) return;
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth || 300, h = 56;
    cv.width = w * dpr; cv.height = h * dpr;
    const ctx = cv.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);
    const vals = samples.map((s) => s.v).filter((v) => v > 0).slice(-60);
    ctx.strokeStyle = cssVar("--line", "#e7dfd3");
    ctx.lineWidth = 1;
    for (let i = 1; i <= 2; i++) {
      const y = (h / 3) * i;
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(w, y); ctx.stroke();
    }
    if (!vals.length) {
      ctx.fillStyle = cssVar("--muted-2", "#b3a89c");
      ctx.font = "11px system-ui";
      ctx.fillText(window.I18N ? window.I18N.t("还没有解码采样") : "还没有解码采样", 4, h / 2 + 4);
      return;
    }
    const max = Math.max(...vals, 1) * 1.15;
    const step = w / Math.max(vals.length - 1, 1);
    ctx.beginPath();
    vals.forEach((v, i) => {
      const x = i * step;
      const y = h - (v / max) * (h - 6) - 3;
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.strokeStyle = cssVar("--accent", "#4176e6");
    ctx.lineWidth = 1.8;
    ctx.lineJoin = "round";
    ctx.stroke();
    ctx.lineTo(w, h); ctx.lineTo(0, h); ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, cssVar("--accent-soft", "rgba(65,118,230,.18)"));
    grad.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = grad;
    ctx.fill();
  }

  /* ---------------- 日志 ---------------- */
  let logId = 0, logBusy = false, readExternal = false, logNote = "";
  function resetLogs() {
    ++logId;
    logBusy = readExternal = false;
    $("#run-log-level").value = "all";
    store.logLines = [];
    store.logCursor = 0;
    logNote = "";
    renderConsole();
    renderLogPreview();
  }

  function logPlaceholder() {
    const e = store.engine || {};
    if (logNote) return logNote;
    if (e.log_source === "external") {
      if (store.web?.remote) return "外部日志仅可在本机查看";
      if (!readExternal) return "在「运行 → 控制台日志」点击「读取外部日志」查看本实例的日志。";
    }
    return e.log_source === "none" ? e.log_note : "暂无新日志";
  }

  async function pollLogs(manual = false) {
    const e = store.engine || {};
    if (!e.instance || !e.log_source || e.log_source === "none" || (logBusy && !manual)) return;
    const external = e.log_source === "external";
    if (external && (store.web?.remote || (!manual && !readExternal))) return;
    if (external) readExternal = true;
    const id = ++logId;
    logBusy = true;
    const query = new URLSearchParams({ after: store.logCursor, instance: e.instance, external: external ? 1 : 0 });
    const data = await api(`/api/logs?${query}`).catch(() => null);
    if (id !== logId) return;
    logBusy = false;
    if (data?.ok && data.instance !== e.instance) { resetLogs(); poll(); return; }
    if (!data?.ok || data.note) {
      resetLogs();
      logNote = data?.note || "读取日志失败，请刷新重试";
    } else {
      if (data.reset) store.logLines = [];
      if (!manual && !data.reset && !data.lines.length) return;
      store.logLines = store.logLines.concat(data.lines).slice(-600);
      store.logCursor = data.next;
      logNote = "";
    }
    renderConsole();
    renderLogPreview();
  }

  function renderConsole() {
    const el = $("#run-log");
    if (!el) return;
    const e = store.engine || {};
    const external = e.log_source === "external";
    $("#run-log-state").textContent = `${e.log_note || "等待服务"} · API ${e.port || "—"}`;
    $("#run-log-refresh").textContent = external && !readExternal ? "读取外部日志" : "刷新";
    $("#run-log-refresh").disabled = !e.log_source || e.log_source === "none" || (external && store.web?.remote);
    $("#run-log-clear").disabled = $("#run-log-end").disabled = !store.logLines.length;
    if (!store.logLines.length) { el.textContent = logPlaceholder(); return; }
    const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 60;
    const level = $("#run-log-level").value;
    const lines = store.logLines.filter(({ kind }) => level === "all" || kind === "err" || (level === "warn" && kind === "warn"));
    if (!lines.length) { el.textContent = "当前筛选下没有日志"; return; }
    el.innerHTML = lines.map((line) => {
      const cls = line.kind && line.kind !== "out" ? ` class="l-${line.kind}"` : "";
      return `<span${cls}>${escapeHtml(line.text)}</span>`;
    }).join("\n");
    if (nearBottom) el.scrollTop = el.scrollHeight;
  }

  function renderLogPreview() {
    const el = $("#ov-log");
    if (!el) return;
    const lines = store.logLines.slice(-10);
    el.textContent = lines.length ? lines.map((l) => l.text).join("\n") : logPlaceholder();
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  }

  /** 从最近的日志里找引擎的“loading model weights [====>   ] 13.4/19.6 GiB”进度。 */
  function loadProgress() {
    const lines = store.logLines.slice(-80);
    for (let i = lines.length - 1; i >= 0; i--) {
      const m = /loading model weights.*?\]\s*([\d.]+)\/([\d.]+)\s*GiB/.exec(lines[i].text || "");
      if (m) return `${m[1]} / ${m[2]} GiB`;
    }
    return "";
  }

  /* ---------------- 模型管理 ---------------- */
  async function loadModels() {
    const data = await api("/api/models");
    if (!data.ok) return;
    store.models = data.models || [];
    const body = $("#md-body");
    const empty = $("#md-empty");
    body.innerHTML = "";
    empty.hidden = store.models.length > 0;

    store.models.forEach((row) => {
      const tr = document.createElement("tr");
      const tags = row.valid
        ? `<span class="tag ok">v${row.version}</span>`
        : `<span class="tag bad">无效</span>`;
      tr.innerHTML = `
        <td><div class="name">${escapeHtml(row.name)}</div>${row.valid ? "" : `<div class="path" style="color:var(--fail)">${escapeHtml(row.error || "")}</div>`}</td>
        <td>${fmtBytes(row.size)}</td>
        <td>${tags}</td>
        <td><div class="path" title="${escapeHtml(row.path)}">${escapeHtml(row.path)}</div></td>
        <td class="right"><div class="row-actions">
          <button class="mini" data-act="use" data-id="${row.id}" ${row.valid ? "" : "disabled"}>在运行页使用</button>
          <button class="mini" data-act="reveal" data-path="${escapeHtml(row.path)}">打开位置</button>
          <button class="mini" data-act="remove" data-id="${row.id}">移除</button>
        </div></td>`;
      body.appendChild(tr);
    });

    body.querySelectorAll("button[data-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const act = btn.dataset.act;
        if (act === "use") {
          await useModel(btn.dataset.id);
        } else if (act === "reveal") {
          await api("/api/models/reveal", { path: btn.dataset.path });
        } else if (act === "remove") {
          if (!confirm("从列表移除这个模型？文件不会被删除。")) return;
          const res = await api("/api/models/remove", { id: btn.dataset.id, delete_file: false });
          toast(res.message || res.error, !res.ok);
          await loadModels();
        }
      });
    });
    if (!run.switching && !run.dirty) fillRunModelOptions();
    if (store.page === "settings") fillAutoModelSelect(store.settings.auto_model || "");
  }

  async function persistCurrentModel(path, reset = false) {
    if (!path || run.switching || run.busy) return;
    const saved = reset ? run.pending : saveRunNow();
    run.switching = true;
    updateRunLock();
    try {
      if (reset) clearTimeout(planTimer);
      if (!await saved && !reset) return;
      const res = await api("/api/settings", {
        settings: { last_model: path }, reset_profile: reset,
        profile_for: run.path ?? store.settings.last_model,
        profile_revision: reset ? run.profileRevision : undefined,
      });
      if (!res.ok) { toast(res.error || "切换模型失败", true); return; }
      ++pollId;
      store.settings = res.settings;
      run.pending = Promise.resolve(true);
      run.dirty = false;
      $("#run-rec-note").hidden = true;
      fillRun();
      await poll();
      toast(reset ? "已恢复此模型参数" : `已选择 ${res.settings.alias}，当前服务不变`);
    } catch {
      toast("切换失败，请确认启动器连接", true);
    } finally {
      $("#run-model").value = run.path || "";
      run.switching = false;
      updateRunLock();
    }
  }

  async function useModel(id) {
    const m = store.models.find((x) => x.id === id);
    if (!m?.valid) return;
    go("run");
    await persistCurrentModel(m.path);
  }

  async function importModel() {
    const picked = await api("/api/models/pick", { mode: "file" });
    if (!picked.ok) return;
    if (!picked.path) return;
    const res = await api("/api/models/import", { path: picked.path });
    toast(res.message || res.error, !res.ok);
    if (res.ok) { await loadModels(); await poll(); }
  }

  /* ---------------- 运行 ---------------- */
  const run = { path: null, dirty: false, busy: false, switching: false, revision: 0,
    pending: Promise.resolve(true), baseline: {}, profileRevision: null };
  const RUN_FIELDS = [
    "#run-model", "#run-port", "#run-ctx", "#run-kv", "#run-running", "#run-vision",
    "#run-ple", "#run-spec", "#run-cache", "#run-vram", "#run-ram", "#run-extra", "#run-lan",
    "#run-kvres", "#run-gpu-mode", "#run-gpu-share", "#run-peer-reserve", "#run-resident", "#run-checkpoint", "#run-alias",
    "#run-kvres-mode", "#run-kv-pool", "#run-fit", "#run-experts", "#run-vision-gpu",
  ];

  const gpuEditor = window.BasaltGpu.mount($, schedulePlan, toast);

  function updateRunLock() {
    const locked = run.switching || run.busy;
    const e = store.engine || {};
    const valid = !!$("#run-model").value;
    const review = store.settings.profile_review;
    const blocked = !!(review?.errors?.length || review?.launch_blockers?.length);
    RUN_FIELDS.forEach((sel) => {
      const el = $(sel);
      if (el) el.disabled = locked;
    });
    $("#run-start").disabled = locked || blocked || !valid || !!e.running || ["conflict", "checking"].includes(e.phase);
    $("#run-stop").disabled = locked || !stopInstance(e);
    $("#run-restart").disabled = $("#run-stop").disabled || blocked || !valid;
    $("#run-recommend").disabled = $("#run-reset").disabled = locked || !valid;
    $("#run-key-gen").disabled = $("#run-key").disabled = locked;
    const hint = $("#run-lock-note");
    hint.hidden = !e.running;
    hint.textContent = e.external
      ? "外部服务由原程序管理。可在已加载模型间选择请求目标，空载时发送前需确认。修改参数只影响下次启动，更换端口会切换连接。"
      : "改动仅用于下次启动。点击「应用并重启」将中断当前请求，按下方选定的模型和参数重新启动。";
    RunConfig.sync(locked);
    const gpuError = gpuEditor.sync(locked);
    modelTools?.sync();
    if (!run.dirty && store.settings.gpu_error && !gpuError) {
      $("#run-gpu-status").textContent = store.settings.gpu_error;
      $("#run-gpu-status").hidden = false;
    }
    if (gpuError || (!run.dirty && store.settings.gpu_error)) {
      $("#run-start").disabled = $("#run-restart").disabled = $("#run-recommend").disabled = true;
    }
    planningPanel?.sync();
  }

  function fillRunModelOptions() {
    const sel = $("#run-model");
    if (!sel) return;
    const current = store.settings.last_model || "";
    sel.innerHTML = "";
    const placeholder = new Option(store.models.length ? "请选择有效模型" : "还没有模型，请先导入", "");
    placeholder.disabled = true;
    sel.add(placeholder);
    store.models.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.path;
      opt.textContent = `${m.name} · ${m.valid ? fmtBytes(m.size) : "无效"}`;
      opt.disabled = !m.valid;
      if (m.valid && m.path === current) opt.selected = true;
      sel.appendChild(opt);
    });
    if (!store.models.some(m => m.valid && m.path === current)) sel.value = "";
  }

  function fillRun() {
    fillRunModelOptions();
    const s = store.settings;
    run.path = s.last_model || "";
    $("#run-port").value = s.profile_review?.port_unresolved ? "" : s.port;
    $("#run-alias").value = s.alias || "";
    fillContextSelect($("#run-ctx"), s.max_context ?? 131072);
    $("#run-ctx-note").textContent = ctxNote($("#run-ctx").value);
    $("#run-kv").value = s.kv ?? "";
    RunConfig.fill(s);
    $("#run-ple").value = s.ple_io ?? "";
    $("#run-spec").value = s.spec ?? "";
    $("#run-vram").value = s.vram_reserve_mib ?? "";
    $("#run-ram").value = s.ram_reserve_mib ?? "";
    $("#run-checkpoint").value = s.checkpoint_pool_mib ?? "";
    $("#run-cache").value = s.expert_cache ?? "";
    $("#run-extra").value = s.extra_args || "";
    $("#run-peer-reserve").value = s.peer_reserve_mib ?? "";
    $("#run-resident").value = s.resident_budget_gib ?? "";
    gpuEditor.refresh(store.hw || store.machine, s, true);
    $("#run-lan").checked = !!s.lan;
    run.baseline = collectRunSettings();
    run.profileRevision = s.profile_review?.revision;
    for (const key of Object.keys(s.gpu_errors || {})) run.baseline[key] = null;
    runBadge("按模型自动保存");
    renderRunAddresses();
    renderConsole();
    updateRunLock();
    loadRunPlan();
  }

  function collectRunSettings() {
    const optional = sel => $(sel).value === "" ? null : Number($(sel).value);
    return {
      ...RunConfig.values(),
      ...gpuEditor.collect(),
      alias: $("#run-alias").value.trim(),
      port: Number($("#run-port").value),
      max_context: Number($("#run-ctx").value),
      kv: $("#run-kv").value,
      ple_io: $("#run-ple").value,
      vram_reserve_mib: optional("#run-vram"),
      ram_reserve_mib: optional("#run-ram"),
      checkpoint_pool_mib: optional("#run-checkpoint"),
      expert_cache: $("#run-cache").value.trim(),
      extra_args: $("#run-extra").value || "",
      lan: $("#run-lan").checked,
    };
  }

  function renderRunAddresses() {
    const e = store.engine || {};
    const s = store.settings;
    const nextPort = s.profile_review?.port_unresolved ? null : s.port;
    const port = e.running ? e.port : nextPort;
    const ui = store.web?.port;
    $("#run-service-state").textContent = e.external_sleep || e.paused ? modelState(e) : STATE_TEXT[e.phase] || "未启动";
    $("#run-current").textContent = `API ${port || "—"} · ` + (e.running
      ? (e.error || serviceView.current(e) || modelState(e)) : (e.error || (e.phase === "checking" ? "正在检测" : "等待启动")));
    $("#run-next").textContent = s.alias || "未选择模型";
    $("#run-next-meta").textContent = s.profile_review?.errors?.length || s.profile_review?.launch_blockers?.length
      ? "配置未通过，请检查启动配置预览"
      : `API ${s.port} · 上下文 ${Number(s.max_context).toLocaleString()} · ${s.kv || "默认 KV"} · spec ${s.spec ?? "默认"}`;
    $("#run-source").textContent = s.profile_source + (s.profile_modified ? " · 已自定义" : "")
      + (s.suggested_port ? ` · 部署端口 ${s.suggested_port}` : "");
    RunConfig.render(s);
    $("#run-preview").textContent = s.preview ? JSON.stringify(s.preview, null, 2)
      : s.gpu_error || (s.last_model ? "存在未支持或有歧义的配置，已阻止生成。" : "选择模型后预览");
    $("#run-preview-extra").textContent = s.extra_args ? "附加参数：" + s.extra_args : "";
    $("#run-active-details").hidden = !e.active_config;
    $("#run-active").textContent = e.active_config ? JSON.stringify(e.active_config, null, 2) : "";
    const next = s.next_panel || {};
    $("#run-next-panel").textContent = "下次网页控制台 · " + (next.error || (next.mode === "off" ? "关闭"
      : `${next.mode === "split" ? "独立端口" : "与 API 共用端口"} ${next.host}:${next.port}`));
    $("#run-next-url").textContent = nextPort ? `http://127.0.0.1:${nextPort}/v1` : "—";
    $("#run-address-title").textContent = e.online ? "当前模型接口" : "API 未就绪";
    $("#run-listener").textContent = listenerText(e);
    $("#run-launcher-url").textContent = store.web?.url || "—";
    $("#run-panel-url").textContent = e.panel?.url || "—";
    renderPanel("run", e);
    $("#run-ui-port").textContent = ui || "—";
    // 空闲时保留旧版的预填与复制功能，冲突、启动或停止过程中不提供可用地址。
    const idle = e.phase === "idle" && !!nextPort;
    const apiUrl = e.api_url || (idle ? $("#run-next-url").textContent : "");
    if (idle) $("#run-address-title").textContent = "待启动接口 · 当前离线";
    $("#run-openai").textContent = apiUrl || "—";
    $("#run-api-port").textContent = String(port || "—");
    $("#run-anthropic").textContent = apiUrl ? `${apiUrl}/messages` : "—";
    $("#run-model-name").textContent = (e.instance_verified !== false && e.request_model) || (idle && s.alias) || "—";
    $("#run-lan-url").textContent = e.lan_urls?.[0] || "—";
    $$("#page-run [data-copy]").forEach(btn => {
      btn.disabled = $(`#${btn.dataset.copy}`).textContent === "—";
    });
    // 显示「已保存」的 Key；引擎在跑时它可能还是启动时的旧值，不覆盖用户输入
    const key = s.api_key || "";
    const keyInput = $("#run-key");
    if (keyInput && document.activeElement !== keyInput && keyInput.value !== key) {
      keyInput.value = key;
    }
    const keyNote = $("#run-key-note");
    if (keyNote) {
      const stale = e.key_changed;
      keyNote.hidden = !stale;
      keyNote.textContent = stale ? "引擎正在使用启动时的 Key，保存后重启引擎生效" : "";
    }
  }

  function stopInstance(e) {
    // 健康检查失败时仍可手动停止启动器持有的进程。
    if (e?.owned !== true || e.external || e.phase === "stopping") return "";
    return typeof e.instance === "string" && e.instance.trim() ? e.instance : "";
  }

  async function engineAction(action) {
    // 保存、轮询或请求传输期间，别的页面可能已经重启了引擎。
    const instance = stopInstance(store.engine);
    if (run.switching || run.busy || (action !== "start" && !instance)) return;
    run.busy = true;
    try {
      const saved = action === "stop" ? Promise.resolve(true) : saveRunNow();
      updateRunLock();
      if (!await saved) return;
      const path = store.settings.last_model || "";
      if (action !== "stop" && !store.models.some(m => m.path === path && m.valid)) {
        toast("请先选择有效的 .basalt 模型", true); return;
      }
      const body = { path, instance: action === "start" ? store.engine?.instance : instance };
      if (action !== "stop") {
        const s = store.settings;
        if (!s.preview || !s.profile_review?.revision || s.profile_review.errors.length || s.profile_review.launch_blockers?.length) {
          toast(s.profile_review?.errors?.[0] || s.profile_review?.launch_blockers?.[0] || "请检查运行页的配置差异", true);
          go("run");
          return;
        }
        if (action === "restart" && instance !== stopInstance(store.engine)) {
          toast("引擎实例已变化，请刷新后再确认", true);
          return;
        }
        if (!RunConfig.confirmStart(s, store.engine, action === "restart")) return;
        body.confirmed_revision = s.profile_review.revision;
        RunConfig.checkError("");
      }
      const res = await api("/api/engine/" + action, body);
      toast(res.message || res.error, !res.ok);
      if (!res.ok && action !== "stop") RunConfig.checkError(res.error || res.message);
      if (!res.ok && res.prepare_runtime && !store.web?.remote) {
        go("engines");
        runtimeMessage(res.error);
      }
      if (res.ok) {
        syncService({ phase: "checking", port: store.settings.port });
        renderRunAddresses();
        renderOverview();
      }
      await poll();
    } catch {
      toast("请求失败，请检查启动器连接", true);
    } finally {
      run.busy = false;
      updateRunLock();
      if (store.page === "overview") renderOverview();
    }
  }

  const startEngine = () => engineAction("start");
  const restartEngine = () => engineAction("restart");
  const stopEngine = () => engineAction("stop");

  /* ---------------- 对话（性能自测） ---------------- */
  /** 极简 Markdown：先转义再处理粗体/行内代码/标题行，够看就行。 */
  function mdLite(text) {
    return escapeHtml(text)
      .replace(/^#{1,6}\s+(.+)$/gm, '<div class="md-h">$1</div>')
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/`([^`]+)`/g, "<code>$1</code>");
  }

  // 以本次请求对象判断归属：即使切回同一对话，旧请求也不能写入消息或释放新请求。
  let chatRequest = null;
  // 无正文时只在当前页面显示本轮输入、提示和计时，不写入会话或后续请求。
  let emptyReply = null;
  function changeChat(focus) {
    // 释放浏览器连接。服务端仍可能完成生成，因此收到响应时也要检查请求对象。
    chatRequest?.controller.abort();
    chatRequest = null;
    emptyReply = null;
    $("#chat-text").value = "";
    renderChatPage(focus);
  }

  function renderChatSessions() {
    const select = $("#chat-session");
    select.replaceChildren();
    if (store.chat.id === null) select.add(new Option("新对话", ""));
    for (const c of chats.choices()) {
      select.add(new Option(`#${c.id} · ${new Date(c.updated).toLocaleString()}`, String(c.id)));
    }
    select.value = store.chat.id ?? "";
  }

  /** 采样参数的偏好记在 localStorage，刷新不用每次重设。 */
  function saveChatOpts() {
    try {
      localStorage.setItem("basalt.chatOpts", JSON.stringify({
        temp: $("#chat-temp").value,
        maxtok: $("#chat-maxtok").value,
        effort: $("#chat-effort").value,
      }));
    } catch { /* 忽略 */ }
  }

  function restoreChatOpts() {
    try {
      const raw = localStorage.getItem("basalt.chatOpts");
      if (!raw) return;
      const opts = JSON.parse(raw);
      if (opts.temp !== undefined) $("#chat-temp").value = opts.temp;
      if (opts.maxtok !== undefined) $("#chat-maxtok").value = opts.maxtok;
      if (opts.effort !== undefined) $("#chat-effort").value = opts.effort;
    } catch { /* 忽略 */ }
  }

  function updateChatHeader() {
    const e = store.engine || {};
    const label = e.instance_verified === false ? modelState(e)
      : e.running ? e.request_model || modelState(e) : "引擎未运行";
    $("#chat-model").textContent = `${label} · API ${e.port || "—"}`;
    $("#chat-hint").textContent = serviceView.hint(e);
    const confirmed = chats.confirmed(e);
    $("#chat-send").disabled = !!chatRequest || !confirmed || !serviceView.canSend(e);
    $("#chat-session").disabled = !confirmed || $("#chat-session").length < 2;
    const empty = !chatRequest && !emptyReply && !store.chat.messages.length;
    $("#chat-new").disabled = !confirmed || chats.singleTurn || empty;
    $("#chat-clear").disabled = empty;
    $("#chat-storage").textContent = e.instance_verified === false ? "无法确认服务实例，暂不可发送。" : chats.singleTurn
      ? "无法确认服务进程。仅发送本次输入，不保存对话。"
      : e.request_model && !store.chat.instance ? "无法确认服务实例，暂不可发送。"
      : chats.memoryOnly ? "浏览器存储不可用，刷新后对话可能丢失。" : "";
  }

  function renderChatPage(focus = true) {
    renderChatSessions();
    updateChatHeader();
    renderChat();
    renderChatStats();
    if (focus && chats.confirmed(store.engine)) $("#chat-text").focus();
  }

  function renderChat() {
    const log = $("#chat-log");
    if (!log) return;
    if (store.chat.instance && !chats.confirmed(store.engine)) {
      const notice = document.createElement("div");
      notice.className = chatRequest ? "chat-empty pending" : "chat-empty";
      notice.textContent = "状态未确认";
      log.replaceChildren(notice);
      return;
    }
    const messages = store.chat.messages.concat(emptyReply?.messages || []);
    if (chatRequest) messages.push({ role: "user", content: chatRequest.text });
    log.innerHTML = "";
    if (!messages.length) {
      log.innerHTML = `<div class="chat-empty">发一条消息试试。回复下方会显示本次请求的预填充、解码和首 token 计时。</div>`;
      return;
    }
    messages.forEach((m) => {
      const div = document.createElement("div");
      div.className = "msg " + (m.role === "user" ? "user" : (m.error ? "err" : "bot"));
      if (m.role === "assistant" && !m.error) div.innerHTML = mdLite(m.content.trim());
      else div.textContent = m.content.trim();
      if (m.meta) {
        const meta = document.createElement("div");
        meta.className = "msg-meta";
        meta.textContent = metricsView.displayMeta(m.meta);
        div.appendChild(meta);
      }
      log.appendChild(div);
    });
    if (chatRequest) {
      const pending = document.createElement("div");
      pending.className = "msg bot pending";
      pending.textContent = "生成中…";
      log.appendChild(pending);
    }
    log.scrollTop = log.scrollHeight;
  }

  function renderChatStats() {
    const strip = $("#chat-stats");
    if (!strip) return;
    const last = chats.confirmed(store.engine) ? emptyReply?.last || store.chat.last : null;
    if (!last) {
      strip.hidden = true;
      strip.querySelectorAll("b").forEach(el => { el.textContent = "—"; });
      $("#chat-ctx").hidden = true;
      $("#chat-ctx").textContent = "";
      return;
    }
    strip.hidden = false;
    const u = last.usage || {};
    metricsView.chatStats(last);
    const vals = store.chat.decode.filter((v) => Number.isFinite(v) && v > 0);
    $("#cs-avg").textContent = vals.length
      ? `${fmtNum(vals.reduce((a, b) => a + b, 0) / vals.length)} / ${fmtNum(Math.max(...vals))} tok/s`
      : "—";

    // 上下文用量：让“长对话”看得见
    const live = (store.engine || {}).live || {};
    const maxCtx = (live.context || {}).max_positions || store.modelMeta?.max_context || 0;
    const used = Number.isSafeInteger(u.prompt_tokens) && Number.isSafeInteger(u.completion_tokens)
      ? u.prompt_tokens + u.completion_tokens : 0;
    const pct = maxCtx ? (used / maxCtx) * 100 : 0;
    const ctxEl = $("#chat-ctx");
    if (used && maxCtx) {
      ctxEl.hidden = false;
      ctxEl.innerHTML = `上下文 ${used.toLocaleString()} / ${Number(maxCtx).toLocaleString()}（${pct.toFixed(1)}%）`
        + (last.truncated ? ` · <span class="warn">⚠ 输出被 max_tokens 截断</span>` : "");
    } else {
      ctxEl.hidden = true;
    }
  }

  async function sendChat() {
    if (chatRequest) return;
    const text = $("#chat-text").value.trim();
    if (!text) return;
    const e = store.engine || {};
    if (!chats.confirmed(e)) { toast("请先在运行页确认服务和模型", true); return; }
    if (!serviceView.canSend(e)) { toast(serviceView.hint(e), true); return; }
    if (!serviceView.confirmRequest(e)) return;

    if (chats.singleTurn) chats.select(null);
    const request = { text, controller: new AbortController() };
    emptyReply = null;
    chatRequest = request;
    $("#chat-text").value = "";
    renderChatPage(false);

    const body = {
      model: e.request_model,
      instance: e.instance,
      allow_load: !e.loaded,
      messages: store.chat.messages.filter(m => !m.error).map(({ role, content }) => ({ role, content }))
        .concat({ role: "user", content: text }),
      max_tokens: Number($("#chat-maxtok").value) || 2048,
      temperature: Number($("#chat-temp").value),
      effort: $("#chat-effort").value,
    };
    const res = await api("/api/chat", body, request.controller.signal)
      .catch(err => ({ ok: false, error: "请求失败：" + err }));
    if (chatRequest !== request) return;
    request.reply = res || {};
    request.maxTokens = body.max_tokens;
    finishChat();
    poll();
  }

  function finishChat() {
    // 按需加载期间先等状态轮询确认目标；若目标发生变化，changeChat 会丢弃待处理结果。
    if (!chats.confirmed(store.engine) || !serviceView.canSend(store.engine)) return;
    const { text, reply: res, maxTokens } = chatRequest;
    chatRequest = null;
    try {
      if (!res.ok) throw new Error(res.error || "请求失败");
      const answer = typeof res.text === "string" ? res.text : "";
      const t = res.timings || {};
      const u = res.usage || {};
      const meta = metricsView.chatMeta(res, u);
      const last = { timings: t, usage: u, truncated: res.truncated,
        instance: store.chat.instance, model: store.chat.model };
      const question = { role: "user", content: text };
      // 旧接口在正文为空时可能把同一段推理同时放进 text 和 reasoning。
      if (!answer.trim() || res.reasoning_only || answer === res.reasoning) {
        const notice = res.reasoning_only || res.reasoning ? "（这次只有思考内容，没有正文）" : "（空回复）";
        emptyReply = { last, messages: [question, { role: "assistant", content: notice, error: true, meta }] };
        return;
      }
      store.chat.messages.push(question, { role: "assistant", content: answer, meta });
      store.chat.last = last;
      if (res.truncated) {
        toast(`输出被 ${maxTokens} tokens 截断：把「最大输出」调大，或补一句「继续」`, true);
      }
      if (t.decode_tps) store.chat.decode.push(t.decode_tps);
      if (store.chat.decode.length > 50) store.chat.decode.shift();
    } catch (err) {
      // 错误和对应输入只显示，不自动重发。
      store.chat.messages.push({ role: "user", content: text, error: true },
        { role: "assistant", content: err.message, error: true });
      toast(err.message, true);
    } finally {
      if (!emptyReply) chats.commit();
      renderChatPage(false);
    }
  }

  /* ---------------- 检测 ---------------- */
  /* ---------------- 占用预估（运行页顶部） ---------------- */
  let planTimer = null, planningPanel, modelTools;
  function loadRunPlan() { return planningPanel?.quick(); }

  function runBadge(text, error = false) {
    $("#run-saved").textContent = text;
    $("#run-saved").dataset.error = String(error);
  }

  function schedulePlan() {
    clearTimeout(planTimer);
    run.dirty = true;
    ++run.revision;
    $("#run-ctx-note").textContent = ctxNote($("#run-ctx").value);
    updateRunLock();
    runBadge("等待保存…");
    planTimer = setTimeout(saveRunNow, 450);
  }

  function saveRunNow() {
    clearTimeout(planTimer);
    if (!run.dirty) return run.pending;
    const invalid = RUN_FIELDS.map($).find(el => !el.validity.valid);
    const gpuError = gpuEditor.problem();
    if (gpuError || invalid || Number($("#run-port").value) === store.web?.port) {
      const error = gpuError || (invalid ? "参数超出范围或未填完整" : "API 端口与启动器界面冲突");
      runBadge("未保存 · " + error, true);
      if (run.busy || run.switching) toast(error, true);
      return Promise.resolve(false);
    }
    const revision = run.revision;
    const profile = run.path;
    const snapshot = collectRunSettings();
    runBadge("正在保存…");
    run.pending = run.pending.then(async () => {
      const settings = Object.fromEntries(Object.entries(snapshot).filter(([k, v]) => v !== run.baseline[k]));
      if (Object.keys(settings).length) {
        const res = await api("/api/settings", { settings, profile_for: profile, profile_revision: run.profileRevision });
        if (!res.ok) throw new Error(res.error || "自动保存失败");
        ++pollId;
        store.settings = res.settings;
        if (!store.engine?.owned && store.engine?.port !== res.settings.port) {
          syncService({ phase: "checking", port: res.settings.port });
          renderHeader();
          renderRunAddresses();
          updateRunLock();
          updateChatHeader();
          if (store.page === "overview") renderOverview();
        }
        run.baseline = snapshot;
        run.profileRevision = res.settings.profile_review?.revision;
      }
      if (revision === run.revision) {
        if (!snapshot.alias && store.settings.alias) {
          $("#run-alias").value = run.baseline.alias = store.settings.alias;
        }
        run.dirty = false;
        runBadge("已自动保存 " + new Date().toLocaleTimeString("zh-CN", { hour12: false }));
        renderRunAddresses();
        updateRunLock();
        if (!run.switching && !run.busy) {
          poll();
          loadRunPlan();
        }
      }
      return true;
    }).catch(err => {
      runBadge("未保存 · " + err.message, true);
      toast(err.message, true);
      return false;
    });
    return run.pending;
  }

  /* ---------------- 监测（硬件 + 引擎） ---------------- */
  let monitorTimer = null;
  const ensHistory = [];
  let monitorId = 0;
  /* 六个硬件指标的折线图历史（后台每 3 秒采一次，切到监测页就有曲线） */
  const hwHistory = { cpu: [], mem: [], diskio: [], net: [], gpu: [], vram: [], gpuById: {} };
  let hwSampleAt = 0;
  const HW_SAMPLES = 120;

  function pushSample(key, value) {
    const arr = hwHistory[key];
    arr.push(Number.isFinite(value) ? value : 0);
    while (arr.length > HW_SAMPLES) arr.shift();
  }

  const HW_GPU_COLORS = ["--accent", "--warn", "--ok", "--seg-ram"];

  function gpuChartColor(i) {
    return cssVar(HW_GPU_COLORS[i % HW_GPU_COLORS.length], "#4176e6");
  }

  function gpuHistory(id) {
    const key = String(id);
    if (!hwHistory.gpuById[key]) hwHistory.gpuById[key] = { load: [], vram: [] };
    return hwHistory.gpuById[key];
  }

  function sampleHw(hw) {
    if (!hw) return;
    const now = Date.now();
    if (now - hwSampleAt < 900) return;
    hwSampleAt = now;
    pushSample("cpu", Number((hw.cpu || {}).usage) || 0);
    pushSample("mem", Number((hw.memory || {}).percent) || 0);
    const disk = hw.disk || {};
    pushSample("diskio", (Number(disk.read_mbps) || 0) + (Number(disk.write_mbps) || 0));
    const net = hw.net || {};
    pushSample("net", (Number(net.down_mbps) || 0) + (Number(net.up_mbps) || 0));
    const gpus = (hw.gpus || []).slice()
      .sort((a, b) => Number(a.index ?? 0) - Number(b.index ?? 0));
    const seen = new Set();
    gpus.forEach((g, i) => {
      const key = String(g.index ?? i);
      seen.add(key);
      const h = gpuHistory(key);
      h.load.push(Math.max(0, Math.min(100, Number(g.util) || 0)));
      const {used} = vramReading(g);
      h.vram.push(used === null ? null : used / 1024);
      while (h.load.length > HW_SAMPLES) h.load.shift();
      while (h.vram.length > HW_SAMPLES) h.vram.shift();
    });
    Object.keys(hwHistory.gpuById).forEach((k) => {
      if (!seen.has(k)) delete hwHistory.gpuById[k];
    });
  }

  async function refreshHw() {
    const hw = await api("/api/hw");
    if (!hw || !hw.ok) return;
    store.hw = hw;
    sampleHw(hw);
    if (store.page === "overview") renderOverview();
    if (store.page === "monitor") renderMonitor();
    if (store.page === "run") {
      gpuEditor.refresh(hw, store.settings, false);
      updateRunLock();
    }
  }

  function startMonitorLoop() {
    stopMonitorLoop();
    renderEngineStats();
    renderExpertMap();
    loadMonitor();
    monitorTimer = setInterval(() => {
      if (!document.hidden && store.page === "monitor") loadMonitor();
    }, 2000);
  }

  function stopMonitorLoop() {
    ++monitorId;
    store.ens = null;
    if (monitorTimer) clearInterval(monitorTimer);
    monitorTimer = null;
  }

  async function loadMonitor() {
    const id = ++monitorId;
    if (!store.hw) await refreshHw();
    const ens = await api(serviceView.path("/api/engine-stats")).catch(() => null);
    if (id !== monitorId) return;
    const e = store.engine || {};
    if (ens?.ok && ens.instance === e.instance && ens.model === e.model && ens.loaded === e.loaded &&
        ens.port === e.port && (!ens.status || ens.status.model === e.model)) {
      store.ens = ens;
      const tps = metricsView.liveDecode(ens.metrics);
      if (!ens.metrics || !e.online || !e.loaded || e.loading) ensHistory.length = 0;
      else if (tps > 0) {
        ensHistory.push(tps);
        if (ensHistory.length > 60) ensHistory.shift();
      }
    } else {
      store.ens = null;
      ensHistory.length = 0;
      if (!polling) poll();
    }
    renderMonitor();
  }

  /** 取翻译并替换 {name} 占位符 */
  function t(key, vars) {
    let out = key;
    try {
      if (window.I18N && typeof window.I18N.t === "function") {
        out = window.I18N.t(key) || key;
      }
    } catch (e) {
      out = key;
    }
    if (vars) {
      Object.keys(vars).forEach((name) => {
        out = out.split("{" + name + "}").join(String(vars[name]));
      });
    }
    return out;
  }

  function renderMonitor() {
    const hw = store.hw || {};
    const cpu = hw.cpu || {};
    const mem = hw.memory || {};
    const disk = hw.disk || {};
    const net = hw.net || {};
    const gpus = window.BasaltGpu.ordered(hw, store.engine, store.settings);

    if (cpu.usage !== undefined) {
      $("#hw-cpu").textContent = fmtNum(cpu.usage, 0);
      $("#hw-cpu-bar").style.width = Math.min(100, cpu.usage) + "%";
      $("#hw-cpu-meta").textContent = t("{c} 核 / {t} 线程", { c: cpu.cores || "?", t: cpu.threads || "?" });
      $("#hw-cpu-foot").textContent = `${cpu.name || "CPU"}${cpu.freq_mhz ? ` · 当前 ${cpu.freq_mhz} MHz` : ""}`;
    }

    if (mem.total) {
      $("#hw-mem").textContent = fmtNum(mem.percent, 0);
      $("#hw-mem-bar").style.width = Math.min(100, mem.percent || 0) + "%";
      $("#hw-mem-meta").textContent = fmtBytes(mem.total);
      const mods = (mem.modules || [])
        .map((m) => `${m.size_gib} GiB${m.speed ? ` ${m.speed} MT/s` : ""}`)
        .join(" + ");
      $("#hw-mem-foot").textContent = t("已用 {u} · 可用 {f}", {
        u: fmtBytes(mem.used), f: fmtBytes(mem.available),
      }) + (mods ? ` · ${mods}` : ` · ${t("内存条信息读取中…")}`);
    }

    if (disk.total) {
      $("#hw-disk").textContent = fmtNum(disk.percent, 0);
      $("#hw-disk-bar").style.width = Math.min(100, disk.percent || 0) + "%";
      $("#hw-disk-meta").textContent = disk.drive || "C:";
      $("#hw-disk-foot").textContent = t(
        "{u} 已用 / {t} · 剩余 {f} · 读 {r} MB/s · 写 {w} MB/s", {
          u: fmtBytes(disk.used), t: fmtBytes(disk.total), f: fmtBytes(disk.free),
          r: fmtNum(disk.read_mbps, 1), w: fmtNum(disk.write_mbps, 1),
        });
    }

    if (net.available === false) {
      $("#hw-net").textContent = "—";
      $("#hw-net-meta").textContent = "需要 psutil";
      $("#hw-net-foot").textContent = "装好 psutil 后这里会显示网卡吞吐";
    } else {
      const down = Number(net.down_mbps) || 0;
      const up = Number(net.up_mbps) || 0;
      const total = down + up;
      const peak = Math.max(...hwHistory.net, 0.05) * 1.15;
      $("#hw-net").textContent = total >= 1 ? total.toFixed(1) : total.toFixed(2);
      $("#hw-net-bar").style.width = Math.min(100, (total / peak) * 100) + "%";
      $("#hw-net-meta").textContent = t("↓ {d} · ↑ {u} MB/s", {
        d: down.toFixed(2), u: up.toFixed(2),
      });
      $("#hw-net-foot").textContent = t("累计 ↓ {d} · ↑ {u} · 峰值 {p} MB/s", {
        d: fmtBytes(net.total_down), u: fmtBytes(net.total_up), p: peak.toFixed(1),
      });
    }

    const loadBox = $("#hw-gpu-load-list");
    const vramBox = $("#hw-gpu-vram-list");
    if (gpus.length) {
      const {total} = vramTotals(gpus);
      $("#hw-gpu-meta").textContent = gpus.length > 1
        ? t("{n} 张卡", { n: gpus.length })
        : (gpus[0].name || "GPU");
      $("#hw-vram-meta").textContent = total === null ? t("未知") :
        t(gpus.length > 1 ? "合计 {x} GiB" : "总共 {x} GiB", { x: (total / 1024).toFixed(1) });
      if (loadBox) {
        loadBox.innerHTML = gpus.map((g, i) => {
          const role = g.role;
          const cls = g.rank === 0 ? "main" : (role ? "second" : "");
          const util = Math.max(0, Math.min(100, Number(g.util) || 0));
          const foot = t("{temp}°C · {pw}/{pl} W", {
            temp: fmtNum(g.temp_c, 0), pw: fmtNum(g.power_w, 0), pl: fmtNum(g.power_limit_w, 0),
          }) + (g.clock_mhz ? ` · ${g.clock_mhz} MHz` : "");
          return `<div class="hw-gpu-item ${cls}"><div class="hw-gpu-item-head">`
            + `<span class="hw-gpu-name"><i class="hw-gpu-dot" style="background:${gpuChartColor(i)}"></i>`
            + (role ? `<span class="ov-gpu-role">${escapeHtml(role)}</span>` : "")
            + `${escapeHtml(g.deviceLabel)} · ${escapeHtml(g.name || "NVIDIA GPU")}</span>`
            + `<b class="hw-gpu-val">${fmtNum(util, 0)}<i>%</i></b></div>`
            + `<div class="bar"><i style="width:${util}%;background:${gpuChartColor(i)}"></i></div>`
            + `<div class="hw-gpu-sub">${escapeHtml(foot)}</div></div>`;
        }).join("");
      }
      if (vramBox) {
        vramBox.innerHTML = gpus.map((g, i) => {
          const role = g.role;
          const cls = g.rank === 0 ? "main" : (role ? "second" : "");
          const {total, used} = vramReading(g);
          const pct = used === null ? null : (used / total) * 100;
          const foot = pct === null ? `${t("占用")} · ${t("未知")}` : t("空闲 {f} GiB · 占用 {p}%", {
            f: ((total - used) / 1024).toFixed(1), p: pct.toFixed(0),
          });
          return `<div class="hw-gpu-item ${cls}"><div class="hw-gpu-item-head">`
            + `<span class="hw-gpu-name"><i class="hw-gpu-dot" style="background:${gpuChartColor(i)}"></i>`
            + (role ? `<span class="ov-gpu-role">${escapeHtml(role)}</span>` : "")
            + `${escapeHtml(g.deviceLabel)} · ${escapeHtml(g.name || "NVIDIA GPU")}</span>`
            + `<b class="hw-gpu-val">${used === null ? escapeHtml(t("未知")) : (used / 1024).toFixed(1)}`
            + (total === null ? "" : `<i> / ${(total / 1024).toFixed(1)} GiB</i>`) + `</b></div>`
            + (pct === null ? "" : `<div class="bar"><i style="width:${pct}%;background:${gpuChartColor(i)}"></i></div>`)
            + `<div class="hw-gpu-sub">${escapeHtml(foot)}</div></div>`;
        }).join("");
      }
    } else {
      $("#hw-gpu-meta").textContent = "未检测到 NVIDIA 显卡";
      $("#hw-vram-meta").textContent = "未检测到 NVIDIA 显卡";
      if (loadBox) loadBox.innerHTML = '<div class="meter-foot">—</div>';
      if (vramBox) vramBox.innerHTML = '<div class="meter-foot">—</div>';
    }
    drawHwCharts(hw);

    renderEngineStats();
    renderExpertMap();
    renderMachine();
  }


  /* ---------------- 专家图（引擎 /metrics 的 experts_map） ---------------- */
  const EXP_TIERS = [
    { key: "t0", name: "显存" },
    { key: "t1", name: "Peer" },
    { key: "t2", name: "内存" },
    { key: "t3", name: "SSD" },
  ];

  function expColor(key) {
    return cssVar(`--exp-${key}`, "#64748b");
  }

  function renderExpertMap() {
    const cv = $("#exp-map");
    if (!cv) return;
    const ens = store.ens || {};
    const map = ens.experts_map || {};
    const tier = map.tier || [];
    const routed = map.routed || [];
    const legend = $("#exp-legend");
    const meta = $("#exp-meta");
    const foot = $("#exp-foot");
    const ctx = cv.getContext("2d");

    if (!tier.length) {
      cv.width = cv.clientWidth || 600;
      cv.height = 220;
      ctx.clearRect(0, 0, cv.width, cv.height);
      if (legend) legend.innerHTML = "";
      if (meta) meta.textContent = "—";
      if (foot) {
        foot.textContent = store.engine?.loaded ? "当前模型暂无专家位置数据。" : "加载模型后可查看专家位置。";
      }
      return;
    }

    const counts = [0, 0, 0, 0];
    tier.forEach((v) => { counts[Math.min(3, Math.max(0, v | 0))] += 1; });
    const shown = tier.length;
    const total = map.total || shown;
    if (meta) meta.textContent = t("{s} / {t} 个专家", { s: shown.toLocaleString(), t: total.toLocaleString() });
    if (legend) {
      legend.innerHTML = EXP_TIERS
        .map((t, i) => (counts[i] ? `<span class="exp-leg"><i style="background:${expColor(t.key)}"></i>${t.name} <b>${counts[i].toLocaleString()}</b></span>` : ""))
        .join("");
    }

    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth || 900;
    const h = 220;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    cv.style.height = h + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    // 找一组列/行，让格子尽量大
    const n = shown;
    let cols = n, rows = 1, cell = 0;
    for (let r = 4; r <= 72; r += 1) {
      const c = Math.ceil(n / r);
      const size = Math.min(w / c, h / r);
      if (size > cell) { cols = c; rows = r; cell = size; }
    }
    cell = Math.min(cell, 26);                       // 专家少的时候别把格子画成大方块
    const gap = cell > 8 ? 1.5 : cell > 5 ? 1 : 0.5;
    const gridW = cols * cell;
    const gridH = rows * cell;
    const ox = (w - gridW) / 2;
    const oy = (h - gridH) / 2;

    const colors = EXP_TIERS.map((t) => expColor(t.key));
    for (let i = 0; i < n; i += 1) {
      const t = Math.min(3, Math.max(0, tier[i] | 0));
      const hot = (routed[i] || 0) > 0;
      const x = ox + (i % cols) * cell;
      const y = oy + Math.floor(i / cols) * cell;
      ctx.globalAlpha = hot ? 1 : t === 0 ? 0.85 : 0.5;
      ctx.fillStyle = colors[t];
      ctx.fillRect(x, y, cell - gap, cell - gap);
      if (hot && t >= 2) {                    // 最近落到了内存/SSD：标一圈
        ctx.globalAlpha = 1;
        ctx.strokeStyle = expColor("t3");
        ctx.lineWidth = 1;
        ctx.strokeRect(x + 0.5, y + 0.5, cell - gap - 1, cell - gap - 1);
      }
    }
    ctx.globalAlpha = 1;

    const hotCount = routed.reduce((a, v) => a + (v > 0 ? 1 : 0), 0);
    if (foot) {
      foot.textContent = t(
        "每个格子是一个专家；亮的是最近 {w} 秒被用到的（{hot} 个），橙色描边表示落在内存或 SSD 上。采样 {s} / {t}。",
        { w: map.window_s || 1, hot: hotCount, s: shown.toLocaleString(), t: total.toLocaleString() });
    }
  }

  function renderEngineStats() {
    const ens = store.ens || {};
    const m = ens.metrics || {};
    const live = ens.status || {};
    const e = store.engine || {};
    const owner = e.external ? "外部 Basalt" : e.owned ? "启动器管理" : STATE_TEXT[e.phase] || "未连接";
    $("#ens-state").textContent = `${owner} · API ${e.port || "—"}${e.running ? " · " + modelState(e) : ""}`;
    if (!ens.metrics || !e.online || !e.loaded || e.loading) {
      metricsView.monitor({});
      $("#ens-foot").textContent = e.error || (!e.online ? "API 未就绪" : e.loading ? "模型加载中"
        : !e.loaded ? modelState(e) : "暂无与当前模型匹配的指标");
      drawEnsSpark([]);
      return;
    }

    const ctx = (live.context || {}).max_positions || m.max_context || 0;
    const uptime = (store.engine || {}).uptime || live.uptime_s || 0;
    const parts = [
      ...metricsView.monitor(m, live.last),
      Number.isFinite(m.avg_latency_s) ? t("平均 {v} s", { v: fmtNum(m.avg_latency_s, 2) }) : "",
      ctx ? t("上下文上限 {n}", { n: Number(ctx).toLocaleString() }) : "",
      m.expert_slots ? t("专家槽 {n}", { n: m.expert_slots }) : "",
      uptime ? t("已运行 {t}", { t: fmtUptime(uptime) }) : "",
      live.model ? t("模型 {m}", { m: live.model }) : "",
    ].filter(Boolean);
    $("#ens-foot").textContent = parts.join(" · ");
    drawEnsSpark(ensHistory);
  }

  function drawEnsSpark(values) {
    const cv = $("#ens-spark");
    if (!cv || !cv.getContext) return;
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth || 600;
    const h = 72;
    cv.width = w * dpr;
    cv.height = h * dpr;
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.strokeStyle = cssVar("--line", "#e7dfd3");
    ctx.lineWidth = 1;
    for (let i = 1; i <= 2; i++) {
      const y = (h / 3) * i;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    if (!values.length) {
      ctx.fillStyle = cssVar("--muted-2", "#b3a89c");
      ctx.font = "11px system-ui";
      ctx.fillText(t("还没有实时解码采样"), 4, h / 2 + 4);
      return;
    }
    if (values.length === 1) {
      ctx.fillStyle = cssVar("--accent", "#4176e6");
      ctx.beginPath();
      ctx.arc(4, h / 2, 3, 0, 2 * Math.PI);
      ctx.fill();
      return;
    }
    const max = Math.max(...values, 1) * 1.15;
    const step = w / Math.max(values.length - 1, 1);
    ctx.beginPath();
    values.forEach((v, i) => {
      const x = i * step;
      const y = h - (v / max) * (h - 6) - 3;
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.strokeStyle = cssVar("--accent", "#4176e6");
    ctx.lineWidth = 1.8;
    ctx.lineJoin = "round";
    ctx.stroke();
    ctx.lineTo(w, h);
    ctx.lineTo(0, h);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, cssVar("--accent-soft", "rgba(65,118,230,.18)"));
    grad.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = grad;
    ctx.fill();
  }

  /** 通用折线图：网格 + 渐变填充 + 末值点 + 顶部刻度 */
  function drawLineChart(cv, values, opts) {
    if (!cv || !cv.getContext) return;
    const o = opts || {};
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth || 600;
    const h = cv.clientHeight || 64;
    cv.width = w * dpr;
    cv.height = h * dpr;
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const color = o.color || cssVar("--accent", "#4176e6");
    const max = o.max || Math.max(...values, 1) * 1.15;

    ctx.strokeStyle = cssVar("--line", "#e7dfd3");
    ctx.lineWidth = 1;
    for (let i = 1; i <= 3; i++) {
      const y = Math.round((h - 2) * (i / 4)) + 1;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }

    if (!values.length) {
      ctx.fillStyle = cssVar("--muted-2", "#b3a89c");
      ctx.font = "11px system-ui";
      ctx.fillText(window.I18N ? window.I18N.t("等待采样…") : "等待采样…", 4, h / 2 + 4);
      return;
    }

    const step = w / Math.max(values.length - 1, 1);
    const pt = (v, i) => [i * step, h - 2 - Math.min(v / max, 1) * (h - 10)];
    ctx.beginPath();
    values.forEach((v, i) => {
      const [x, y] = pt(v, i);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    ctx.lineJoin = "round";
    ctx.stroke();

    const [lx, ly] = pt(values[values.length - 1], values.length - 1);
    ctx.lineTo(lx, h);
    ctx.lineTo(0, h);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, color + "22");
    grad.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    ctx.arc(lx, ly, 2.6, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();

    ctx.fillStyle = cssVar("--muted-2", "#b3a89c");
    ctx.font = "10px system-ui";
    const label = o.maxLabel || (o.unit === "%" ? "100%" : `${Number(max).toFixed(1)}${o.unit || ""}`);
    ctx.fillText(label, 4, 10);
  }

  /** 多张 GPU 的叠加曲线：同一时间轴，每张卡一种颜色。 */
  function drawMultiLineChart(cv, seriesList, opts) {
    if (!cv || !cv.getContext) return;
    const list = (seriesList || []).filter((s) => s && Array.isArray(s.values));
    if (list.length === 1 && list[0].values.every(Number.isFinite)) {
      drawLineChart(cv, list[0].values, Object.assign({}, opts || {}, { color: list[0].color }));
      return;
    }
    const o = opts || {};
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth || 600;
    const h = cv.clientHeight || 64;
    cv.width = w * dpr;
    cv.height = h * dpr;
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const all = list.flatMap((s) => s.values).filter(Number.isFinite);
    const max = o.max || Math.max(...all, 1) * 1.15;

    ctx.strokeStyle = cssVar("--line", "#e7dfd3");
    ctx.lineWidth = 1;
    for (let i = 1; i <= 3; i++) {
      const y = Math.round((h - 2) * (i / 4)) + 1;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    if (!all.length) {
      ctx.fillStyle = cssVar("--muted-2", "#b3a89c");
      ctx.font = "11px system-ui";
      ctx.fillText(window.I18N ? window.I18N.t("等待采样…") : "等待采样…", 4, h / 2 + 4);
      return;
    }

    const n = Math.max(...list.map((s) => s.values.length), 1);
    const step = w / Math.max(n - 1, 1);
    list.forEach((s) => {
      if (!s.values.length) return;
      ctx.beginPath();
      s.values.forEach((v, i) => {
        if (!Number.isFinite(v)) return;
        const x = i * step;
        const y = h - 2 - Math.min(v / max, 1) * (h - 10);
        Number.isFinite(s.values[i - 1]) ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
      });
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 1.8;
      ctx.lineJoin = "round";
      ctx.stroke();
      const last = s.values[s.values.length - 1];
      if (!Number.isFinite(last)) return;
      const lx = (s.values.length - 1) * step;
      const ly = h - 2 - Math.min(last / max, 1) * (h - 10);
      ctx.beginPath();
      ctx.arc(lx, ly, 2.6, 0, Math.PI * 2);
      ctx.fillStyle = s.color;
      ctx.fill();
    });

    ctx.font = "10px system-ui";
    const label = o.maxLabel || (o.unit === "%" ? "100%" : `${Number(max).toFixed(1)}${o.unit || ""}`);
    ctx.textAlign = "left";
    ctx.fillStyle = cssVar("--muted-2", "#b3a89c");
    ctx.fillText(label, 4, 10);
    let lx = w - 4;
    ctx.textAlign = "right";
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const name = list[i].name || "";
      if (!name) continue;
      ctx.fillStyle = list[i].color;
      ctx.fillText(name, lx, 10);
      lx -= ctx.measureText(name).width + 10;
    }
    ctx.textAlign = "left";
  }

  function drawHwCharts(hw) {
    const gpus = window.BasaltGpu.ordered(hw, store.engine, store.settings);
    const totalGiB = Math.max(...gpus.map(g => vramReading(g).total ?? 0), 0) / 1024;
    const netPeak = Math.max(Math.max(...hwHistory.net, 0.05) * 1.15, 0.1);
    const accent = cssVar("--accent", "#4176e6");
    const okColor = cssVar("--ok", "#22c55e");
    const warnColor = cssVar("--warn", "#f59e0b");

    drawLineChart($("#cpu-chart"), hwHistory.cpu, {
      max: 100, unit: "%", color: accent, maxLabel: "100%",
    });
    drawLineChart($("#mem-chart"), hwHistory.mem, {
      max: 100, unit: "%", color: okColor, maxLabel: "100%",
    });
    const diskPeak = Math.max(Math.max(...hwHistory.diskio, 0.2) * 1.15, 0.2);
    drawLineChart($("#disk-chart"), hwHistory.diskio, {
      max: diskPeak, unit: " MB/s", color: warnColor,
      maxLabel: `${diskPeak.toFixed(1)} MB/s`,
    });
    drawLineChart($("#net-chart"), hwHistory.net, {
      max: netPeak, unit: " MB/s", color: accent,
      maxLabel: `${netPeak.toFixed(1)} MB/s`,
    });
    const loadSeries = gpus.map((g, i) => ({
      name: g.deviceLabel, color: gpuChartColor(i),
      values: gpuHistory(g.index ?? i).load,
    }));
    const vramSeries = gpus.map((g, i) => ({
      name: g.deviceLabel, color: gpuChartColor(i),
      values: gpuHistory(g.index ?? i).vram,
    }));
    drawMultiLineChart($("#gpu-load-chart"), loadSeries, {
      max: 100, unit: "%", maxLabel: "100%",
    });
    if (totalGiB > 0) {
      drawMultiLineChart($("#gpu-vram-chart"), vramSeries, {
        max: totalGiB, unit: " GiB",
        maxLabel: `${totalGiB.toFixed(1)} GiB`,
      });
    } else {
      drawMultiLineChart($("#gpu-vram-chart"), [], { max: 1, unit: " GiB", maxLabel: "—" });
    }
  }

  function renderMachine() {
    const hw = store.hw || {};
    const cpu = hw.cpu || {};
    const mem = hw.memory || {};
    const gpus = window.BasaltGpu.ordered(hw, store.engine, store.settings);
    const mods = (mem.modules || []).map((m) => `${m.size_gib} GiB${m.speed ? ` / ${m.speed} MT/s` : ""}`).join("，");
    const gpuRows = gpus.length
      ? gpus.map((g, i) => {
        const role = g.role;
        const {total} = vramReading(g);
        return [
          escapeHtml(g.deviceLabel),
          `${role ? role + " · " : ""}${g.name || "NVIDIA GPU"} · ${total === null ? t("未知") : total + " MiB"}`,
        ];
      })
      : [["显卡", "未检测到"]];
    const rows = [
      ["CPU", `${cpu.name || "—"} · ${cpu.cores || "?"} 核 ${cpu.threads || "?"} 线程`],
      ["内存", `${fmtBytes(mem.total)}${mods ? ` · ${mods}` : ""}`],
      ...gpuRows,
      ["磁盘", `${(hw.disk || {}).drive || "C:"} · ${fmtBytes((hw.disk || {}).total)}`],
    ];
    $("#dt-machine").innerHTML = rows
      .map(([k, v]) => `<div class="kv"><span>${k}</span><b>${escapeHtml(String(v))}</b></div>`)
      .join("");
  }

  async function scanPaths() {
    const btn = $("#st-scan");
    if (!btn) return;
    btn.disabled = true;
    btn.textContent = "扫描中…";
    try {
      const data = await api("/api/scan-paths");
      renderScanResult(data);
    } catch (err) {
      toast("扫描失败：" + err, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "扫描路径";
    }
  }

  function renderScanResult(data) {
    const box = $("#scan-result");
    if (!box) return;
    const rows = (data && data.paths) || [];
    if (!rows.length) { box.hidden = true; return; }
    box.hidden = false;
    box.innerHTML = rows.map((r) => `
      <div class="scan-row">
        <span class="dot ${r.ok ? "dot-loaded" : (r.exists ? "dot-starting" : "dot-error")}" style="margin-top:5px"></span>
        <span class="scan-kind">${escapeHtml(r.kind)}</span>
        <span class="scan-main">
          <div class="scan-path">${escapeHtml(r.path || "")}</div>
          <div class="scan-detail">${escapeHtml(r.detail || "")}</div>
        </span>
      </div>`).join("");
  }

  let detectId = 0, testing = false;
  async function loadDetect() {
    const id = ++detectId;
    const model = store.settings.last_model || "";
    const data = await api("/api/detect?model=" + encodeURIComponent(model));
    if (!data.ok || id !== detectId) return;
    store.detect = data;
    $("#dt-ok").textContent = data.summary.ok;
    $("#dt-warn").textContent = data.summary.warn;
    $("#dt-fail").textContent = data.summary.fail;
    $("#dt-at").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });

    const wrap = $("#dt-items");
    wrap.innerHTML = "";
    data.items.forEach((item) => {
      const div = document.createElement("div");
      div.className = "item";
      const cls = { ok: "dot-loaded", warn: "dot-starting", fail: "dot-error", info: "dot-idle" }[item.status] || "dot-idle";
      div.innerHTML = `
        <span class="dot ${cls}"></span>
        <div class="item-main">
          <div class="item-title">${escapeHtml(item.title)}</div>
          <div class="item-detail">${escapeHtml(item.detail || "")}</div>
          ${item.hint && item.status !== "ok" && item.status !== "info"
            ? `<div class="item-hint">${escapeHtml(item.hint)}</div>` : ""}
        </div>`;
      if (item.action) {
        const actBtn = document.createElement("button");
        actBtn.className = "btn small primary item-action";
        actBtn.textContent = item.action.label || "修复";
        actBtn.addEventListener("click", () => runDetectAction(item.action, actBtn));
        div.appendChild(actBtn);
      }
      wrap.appendChild(div);
    });
  }

  let fixTimer = null;

  async function runDetectAction(action, btn) {
    if (!action) return;
    if (action.kind === "page") { go(action.page || "engines"); return; }
    if (action.target === "cuda") {
      if (!window.confirm("安装 CUDA 13 工具包约 3 GB，可能需要几分钟，继续？")) return;
    }
    if (action.target === "cublas" && !window.confirm("将自检列出的两个 cuBLAS 13 DLL 复制到当前引擎的 bin 子目录（约 500 MB），继续？")) return;
    if (btn) btn.disabled = true;
    const res = await api("/api/fix/run", { target: action.target });
    if (!res.ok) { toast(res.error || "启动修复失败", true); if (btn) btn.disabled = false; return; }
    const box = $("#fix-box");
    if (box) box.hidden = false;
    const title = $("#fix-title");
    if (title) title.textContent = action.target === "python" ? "正在修复 Python 依赖" : "正在修复 CUDA 环境";
    const bar = $("#fix-bar");
    if (bar) bar.style.width = "0%";
    const pct = $("#fix-pct");
    if (pct) pct.textContent = "0%";
    const status = $("#fix-status");
    if (status) status.textContent = "准备中";
    if (fixTimer) clearInterval(fixTimer);
    fixTimer = setInterval(() => pollFix(res.job), 1200);
    await pollFix(res.job);
  }

  async function pollFix(job) {
    const st = await api("/api/fix/status");
    if (!st || !st.ok) return;
    if (job && st.job !== job) {
      clearInterval(fixTimer); fixTimer = null;
      toast("修复状态已变化，请重新检测", true);
      return;
    }
    const log = $("#fix-log");
    if (log) log.textContent = (st.log || []).join("\n");
    const pctNum = Math.max(0, Math.min(100, Number(st.progress) || 0));
    const bar = $("#fix-bar");
    if (bar) bar.style.width = `${pctNum}%`;
    const pct = $("#fix-pct");
    if (pct) pct.textContent = `${pctNum}%`;
    const status = $("#fix-status");
    if (status) status.textContent = st.status || (st.phase === "done" ? "完成" : "进行中");
    const title = $("#fix-title");
    if (title) {
      title.textContent = st.phase === "done" ? "修复完成"
        : st.phase === "error" ? "修复失败"
        : "正在修复…";
    }
    if (!st.running) {
      if (fixTimer) { clearInterval(fixTimer); fixTimer = null; }
      toast(st.phase === "done" ? "修复完成" : (st.error || "修复失败"), st.phase !== "done");
      await loadDetect();
    }
  }

  async function testRequest() {
    const btn = $("#dt-test");
    const e = store.engine || {};
    if (!serviceView.confirmRequest(e)) return;
    testing = true;
    btn.disabled = true;
    btn.textContent = "请求中…";
    try {
      const data = await api("/api/detect/test", { instance: e.instance, model: e.request_model, allow_load: !e.loaded });
      if (store.engine?.instance !== e.instance || store.engine?.request_model !== e.request_model) return;
      const box = $("#dt-test-body");
      box.hidden = false;
      const r = data.result || {};
      box.innerHTML = r.ok
        ? `<div class="big">${fmtNum(r.tps, 1)} tok/s · ${r.seconds}s</div>
           <div class="hint">prompt ${r.prompt_tokens} tokens · 生成 ${r.completion_tokens} tokens · finish=${escapeHtml(r.finish || "-")}</div>
           <div class="quote">${escapeHtml(r.text || "（空回复）")}</div>`
        : `<div class="big" style="color:var(--fail)">失败</div><div class="hint">${escapeHtml(r.error || "未知错误")}</div>`;
    } finally {
      testing = false;
      btn.disabled = !serviceView.canSend(store.engine);
      btn.textContent = "测试请求";
    }
  }

  /* ---------------- 设置 ---------------- */
  function fillSettings() {
    const s = store.settings;
    // 只看「状态有没有拿到」，不能因为 engine_dir 为空就当成没加载完：
    // 没装引擎时其它设置也要能改、能保存
    if (!s || typeof s !== "object" || !Object.keys(s).length) {
      store.settingsFilled = false;
      return;
    }
    store.settingsFilled = true;
    $("#st-engine").value = s.engine_dir || "";
    const winSelect = $("#st-window-mode");
    if (winSelect) winSelect.value = s.window_mode || "webview";
    api("/api/window").then((info) => {
      const hint = $("#st-window-state");
      if (!hint) return;
      hint.textContent = info.available
        ? t("WebView2 {version} 已就绪", { version: info.webview2 })
        : t("未检测到 WebView2，将回退 Edge");
    }).catch(() => {});
    $("#st-watchdog").value = s.watchdog_seconds ?? 45;
    const closeSelect = $("#st-close-action");
    if (closeSelect) closeSelect.value = s.window_close_action || "ask";
    $("#st-autostart").checked = !!s.autostart;
    $("#st-autostart-hidden").checked = s.autostart_hidden !== false;
    $("#st-autostart-hidden").disabled = !s.autostart;
    $("#st-web-lan").checked = !!s.web_lan;
    $("#st-web-token").value = s.web_token || "";
    const engRootInput = $("#st-engine-root");
    if (engRootInput && !engRootInput.matches(":focus")) engRootInput.value = s.engine_root || "";
    const engRootHint = $("#st-eng-root-hint");
    if (engRootHint) engRootHint.textContent = s.engine_root || t("默认：工作区\\engines");
    $("#st-model-source").value = s.model_source || "huggingface";
    $("#st-ms-token").value = s.modelscope_token || "";
    $("#st-src-state").textContent = (s.model_source === "modelscope" ? "魔搭" : "HuggingFace")
      + (s.model_source === "modelscope" && !s.modelscope_token ? " · 缺令牌" : "");
    const authState = $("#st-auth-state");
    if (authState) {
      const fails = s.login_max_fails ?? 5;
      const lock = s.login_lock_minutes ?? 30;
      authState.textContent = (s.password_set ? "密码已设置" : "未设密码（外部访问会被拒绝）")
        + ` · 失败 ${fails} 次锁 ${lock} 分钟`;
    }
    const authUser = $("#st-auth-user");
    if (authUser && !authUser.matches(":focus")) authUser.value = s.auth_user || "admin";
    const localeSel = $("#st-locale");
    if (localeSel) localeSel.value = s.locale || "auto";
    const authFails = $("#st-auth-fails");
    if (authFails && !authFails.matches(":focus")) authFails.value = s.login_max_fails ?? 5;
    const authLock = $("#st-auth-lock");
    if (authLock && !authLock.matches(":focus")) authLock.value = s.login_lock_minutes ?? 30;
    applyTheme();
    renderWebState();
    fillAutoModelSelect(s.auto_model || "");
    renderAutostartState();
    renderDirs();
  }

  function fillAutoModelSelect(selected) {
    const sel = $("#st-auto-model");
    if (!sel) return;
    sel.innerHTML = "";
    const none = document.createElement("option");
    none.value = "";
    none.textContent = "不自动运行";
    sel.appendChild(none);
    (store.models || []).forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.path;
      opt.textContent = m.name + (m.valid ? "" : "（无效）");
      if (m.path === selected) opt.selected = true;
      sel.appendChild(opt);
    });
    if (selected && !store.models.some((m) => m.path === selected)) {
      const missing = document.createElement("option");
      missing.value = selected;
      missing.textContent = selected.split("\\").pop().replace(/\.basalt$/i, "") + "（已不在列表）";
      missing.selected = true;
      sel.appendChild(missing);
    }
    sel.value = selected || "";
  }

  function renderWebState() {
    const web = store.web || {};
    const el = $("#st-web-state");
    if (!el) return;
    el.textContent = web.lan ? "已开启" : "未开启";
    const uiPort = web.port || 8799;
    const local = $("#st-web-local");
    if (local) local.textContent = `http://127.0.0.1:${uiPort}/`;
    const urls = $("#st-web-urls");
    if (urls) {
      urls.textContent = web.lan && (web.urls || []).length
        ? web.urls.join("   ")
        : "（未开启：只有本机 127.0.0.1 能打开）";
    }
  }

  function renderAutostartState() {    const info = store.autostartInfo || {};
    const el = $("#st-autostart-state");
    if (!el) return;
    if (info.enabled) {
      el.textContent = "注册表已登记开机自启";
      el.title = info.command || "";
    } else {
      el.textContent = store.settings.autostart ? "设置里开了，注册表还没写入" : "未登记开机自启";
      el.title = "";
    }
  }

  function renderDirs() {
    const wrap = $("#st-dirs");
    wrap.innerHTML = "";
    (store.settings.models_dirs || []).forEach((dir, i) => {
      const div = document.createElement("div");
      div.className = "dir-item";
      div.innerHTML = `<code>${escapeHtml(dir)}</code><button class="mini" data-i="${i}">删除</button>`;
      div.querySelector("button").addEventListener("click", () => {
        store.settings.models_dirs.splice(i, 1);
        renderDirs();
      });
      wrap.appendChild(div);
    });
    if (!(store.settings.models_dirs || []).length) {
      wrap.innerHTML = `<div class="hint">（还没有模型目录）</div>`;
    }
  }

  async function saveSettings() {
    if (!store.settingsFilled) fillSettings();     // 可能是守卫错过了一次填充
    if (!store.settingsFilled) {
      toast("设置还没加载完，稍等一下再保存", true);
      return;
    }
    const settings = {
      engine_dir: $("#st-engine").value.trim(),
      window_mode: $("#st-window-mode") ? $("#st-window-mode").value : (store.settings || {}).window_mode || "webview",
      window_close_action: $("#st-close-action") ? $("#st-close-action").value : ((store.settings || {}).window_close_action || "ask"),
      watchdog_seconds: Number($("#st-watchdog").value) || 0,
      models_dirs: store.settings.models_dirs || [],
      autostart: $("#st-autostart").checked,
      autostart_hidden: $("#st-autostart-hidden").checked,
      auto_model: $("#st-auto-model").value || "",
      model_source: $("#st-model-source").value,
      modelscope_token: $("#st-ms-token").value.trim(),
    };
    const res = await api("/api/settings", { settings });
    if (res.ok) {
      store.settings = res.settings;
      store.autostartInfo = { enabled: !!res.autostart, command: (store.autostartInfo || {}).command || "" };
      toast("已保存");
      fillSettings();
      await poll();
    } else {
      toast(res.error || "保存失败", true);
    }
  }


  let settingsSaveTimer = null;
  function scheduleSettingsSave() {
    if (settingsSaveTimer) clearTimeout(settingsSaveTimer);
    settingsSaveTimer = setTimeout(() => saveSettings(), 500);
  }

  /* ---------------- 事件绑定 ---------------- */
  /* ---------------- 引擎管理 ---------------- */
  let engPollTimer = null;
  let engLoading = 0, engPolling = false, runtimeRefresh = null;
  let runtimePending = false;
  const runtimeLabels = {preparing: "正在准备运行环境", ready: "运行环境已就绪",
    incomplete: "运行环境未就绪", unchecked: "运行环境待检查"};

  function runtimeMessage(message, failed = true) {
    const box = $("#eng-runtime-status");
    box.hidden = !message;
    box.textContent = message ? t(message) : "";
    box.style.color = failed ? "var(--fail)" : "";
  }

  async function prepareRuntime() {
    const active = store.engines?.engines?.find(row => row.active);
    if (!active?.runtime || !store.engines.runtime_local || runtimePending) return;
    const button = $("#eng-runtime");
    runtimePending = true;
    button.disabled = true;
    let message = "", failed = true;
    try {
      runtimeMessage("正在准备运行环境", false);
      const started = await api("/api/fix/run", {target: "runtime", engine_dir: active.path});
      if (!started.ok || !started.job) { runtimeMessage(started.error || "启动修复失败"); return; }
      for (;;) {
        const result = await api("/api/fix/status");
        if (!result.ok || result.target !== "runtime" || result.job !== started.job) {
          message = "修复状态已变化，请重新检测";
          break;
        }
        if (!result.running) {
          failed = result.phase !== "done";
          message = failed ? result.error || "修复失败" : "运行环境已就绪";
          break;
        }
        runtimeMessage(`${result.progress}% · ${t(result.status)}`, false);
        await new Promise(resolve => setTimeout(resolve, 750));
      }
      await poll();
      await loadEngines();
      if (store.engines?.engines?.some(row => row.active && row.path === active.path)) runtimeMessage(message, failed);
    } catch {
      runtimeMessage("请求失败，请检查启动器连接");
    } finally {
      runtimePending = false;
      button.disabled = store.engines?.engines?.some(row => row.active && row.runtime === "preparing");
      if (button.disabled) scheduleRuntimeRefresh();
    }
  }

  function scheduleRuntimeRefresh() {
    clearTimeout(runtimeRefresh);
    runtimeRefresh = setTimeout(() => { if (store.page === "engines") loadEngines(); }, 1200);
  }

  async function loadEngines() {
    const id = ++engLoading;
    const data = await api("/api/engines").catch(() => null);
    if (id !== engLoading) return;
    if (!data?.ok) { runtimeMessage("请求失败，请检查启动器连接"); return; }
    store.engines = data;
    renderEngines();
    renderEngDownload();
    clearTimeout(runtimeRefresh);
    if (data.download?.running && !engPollTimer) engPollTimer = setInterval(pollEngDownload, 900);
    if (!runtimePending && !data.download?.running && data.engines?.some(row => row.runtime === "preparing")) {
      scheduleRuntimeRefresh();
    }
  }

  function renderEngines() {
    const d = store.engines || {};
    const list = d.engines || [];
    const active = d.active || {};
    const upd = d.update || {};
    const s = store.settings || {};

    $("#eng-cur-name").textContent = active.valid ? active.name : "未选择引擎";
    $("#eng-cur-meta").textContent = active.valid
      ? `v${active.version} · ${active.size_mb} MB`
      : "到下面的列表里选一个，或下载一个新版本";
    $("#eng-cur-path").textContent = active.path || "";
    const current = list.find(row => row.active);
    const runtime = $("#eng-runtime");
    runtime.hidden = !current?.runtime || !d.runtime_local;
    runtime.disabled = runtimePending || current?.runtime === "preparing";
    $("#eng-runtime-hint").hidden = runtime.hidden;
    if (!runtimePending) {
      runtimeMessage(current?.runtime_error || runtimeLabels[current?.runtime] || "", current?.runtime === "incomplete");
    }
    const phase = (store.engine || {}).phase || "idle";
    $("#eng-cur-badge").textContent = store.engine?.owned ? STATE_TEXT[phase] || "" : "";

    const body = $("#eng-body");
    body.innerHTML = "";
    $("#eng-empty").hidden = list.length > 0;
    $("#eng-count").textContent = list.length ? `${list.length} 个版本` : "—";
    const unhide = $("#eng-unhide");
    if (unhide) { unhide.hidden = !(d.hidden > 0); unhide.textContent = `恢复已移除的引擎（${d.hidden || 0}）`; }
    list.forEach((row) => {
      const tr = document.createElement("tr");
      const tags = [
        row.source === "ada" ? '<span class="tag">Ada</span>' : "",
        row.active ? '<span class="tag ok">当前</span>' : "",
        row.newest ? '<span class="tag">本地最高</span>' : "",
        row.valid ? "" : `<span class="tag bad">无效</span>`,
        runtimeLabels[row.runtime] ? `<span class="tag ${row.runtime === "ready" ? "ok" : row.runtime === "incomplete" ? "bad" : ""}">${escapeHtml(t(runtimeLabels[row.runtime]))}</span>` : "",
      ].join(" ");
      const busy = current?.runtime === "preparing" || row.runtime === "preparing";
      tr.innerHTML = `
        <td><div class="name">v${escapeHtml(row.version || "?")}</div>${row.valid ? "" : `<div class="path" style="color:var(--fail)">${escapeHtml(row.error || "")}</div>`}</td>
        <td><div class="path" title="${escapeHtml(row.path)}">${escapeHtml(row.path)}</div>
          ${row.runtime_error ? `<div class="note" ${row.runtime === "incomplete" ? 'style="color:var(--fail)"' : ''}>${escapeHtml(t(row.runtime_error))}</div>` : ""}</td>
        <td>${row.size_mb ? row.size_mb + " MB" : "—"}</td>
        <td>${tags}</td>
        <td class="right"><div class="row-actions">
          ${row.active ? "" : `<button class="mini" data-act="activate" ${busy ? "disabled" : ""} data-path="${escapeHtml(row.path)}">设为当前</button>`}
          <button class="mini" data-act="reveal" data-path="${escapeHtml(row.path)}">打开目录</button>
          <button class="mini" data-act="remove" ${row.runtime === "preparing" ? "disabled" : ""} data-path="${escapeHtml(row.path)}">移除</button>
        </div></td>`;
      body.appendChild(tr);
    });
    body.querySelectorAll("button[data-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const act = btn.dataset.act;
        if (act === "activate") { await activateEngine(btn.dataset.path); }
        else if (act === "reveal") { await api("/api/engines/reveal", { path: btn.dataset.path }); }
        else if (act === "remove") { openRemoveDialog(btn.dataset.path); }
      });
    });

    const mirror = $("#eng-mirror");
    if (mirror && !mirror.options.length) {
      (d.mirrors || []).forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        mirror.appendChild(opt);
      });
    }
    if (mirror) mirror.value = s.engine_mirror || "direct";
    $("#eng-source").value = upd.source || s.engine_source || "ada";
    $("#eng-auto").value = s.engine_auto_check === false ? "0" : "1";
    $("#eng-pre").value = s.engine_include_prerelease ? "1" : "0";

    const latest = upd.latest || {};
    const installedMax = upd.installed;
    const name = upd.source === "official" ? "Basalt" : "Basalt-Ada";
    $("#eng-upd-at").textContent = upd.checked_at ? `上次检查 ${upd.checked_at}` : "—";
    if (upd.error) {
      $("#eng-upd-text").textContent = upd.error;
    } else if (!latest.version) {
      $("#eng-upd-text").textContent = "还没有检查过更新。";
    } else if (!upd.compatible_asset) {
      $("#eng-upd-text").textContent = `${name} v${latest.version} 没有匹配本机架构的 Windows 发布包。`;
    } else if (upd.revision_unknown) {
      $("#eng-upd-text").textContent = `${name} 最新版 v${latest.version}。本地 v${installedMax} 未识别 Ada 修订号，可保留原发布包文件夹名后重新检测。`;
    } else if (upd.newer) {
      $("#eng-upd-text").textContent =
        `${name} v${latest.version}（${(latest.published_at || "").slice(0, 10)}）可下载，${installedMax ? `本地最高 v${installedMax}` : "尚未安装该来源的引擎"}。`;
    } else if (installedMax !== latest.version) {
      $("#eng-upd-text").textContent = `${name} 本地最高 v${installedMax}，发布页最新 v${latest.version}。`;
    } else {
      $("#eng-upd-text").textContent = `${name} 最新版 v${latest.version} 已安装。`;
    }
    $("#eng-download").hidden = !upd.newer || !upd.compatible_asset || Boolean(upd.error);
    $("#eng-download").dataset.version = latest.version || "";
    $("#eng-release").hidden = !latest.html_url;
    $("#eng-release").dataset.url = latest.html_url || "";
  }

  function renderEngDownload() {
    const dl = (store.engines || {}).download || {};
    const wrap = $("#eng-dl-wrap");
    const bar = $("#eng-dl-bar");
    const text = $("#eng-dl-text");
    const show = dl.running || ["done", "error", "cancelled", "incomplete"].includes(dl.phase);
    $("#eng-download").disabled = Boolean(dl.running);
    text.style.color = ["error", "incomplete"].includes(dl.phase) ? "var(--fail)" : "";
    wrap.hidden = !show;
    text.hidden = !show;
    const cancel = $("#eng-cancel");
    if (cancel) { cancel.hidden = !dl.running || ["install", "runtime"].includes(dl.phase); cancel.disabled = dl.phase === "cancelling"; }
    if (!show) return;
    const pct = dl.total ? Math.min(100, Math.round((dl.done / dl.total) * 100)) : 0;
    bar.style.width = `${dl.running ? pct : 100}%`;
    if (dl.phase === "cancelling") {
      text.textContent = "正在取消…";
      bar.style.width = `${pct}%`;
    } else if (dl.phase === "download") {
      const mb = (n) => (n / 1024 / 1024).toFixed(1);
      text.textContent = `下载中 ${pct}% · ${mb(dl.done)} / ${mb(dl.total)} MB · ${mb(dl.speed)} MB/s`;
    } else if (dl.phase === "install") {
      text.textContent = "下载完成，正在解压安装…";
    } else if (dl.phase === "incomplete") {
      text.textContent = `${t("已安装")} v${dl.version} · ${t("运行环境未就绪")} · ${t(dl.error || "修复失败")}`;
    } else if (["runtime", "done"].includes(dl.phase)) {
      text.textContent = t(dl.message || "已安装");
    } else if (dl.phase === "cancelled") {
      text.textContent = "已取消，可重新下载";
    } else if (dl.phase === "error") {
      text.textContent = dl.error || "下载失败";
    }
  }

  async function pollEngDownload() {
    if (engPolling) return;
    engPolling = true;
    const res = await api("/api/engines/download/status").catch(() => null);
    engPolling = false;
    if (!res?.ok || !res.download) return;
    if (res.ok) {
      store.engines = store.engines || {};
      store.engines.download = res.download;
      renderEngDownload();
      if (!res.download.running) {
        clearInterval(engPollTimer); engPollTimer = null;
        if (res.download.phase === "done") { toast(res.download.message || "已安装"); await loadEngines(); }
        else if (res.download.phase === "cancelled") { toast("已取消"); await loadEngines(); }
        else if (["error", "incomplete"].includes(res.download.phase)) { toast(res.download.error || "下载失败", true); await loadEngines(); }
      }
    }
  }

  async function activateEngine(path) {
    const target = () => store.engine?.instance_verified === false ? "" : stopInstance(store.engine);
    const instance = target();
    const activate = () => api("/api/engines/activate", { path });
    try {
      let res = await activate();
      if (!res.ok && res.error === "引擎正在运行，请先停止再切换") {
        if (!instance || instance !== target()) {
          toast("无法确认原引擎实例，未执行停止，请刷新后再确认", true);
          return poll();
        }
        if (!confirm("引擎正在运行。停止引擎并切换版本？")) return;
        const stopped = await api("/api/engine/stop", { instance });
        if (!stopped.ok) {
          toast(stopped.error, true);
          return poll();
        }
        res = await activate();
      }
      toast(res.message || res.error, !res.ok);
      if (res.ok) {
        runtimeMessage("");
        await poll(); await loadEngines();
        const selected = store.engines?.engines?.find(row => row.active);
        if (selected?.path === path && ["unchecked", "incomplete"].includes(selected.runtime)
            && store.engines.runtime_local && confirm(t("为新选中的引擎检查运行库并准备 Python 依赖？"))) {
          await prepareRuntime();
        }
      }
    } catch {
      toast("请求失败，请检查启动器连接", true);
      await poll();
    }
  }

  function openRemoveDialog(path) {
    const row = ((store.engines || {}).engines || []).find((e) => e.path === path);
    if (!row) return;
    if (row.active) { toast("当前引擎不能移除，先切换到别的版本", true); return; }
    const modal = $("#eng-modal");
    modal.dataset.path = path;
    $("#eng-modal-title").textContent = `移除引擎 v${row.version}`;
    $("#eng-modal-text").textContent = row.path;
    const del = $("#eng-modal-del");
    del.checked = false;
    $("#eng-modal-del-label").textContent =
      `同时删除引擎文件${row.size_mb ? `（${row.size_mb} MB）` : ""}`;
    $("#eng-modal-warn").hidden = true;
    const ok = $("#eng-modal-ok");
    ok.textContent = "移除";
    ok.className = "btn primary";
    modal.hidden = false;
    del.focus();
  }

  function closeRemoveDialog() {
    const modal = $("#eng-modal");
    if (modal) modal.hidden = true;
  }

  async function confirmRemoveEngine() {
    const modal = $("#eng-modal");
    const path = modal.dataset.path || "";
    const deleteFiles = $("#eng-modal-del").checked;
    closeRemoveDialog();
    const res = await api("/api/engines/remove", { path, delete_files: deleteFiles });
    toast(res.message || res.error, !res.ok);
    if (res.ok) await loadEngines();
  }

  async function checkEngineUpdate(force) {
    const btn = $("#eng-check");
    btn.disabled = true;
    btn.textContent = "检查中…";
    try {
      const res = await api(`/api/engines/check?force=${force ? 1 : 0}`);
      await loadEngines();
      if (force) toast(res.update?.error || res.error || "已检查", Boolean(res.update?.error || !res.ok));
    } finally {
      btn.disabled = false;
      btn.textContent = "立即检查";
    }
  }

  function bindEngines() {
    on("#eng-runtime", "click", prepareRuntime);
    // 委托到 document：即使绑定时机早于元素解析也不会失效
    document.addEventListener("click", (ev) => {
      const t = ev.target;
      if (!(t instanceof Element)) return;
      if (t.closest("#eng-modal-cancel")) { ev.preventDefault(); closeRemoveDialog(); return; }
      if (t.closest("#eng-modal-ok")) { ev.preventDefault(); confirmRemoveEngine(); return; }
      if (t.id === "eng-modal") { closeRemoveDialog(); }
    });
    document.addEventListener("change", (ev) => {
      if (ev.target && ev.target.id === "eng-modal-del") {
        const del = $("#eng-modal-del");
        $("#eng-modal-warn").hidden = !del.checked;
        $("#eng-modal-ok").textContent = del.checked ? "删除文件并移除" : "移除";
      }
    });
    document.addEventListener("keydown", (ev) => {
      const modal = $("#eng-modal");
      if (ev.key === "Escape" && modal && !modal.hidden) closeRemoveDialog();
    });
    on("#eng-unhide", "click", async () => {
      const res = await api("/api/engines/unhide", {});
      toast(res.message || res.error, !res.ok);
      if (res.ok) await loadEngines();
    });
    on("#eng-check", "click", () => checkEngineUpdate(true));
    on("#eng-rescan", "click", async () => { await loadEngines(); toast("已重新检测"); });
    on("#eng-open-cur", "click", async () => {
      const active = (store.engines || {}).active || {};
      if (!active.path) { toast("还没有选择引擎", true); return; }
      await api("/api/engines/reveal", { path: active.path });
    });
    on("#eng-release", "click", () => {
      const url = $("#eng-release").dataset.url;
      if (url) window.open(url, "_blank");
    });
    on("#eng-cancel", "click", async () => {
      const btn = $("#eng-cancel");
      if (btn) { btn.disabled = true; }
      const text = $("#eng-dl-text");
      if (text) text.textContent = "正在取消…";
      const res = await api("/api/engines/download/cancel", {});
      toast(res.message || res.error, !res.ok);
    });
    on("#eng-download", "click", async () => {
      const version = $("#eng-download").dataset.version || "";
      const res = await api("/api/engines/download", { version });
      toast(res.message || res.error, !res.ok);
      if (res.ok) {
        if (engPollTimer) clearInterval(engPollTimer);
        engPollTimer = setInterval(pollEngDownload, 900);
        await pollEngDownload();
      }
    });
    // 更新卡片里的选项改动即保存
    const saveEngSettings = async (ev) => {
      const settings = {
        engine_source: $("#eng-source").value,
        engine_mirror: $("#eng-mirror").value,
        engine_auto_check: $("#eng-auto").value === "1",
        engine_include_prerelease: $("#eng-pre").value === "1",
      };
      const res = await api("/api/settings", { settings });
      if (!res.ok) { toast(res.error || "保存失败", true); return; }
      store.settings = res.settings;
      toast("已保存");
      await loadEngines();
      if (ev.target.id !== "eng-mirror" && settings.engine_auto_check) await checkEngineUpdate(false);
    };
    ["#eng-source", "#eng-mirror", "#eng-auto", "#eng-pre"].forEach((sel) => {
      on(sel, "change", saveEngSettings);
    });
    on("#eng-import", "click", async () => {
      const picked = await api("/api/models/pick", { mode: "zip" });
      if (!picked.ok || !picked.path) return;
      const res = await api("/api/engines/import", { zip: picked.path });
      toast(res.message || res.error, !res.ok);
      if (res.ok) await loadEngines();
    });
  }

  function bind() {
    // 概览
    on("#ov-start", "click", async () => { await startEngine(); if (store.page === "overview") go("run"); });
    on("#ov-stop", "click", stopEngine);
    on("#ov-restart", "click", restartEngine);
    // 热门模型（来源在设置里选）
    on("#hot-refresh", "click", () => { loadHot(true); toast("正在刷新榜单…"); });
    on("#hot-source-btn", "click", () => { go("settings"); });
    on("#st-engine-root", "change", async () => {
      const value = $("#st-engine-root").value.trim();
      const res = await api("/api/settings", { settings: { engine_root: value } });
      toast(res.ok ? "已保存引擎仓库" : (res.error || "保存失败"), !res.ok);
      if (res.ok) {
        store.settings = res.settings;
        const hint = $("#st-eng-root-hint");
        if (hint) hint.textContent = value || t("默认：工作区\\engines");
      }
    });
    on("#st-engine-root-reset", "click", async () => {
      $("#st-engine-root").value = "";
      const res = await api("/api/settings", { settings: { engine_root: "" } });
      toast(res.ok ? "已恢复默认引擎仓库" : (res.error || "保存失败"), !res.ok);
      if (res.ok) {
        store.settings = res.settings;
        const hint = $("#st-eng-root-hint");
        if (hint) hint.textContent = t("默认：工作区\\engines");
      }
    });

    async function saveSource() {
      const settings = {
        model_source: $("#st-model-source").value,
        modelscope_token: $("#st-ms-token").value.trim(),
      };
      const res = await api("/api/settings", { settings });
      if (!res.ok) { toast(res.error || "保存失败", true); return; }
      store.settings = res.settings;
      toast("来源已保存");
      await poll();
      fillSettings();
      await loadHot(true);
    }
    on("#st-src-test", "click", async () => { await loadHot(true); toast("已拉取一次榜单"); });

    // 登录账号
    // 密码框被浏览器自动填充时不要误提交：只有人手输入过才算数
    ["#st-auth-pass", "#st-auth-pass2"].forEach((sel) => {
      const el = $(sel);
      if (el) {
        ["input", "keydown", "paste"].forEach((ev) =>
          el.addEventListener(ev, () => { el.dataset.touched = "1"; }));
      }
    });

    async function saveAuth() {
      const user = ($("#st-auth-user").value || "").trim();
      const passEl = $("#st-auth-pass");
      const pass2El = $("#st-auth-pass2");
      const pass = passEl.value || "";
      const pass2 = pass2El.value || "";
      const touched = passEl.dataset.touched === "1" || pass2El.dataset.touched === "1";
      if (!user) { toast("用户名不能为空", true); return; }

      if (pass || pass2) {
        if (!touched) {
          toast("密码框是浏览器自动填的，请手动输入一次", true);
          passEl.value = ""; pass2El.value = "";
          return;
        }
        if (pass !== pass2) { toast("两次输入的密码不一样", true); return; }
        if (pass.length < 8) { toast("密码至少 8 位", true); return; }
        if (!window.confirm("确定修改登录密码？改完之后所有已登录的设备都会掉线。")) return;
      }

      const payload = {
        settings: {
          auth_user: user,
          login_max_fails: Number($("#st-auth-fails").value) || 5,
          login_lock_minutes: Number($("#st-auth-lock").value) || 30,
        },
      };
      if (pass) { payload.password = pass; payload.password_confirm = pass2; }

      const res = await api("/api/settings", payload);
      if (!res.ok) { toast(res.error || "保存失败", true); return; }
      store.settings = res.settings;
      passEl.value = ""; pass2El.value = "";
      delete passEl.dataset.touched;
      delete pass2El.dataset.touched;
      fillSettings();
      toast(pass ? "账号已更新（其它已登录的设备会失效）" : "用户名已保存");
    }
    on("#st-auth-logout", "click", async () => {
      await api("/api/logout", {});
      location.reload();
    });
    on("#st-auth-unlock", "click", async () => {
      const res = await api("/api/auth/unlock", {});
      toast(res.message || res.error || "已处理", !res.ok);
    });

    const localeSelect = $("#st-locale");
    if (localeSelect) {
      localeSelect.addEventListener("change", async () => {
        const value = localeSelect.value;
        if (window.I18N) await window.I18N.setLocale(window.I18N.resolve(value));
        const res = await api("/api/settings", { settings: { locale: value } });
        if (res && res.ok) store.settings = res.settings;
        syncQuickControls();
        toast("界面语言已切换");
      });
    }

    // 侧栏快捷配置：语言 / 配色
    const qTheme = $("#q-theme");
    if (qTheme) {
      qTheme.addEventListener("change", async () => {
        const mode = qTheme.value;
        const res = await api("/api/settings", { settings: { theme: mode } });
        if (!res.ok) { toast(res.error || "保存失败", true); syncQuickControls(); return; }
        store.settings = res.settings;
        applyTheme();
        renderThemePicker();
      });
    }
    const qLocale = $("#q-locale");
    if (qLocale) {
      qLocale.addEventListener("change", async () => {
        const value = qLocale.value;
        if (window.I18N) await window.I18N.setLocale(window.I18N.resolve(value));
        const res = await api("/api/settings", { settings: { locale: value } });
        if (res && res.ok) store.settings = res.settings;
        syncQuickControls();
        toast("界面语言已切换");
      });
    }

    // 外观：白天 / 夜间 / 跟随系统
    $$("[data-theme-opt]").forEach((btn) => {
      btn.addEventListener("click", () => setTheme(btn.dataset.themeOpt));
    });
    if (window.matchMedia) {
      THEME_MQ.addEventListener("change", () => { if (themeMode() === "auto") applyTheme(); });
    }

    // 上下文下拉：切换时更新 KV 估算
    on("#run-ctx", "change", () => {
      $("#run-ctx-note").textContent = ctxNote($("#run-ctx").value);
    });

    // 模型
    on("#md-import", "click", importModel);
    bindEngines();
    on("#md-refresh", "click", loadModels);
    on("#md-path-add", "click", async () => {
      const path = $("#md-path").value.trim();
      if (!path) return;
      const res = await api("/api/models/import", { path });
      toast(res.message || res.error, !res.ok);
      if (res.ok) { $("#md-path").value = ""; await loadModels(); await poll(); }
    });

    // 运行
    on("#run-start", "click", startEngine);
    on("#run-stop", "click", stopEngine);
    on("#run-restart", "click", restartEngine);

    // 对话（性能自测）
    on("#chat-send", "click", sendChat);
    on("#chat-session", "change", ev => {
      if (chats.select(Number(ev.target.value))) changeChat(true);
    });
    on("#chat-new", "click", () => {
      chats.select(null);
      changeChat(true);
    });
    on("#chat-clear", "click", () => {
      chats.select(null, true);
      changeChat(true);
      toast("对话已清空");
    });
    let chatComposing = false;
    on("#chat-text", "compositionstart", () => { chatComposing = true; });
    on("#chat-text", "compositionend", () => { chatComposing = false; });
    on("#chat-text", "blur", () => { chatComposing = false; });
    on("#chat-text", "keydown", (ev) => {
      // 选词交给输入法。部分浏览器先触发 compositionend，确认键仍带有键码 229。
      if (chatComposing || ev.isComposing || ev.keyCode === 229 || ev.defaultPrevented) return;
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        if (!ev.repeat) sendChat();
      }
    });
    ["#chat-temp", "#chat-maxtok", "#chat-effort"].forEach((sel) => {
      $(sel).addEventListener("change", saveChatOpts);
    });
    on("#run-log-level", "change", renderConsole);
    on("#run-log-refresh", "click", () => pollLogs(true));
    on("#run-log-clear", "click", () => {
      ++logId;
      logBusy = false;
      store.logLines = [];
      logNote = "已清空显示，等待新日志";
      renderConsole();
      renderLogPreview();
    });
    on("#run-log-end", "click", () => { $("#run-log").scrollTop = $("#run-log").scrollHeight; });
    document.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-copy]");
      if (!btn || btn.disabled) return;
      const target = $("#" + btn.dataset.copy);
      const text = target ? String(target.textContent || "").trim() : "";
      copyText(text, "已复制", target);
    });


    // 路径扫描
    on("#st-scan", "click", scanPaths);

    // 分层规划
    // 启动参数：改动即自动保存，并顺带刷新占用预估
    RUN_FIELDS.filter(sel => !["#run-model", "#run-gpu-mode", "#run-gpu-share", "#run-running", "#run-lan"].includes(sel))
      .forEach((sel) => {
        on(sel, "input", schedulePlan);
        on(sel, "change", schedulePlan);
      });
    const reload = async () => {
      const res = await api("/api/settings");
      if (!res?.ok) throw new Error("重新读取设置失败");
      ++pollId;
      store.settings = res.settings;
      fillRun();
    };
    planningPanel = window.AdaPlanning.mountRun({ store, run, api, updateRunLock, gpuEditor, reload });
    modelTools = window.createModelTools?.({ store, run, api, updateRunLock, reload, poll, toast, t });
    on("#run-lan", "change", schedulePlan);
    on("#top-engine", "click", () => go("engines"));
    on("#run-model", "change", () => persistCurrentModel($("#run-model").value));
    on("#run-reset", "click", () => {
      if (confirm("恢复所选模型的部署参数或启动器默认值？该模型的自定义参数将被清除，端口保持不变。")) {
        persistCurrentModel($("#run-model").value, true);
      }
    });

    // 检测（现在是设置里的自检卡片）
    on("#dt-run", "click", loadDetect);
    on("#dt-test", "click", testRequest);

    // 设置
    // 设置项改动即保存（500ms 防抖），成功给提示
    ["#st-engine", "#st-watchdog", "#st-autostart", "#st-autostart-hidden",
     "#st-close-action", "#st-auto-model"].forEach((sel) => on(sel, "change", scheduleSettingsSave));
    on("#st-window-mode", "change", scheduleSettingsSave);
    on("#st-model-source", "change", saveSource);
    on("#st-ms-token", "change", saveSource);
    on("#st-auth-user", "change", saveAuth);
    on("#st-auth-fails", "change", saveAuth);
    on("#st-auth-lock", "change", saveAuth);
    on("#st-auth-pass2", "change", () => {
      if (($("#st-auth-pass").value || "") || ($("#st-auth-pass2").value || "")) saveAuth();
    });
    on("#st-web-token", "change", applyWeb);
    on("#run-key", "change", saveApiKey);

    on("#st-autostart", "change", () => {
      $("#st-autostart-hidden").disabled = !$("#st-autostart").checked;
    });
    on("#st-copy-autostart", "click", async () => {
      const info = (await api("/api/state")).autostart || {};
      if (!info.enabled || !info.command) { toast("还没有登记开机自启", true); return; }
      copyText(info.command, "已复制自启命令");
    });

    // 局域网 Web 访问
    async function applyWeb() {
      const enabled = $("#st-web-lan").checked;
      const token = $("#st-web-token").value.trim();
      const res = await api("/api/web", { enabled, token });
      if (res.ok) {
        store.settings = res.settings;
        toast(res.message || "已应用");
        fillSettings();
        await poll();
      } else {
        toast(res.error || res.message || "应用失败", true);
        await poll();
      }
    }
    on("#st-web-gen", "click", async () => {
      const bytes = new Uint8Array(4);
      crypto.getRandomValues(bytes);
      $("#st-web-token").value = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      toast("已生成新访问码，正在应用");
      await applyWeb();
    });
    on("#st-web-copy", "click", () => {
      const web = store.web || {};
      const url = (web.urls || [])[0];
      if (!url) { toast("先开启局域网访问再复制", true); return; }
      copyText(url, "已复制，其他电脑直接在浏览器打开");
    });
    on("#st-web-lan", "change", async () => {
      const tokenInput = $("#st-web-token");
      if ($("#st-web-lan").checked && !tokenInput.value.trim()) {
        const bytes = new Uint8Array(4);
        crypto.getRandomValues(bytes);
        tokenInput.value = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      }
      await applyWeb();
    });
    on("#run-key-gen", "click", async () => {
      const res = await api("/api/settings/key", {});
      if (res.ok) {
        store.settings = res.settings;
        $("#run-key").value = res.settings.api_key;
        toast("已生成新的 API Key，重启引擎后生效");
      }
    });
    on("#run-key-copy", "click", () => {
      const key = $("#run-key").value.trim();
      if (!key) { toast("还没有 API Key，点「生成」", true); return; }
      copyText(key, "已复制 API Key", $("#run-key"));
    });
    async function saveApiKey() {
      const res = await api("/api/settings", { settings: { api_key: $("#run-key").value.trim() } });
      if (!res.ok) { toast(res.error || "保存失败", true); return; }
      store.settings = res.settings;
      toast("API Key 已保存，重启引擎后生效");
    }
    on("#st-dir-add", "click", async () => {
      const picked = await api("/api/models/pick", { mode: "dir" });
      if (picked.ok && picked.path) {
        store.settings.models_dirs = store.settings.models_dirs || [];
        if (!store.settings.models_dirs.includes(picked.path)) store.settings.models_dirs.push(picked.path);
        renderDirs();
      }
    });
    on("#st-open-data", "click", async () => {
      const info = await api("/api/data-dir");
      if (info.ok && info.path) await api("/api/models/reveal", { path: info.path });
    });
    $$("[data-pick]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const picked = await api("/api/models/pick", { mode: btn.dataset.pick });
        if (!picked.ok || !picked.path) return;
        const target = $("#" + btn.dataset.target);
        if (!target) return;
        target.value = picked.path;
        // 浏览选完要触发 change，设置项现在是改动即保存
        target.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });

    // 心跳
    setInterval(() => {
      if (document.hidden) return;
      fetch("api/heartbeat", { method: "POST" }).catch(() => {});
    }, 4000);
  }

  /* ---------------- 启动 ---------------- */
  async function boot() {
    bind();
    restoreChatOpts();
    try {
      const net = await api("/api/net");
      if (net.ok) store.ips = net.ips || [];
    } catch { /* 忽略 */ }
    await poll();          // 先把状态拿回来，再渲染页面，避免用空表单覆盖配置
    await loadModels();
    await refreshHw();     // 运行页的显卡勾选项需要先拿到硬件列表
    go((location.hash || "#overview").slice(1));
    loadHot(false);
    setInterval(() => { if (!document.hidden) refreshHw(); }, 3000);
    setInterval(() => { if (!document.hidden && !polling) poll(); }, 1500);
    setInterval(() => { if (!document.hidden && ["run", "overview"].includes(store.page)) pollLogs(); }, 1000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
    window.addEventListener("resize", () => { if (store.page === "monitor") renderExpertMap(); });
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
