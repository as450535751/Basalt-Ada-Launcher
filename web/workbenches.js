/* Agent 工作台：仅本机启动器可用，独立管理页面与概览快捷入口。 */
window.createWorkbenchesView = function ({ api, toast, copyText, go, t, stateText, modelState }) {
  const byId = (id) => document.getElementById(id);
  const navBtn = () => document.querySelector('.nav-item[data-page="workbenches"]');
  const pageEl = () => byId("page-workbenches");
  const ovCard = () => byId("ov-workbench");

  let enabled = false;
  let currentPage = "";
  let items = [];
  let defaultId = "";
  let autoOpen = false;
  let loaded = false;
  let attemptedLoad = false;
  let attemptedScan = false;
  let busy = false;
  let pendingAction = "";
  let reqSeq = 0;
  let error = "";
  let editingId = "";
  let editingValue = "";
  let editingError = "";
  let engine = null;
  let launcherDown = false;
  let otherSig = "";

  function translate(key, vars) {
    return typeof t === "function" ? t(key, vars) : key;
  }

  function normalizeItems(raw) {
    if (!Array.isArray(raw)) return [];
    return raw
      .filter((x) => x && typeof x === "object" && typeof x.id === "string" && x.id.length > 0)
      .map((x) => ({
        id: x.id,
        name: typeof x.name === "string" ? x.name : "",
        path: typeof x.path === "string" ? x.path : "",
        source: x.source === "custom" ? "custom" : "detected",
        available: x.available === true,
      }));
  }

  function isValidSnapshot(res) {
    return Boolean(res && res.ok === true && Array.isArray(res.items));
  }

  function safeError(res) {
    if (res && typeof res.error === "string" && res.error.trim()) return res.error.trim();
    return "请求失败，请检查启动器连接";
  }

  function findItem(id) {
    return id ? items.find((x) => x.id === id) || null : null;
  }

  function defaultItem() {
    return findItem(defaultId);
  }

  function node(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }

  function confirmedConnection() {
    const e = engine || {};
    const verified = e.instance_verified !== false;
    const online = !launcherDown && e.online === true && verified;
    const apiUrl = online && typeof e.api_url === "string" ? e.api_url.trim() : "";
    const requestModel = online && typeof e.request_model === "string" ? e.request_model.trim() : "";
    return { e, verified, online, apiUrl, requestModel };
  }

  function renderConnection() {
    const { e, verified, online, apiUrl, requestModel } = confirmedConnection();
    const phase = e.phase || "idle";
    const dotPhase = launcherDown || !verified ? "error" : (phase === "external" ? "loaded" : phase);
    const label = launcherDown
      ? "启动器连接中断"
      : !verified
        ? "状态未确认"
        : (e.external_sleep || e.paused)
          ? modelState(e)
          : (stateText[phase] || phase);

    const dot = byId("wb-svc-dot");
    if (dot) dot.className = "dot dot-" + dotPhase;
    const stateEl = byId("wb-svc-state");
    if (stateEl) stateEl.textContent = translate(label);

    const apiEl = byId("wb-api-url");
    if (apiEl) {
      apiEl.textContent = apiUrl || "—";
      apiEl.title = apiUrl || "";
    }
    const apiCopy = byId("wb-copy-api");
    if (apiCopy) apiCopy.disabled = !apiUrl;

    const modelEl = byId("wb-request-model");
    if (modelEl) {
      modelEl.textContent = requestModel || "—";
      modelEl.title = requestModel || "";
    }
    const modelCopy = byId("wb-copy-model");
    if (modelCopy) modelCopy.disabled = !requestModel;

    const noteEl = byId("wb-conn-note");
    if (noteEl) {
      const msg = launcherDown
        ? "与启动器连接中断，已禁用复制。请确认启动器运行状态。"
        : !verified
          ? "当前服务实例未确认，已禁用复制，不使用下次启动配置代替。离线或未确认时仍可直接打开工作台。"
          : !online
            ? "引擎当前离线，已禁用复制，不使用下次启动配置代替。手动打开工作台不受引擎状态影响。"
            : (!apiUrl || !requestModel)
              ? "服务已在线，但部分在线字段尚未提供；缺失项已禁用复制，不使用下次启动配置代替。"
              : "服务已在线并已确认，可分别复制实际 API 地址与本次请求模型。手动打开工作台与引擎状态解耦。";
      noteEl.textContent = translate(msg);
    }
  }

  function syncOtherSelect(candidates) {
    const wrap = byId("ov-workbench-other-wrap");
    const sel = byId("ov-workbench-other");
    const btn = byId("ov-workbench-other-open");
    if (!wrap || !sel || !btn) return;
    if (!loaded || !candidates.length) {
      wrap.hidden = true;
      otherSig = "";
      sel.replaceChildren();
      btn.disabled = true;
      return;
    }
    wrap.hidden = false;
    const entries = candidates.map((it) => [it.id, it.name || it.path]);
    const sig = JSON.stringify(entries);
    const prev = sel.value;
    if (sig !== otherSig) {
      const frag = document.createDocumentFragment();
      for (const [id, label] of entries) {
        const opt = document.createElement("option");
        opt.value = id;
        opt.textContent = label;
        frag.appendChild(opt);
      }
      sel.replaceChildren(frag);
      otherSig = sig;
    }
    if (prev && candidates.some((it) => it.id === prev)) sel.value = prev;
    else sel.value = candidates[0].id;
    sel.disabled = busy;
    btn.disabled = busy || !sel.value;
  }

  function renderOverview() {
    const card = ovCard();
    if (!card) return;
    card.hidden = !enabled;
    if (!enabled) return;

    const def = defaultItem();
    const defAvail = Boolean(def && def.available);
    const avail = items.filter((x) => x.available);
    const others = defAvail ? avail.filter((x) => x.id !== defaultId) : avail;

    const badge = byId("ov-workbench-badge");
    const missingBadge = byId("ov-workbench-missing");
    const nameEl = byId("ov-workbench-name");
    const subEl = byId("ov-workbench-sub");
    const openBtn = byId("ov-workbench-open");
    const retryBtn = byId("ov-workbench-retry");

    if (badge) badge.hidden = !def;
    if (missingBadge) missingBadge.hidden = !(def && !def.available);
    if (openBtn) {
      openBtn.disabled = busy || !loaded || !defAvail;
      openBtn.textContent = pendingAction === "open"
        ? translate("打开中…")
        : translate("打开默认工作台");
    }
    if (retryBtn) {
      retryBtn.hidden = !error || busy;
      retryBtn.disabled = busy;
    }

    if (nameEl && subEl) {
      if (!loaded && busy) {
        nameEl.textContent = translate("正在读取工作台…");
        subEl.textContent = translate("读取本机已登记的桌面工作台列表");
      } else if (error && !loaded) {
        nameEl.textContent = translate("无法读取工作台");
        subEl.textContent = translate(error);
      } else if (!items.length) {
        nameEl.textContent = translate("还没有登记工作台");
        subEl.textContent = translate("进入「Agent 工作台」自动检测已安装程序或手动添加");
      } else if (!def) {
        nameEl.textContent = translate("未设置默认工作台");
        subEl.textContent = error
          ? translate(error)
          : translate(avail.length
            ? "可临时打开下方可用工作台，或进入管理设置默认项"
            : "已登记的工作台程序均缺失，请进入管理重新检测或添加");
      } else if (!def.available) {
        nameEl.textContent = def.name || def.path;
        subEl.textContent = error
          ? translate(error)
          : translate("默认工作台程序缺失，请重新检测、更换默认项或重新添加");
      } else {
        nameEl.textContent = def.name || def.path;
        subEl.textContent = error
          ? translate(error)
          : translate(autoOpen
            ? "已开启引擎就绪后自动打开 · 引擎离线时也可手动打开"
            : "手动打开与引擎解耦 · 引擎离线时也可直接启动");
      }
    }

    syncOtherSelect(others);
  }

  function renderPageControls() {
    const scanBtn = byId("wb-scan");
    const pickBtn = byId("wb-pick");
    const autoBox = byId("wb-auto");
    const countEl = byId("wb-count");
    const defSummary = byId("wb-default-summary");
    const autoStatus = byId("wb-auto-status");
    const errBox = byId("wb-error");
    const errText = byId("wb-error-text");
    const errRetry = byId("wb-error-retry");
    const statusBox = byId("wb-status");

    if (scanBtn) {
      scanBtn.disabled = busy || !enabled;
      scanBtn.textContent = pendingAction === "scan" ? translate("检测中…") : translate("重新检测");
    }
    if (pickBtn) {
      pickBtn.disabled = busy || !enabled;
      pickBtn.textContent = pendingAction === "pick" ? translate("添加中…") : translate("添加程序…");
    }

    const def = defaultItem();
    const defAvail = Boolean(def && def.available);
    const missingCount = items.filter((x) => !x.available).length;

    if (countEl) {
      if (!loaded && busy) countEl.textContent = translate("检测中…");
      else if (!items.length) countEl.textContent = "—";
      else if (missingCount > 0) countEl.textContent = translate("{n} 个工作台（{m} 项缺失）", { n: items.length, m: missingCount });
      else countEl.textContent = translate("{n} 个工作台", { n: items.length });
    }

    if (defSummary) {
      if (!def) defSummary.textContent = translate("未设置默认项");
      else if (!def.available) defSummary.textContent = translate("默认：{name}（程序缺失）", { name: def.name });
      else defSummary.textContent = translate("默认：{name}", { name: def.name });
    }

    if (autoBox) {
      if (pendingAction !== "auto") autoBox.checked = Boolean(autoOpen && defAvail);
      autoBox.disabled = busy || !enabled || !loaded || !defAvail;
    }

    if (autoStatus) {
      let reason = "";
      if (loaded) {
        if (!items.length) reason = "请先检测或添加工作台并设为默认项，才能开启自动打开。";
        else if (!def) reason = "需先设置一个可用的默认工作台，才能开启就绪后自动打开。";
        else if (!def.available) reason = "默认工作台程序缺失，已禁用自动打开；请重新检测、更换默认项或重新添加程序。";
      }
      autoStatus.hidden = !reason;
      autoStatus.textContent = reason ? translate(reason) : "";
    }

    if (errBox && errText) {
      errBox.hidden = !error;
      errText.textContent = error ? translate(error) : "";
      if (errRetry) errRetry.disabled = busy;
    }

    if (statusBox) {
      let info = "";
      if (pendingAction === "scan") info = "正在检测本机工作台…";
      else if (loaded && items.length > 0 && !def && !error) info = "尚未设置默认工作台；请在下方列表中选择一项点击「设为默认」。";
      statusBox.hidden = !info;
      statusBox.textContent = info ? translate(info) : "";
    }
  }

  function renderList() {
    const listEl = byId("wb-list");
    const emptyEl = byId("wb-empty");
    if (!listEl || !emptyEl) return;

    if (!enabled) {
      listEl.replaceChildren();
      emptyEl.hidden = true;
      return;
    }

    emptyEl.hidden = !loaded || items.length > 0;

    const frag = document.createDocumentFragment();
    for (const item of items) {
      const isDefault = item.id === defaultId;
      const isEditing = editingId === item.id;
      const row = node("div", "wb-item" + (isDefault ? " is-default" : "") + (!item.available ? " is-missing" : ""));
      row.dataset.wbId = item.id;

      const main = node("div", "wb-item-main");
      const head = node("div", "wb-item-head");

      if (isEditing) {
        const form = node("form", "wb-rename-form");
        const input = node("input", "wb-rename-input");
        input.type = "text";
        input.maxLength = 80;
        input.value = editingValue;
        input.disabled = busy;
        input.setAttribute("aria-label", translate("工作台名称"));

        const saveBtn = node("button", "btn small primary", pendingAction === "rename" ? translate("保存中…") : translate("保存"));
        saveBtn.type = "submit";
        saveBtn.disabled = busy;

        const cancelBtn = node("button", "btn small ghost", translate("取消"));
        cancelBtn.type = "button";
        cancelBtn.disabled = busy;

        const errEl = node("div", "wb-rename-err", editingError ? translate(editingError) : "");
        errEl.setAttribute("role", "alert");
        errEl.hidden = !editingError;

        input.addEventListener("input", () => {
          editingValue = input.value;
          if (editingError) {
            editingError = "";
            errEl.hidden = true;
            errEl.textContent = "";
          }
        });
        input.addEventListener("keydown", (ev) => {
          if (ev.key === "Escape") {
            ev.preventDefault();
            if (!busy) cancelRename(item.id);
          }
        });
        cancelBtn.addEventListener("click", () => {
          if (!busy) cancelRename(item.id);
        });
        form.addEventListener("submit", (ev) => {
          ev.preventDefault();
          submitRename(item, input, errEl);
        });

        form.append(input, saveBtn, cancelBtn, errEl);
        head.appendChild(form);
      } else {
        head.appendChild(node("div", "wb-item-name", item.name || item.path));
      }

      const tags = node("div", "wb-tags");
      if (isDefault) tags.appendChild(node("span", "wb-tag wb-tag-default", translate("默认")));
      tags.appendChild(node("span", "wb-tag wb-tag-source", translate(item.source === "custom" ? "手动添加" : "自动检测")));
      if (!item.available) tags.appendChild(node("span", "wb-tag wb-tag-missing", translate("程序缺失")));
      head.appendChild(tags);
      main.appendChild(head);

      const pathEl = node("div", "wb-item-path", item.path);
      pathEl.title = item.path;
      main.appendChild(pathEl);

      if (!item.available) {
        main.appendChild(node("div", "wb-item-warn", translate("未找到程序文件，可能已移动或卸载。可重新检测、移除此项或重新添加程序。")));
      }

      const actions = node("div", "wb-item-actions");

      const openBtn = node("button", "btn small primary", translate("打开"));
      openBtn.type = "button";
      openBtn.dataset.wbAction = "open";
      openBtn.disabled = busy || !item.available;

      const defBtn = node("button", "btn small", translate(isDefault ? "取消默认" : "设为默认"));
      defBtn.type = "button";
      defBtn.dataset.wbAction = "default";
      defBtn.disabled = busy || (!isDefault && !item.available);

      const renameBtn = node("button", "btn small ghost", translate("改名"));
      renameBtn.type = "button";
      renameBtn.dataset.wbAction = "rename";
      renameBtn.disabled = busy || isEditing;

      const removeBtn = node("button", "btn small ghost wb-btn-danger", translate("移除"));
      removeBtn.type = "button";
      removeBtn.dataset.wbAction = "remove";
      removeBtn.disabled = busy;

      actions.append(openBtn, defBtn, renameBtn, removeBtn);
      row.append(main, actions);
      frag.appendChild(row);
    }

    listEl.replaceChildren(frag);
  }

  function renderPage() {
    renderPageControls();
    renderList();
    renderConnection();
  }

  function setListButtonsDisabled(disabled) {
    const listEl = byId("wb-list");
    if (!listEl) return;
    listEl.querySelectorAll("button, input").forEach((el) => {
      if (disabled) {
        el.disabled = true;
      }
    });
  }

  function applySnapshot(res) {
    items = normalizeItems(res.items);
    const rawDef = typeof res.default_id === "string" ? res.default_id : "";
    defaultId = rawDef && items.some((x) => x.id === rawDef) ? rawDef : "";
    autoOpen = res.auto_open === true;
    loaded = true;
    error = "";
    if (editingId && !items.some((x) => x.id === editingId)) {
      editingId = "";
      editingValue = "";
      editingError = "";
    }
    renderOverview();
    renderPage();
  }

  function cancelRename(targetId) {
    editingId = "";
    editingValue = "";
    editingError = "";
    renderList();
    if (targetId) {
      const listEl = byId("wb-list");
      const row = listEl && Array.from(listEl.children).find((el) => el.dataset.wbId === targetId);
      const btn = row && row.querySelector('[data-wb-action="rename"]');
      if (btn) btn.focus();
    }
  }

  function startRename(id) {
    if (busy || !enabled) return;
    const item = findItem(id);
    if (!item) return;
    editingId = item.id;
    editingValue = item.name;
    editingError = "";
    renderList();
    const listEl = byId("wb-list");
    const input = listEl && listEl.querySelector(".wb-rename-input");
    if (input) {
      input.focus();
      input.select();
    }
  }

  async function submitRename(item, input, errEl) {
    if (busy || !enabled) return;
    const trimmed = String(input.value || "").trim();
    if (!trimmed || trimmed.length > 80) {
      editingError = "名称需为 1–80 个字符";
      errEl.textContent = translate(editingError);
      errEl.hidden = false;
      input.focus();
      return;
    }
    if (trimmed === item.name) {
      cancelRename(item.id);
      return;
    }
    await runAction("rename", { id: item.id, name: trimmed });
  }

  function clearAndHide(redirectIfOnPage) {
    const wasOnPage = currentPage === "workbenches";
    enabled = false;
    ++reqSeq;
    busy = false;
    pendingAction = "";
    items = [];
    defaultId = "";
    autoOpen = false;
    loaded = false;
    attemptedLoad = false;
    attemptedScan = false;
    error = "";
    editingId = "";
    editingValue = "";
    editingError = "";
    otherSig = "";

    const nav = navBtn();
    if (nav) nav.hidden = true;
    const card = ovCard();
    if (card) card.hidden = true;
    const page = pageEl();
    if (page) page.hidden = true;

    const listEl = byId("wb-list");
    if (listEl) listEl.replaceChildren();
    const otherSel = byId("ov-workbench-other");
    if (otherSel) otherSel.replaceChildren();
    const openBtn = byId("ov-workbench-open");
    if (openBtn) openBtn.disabled = true;
    const autoBox = byId("wb-auto");
    if (autoBox) {
      autoBox.checked = false;
      autoBox.disabled = true;
    }
    const nameEl = byId("ov-workbench-name");
    if (nameEl) nameEl.textContent = "";
    const subEl = byId("ov-workbench-sub");
    if (subEl) subEl.textContent = "";

    renderConnection();
    if (redirectIfOnPage && wasOnPage) {
      currentPage = "overview";
      go("overview");
    }
  }

  async function triggerLoad() {
    if (!enabled) return false;
    if (busy) return false;
    attemptedLoad = true;
    const seq = ++reqSeq;
    busy = true;
    pendingAction = "load";
    error = "";
    renderOverview();
    renderPageControls();

    const res = await api("/api/workbenches").catch(() => ({ ok: false, error: "请求失败，请检查启动器连接" }));
    if (seq !== reqSeq || !enabled) return false;
    busy = false;
    pendingAction = "";

    if (res && res.auth) {
      clearAndHide(true);
      return false;
    }
    if (isValidSnapshot(res)) {
      applySnapshot(res);
      return true;
    }
    error = safeError(res);
    renderOverview();
    renderPage();
    return false;
  }

  async function runAction(action, body, opts = {}) {
    if (!enabled) return false;
    if (busy) {
      if (!(pendingAction === "load" && action === "scan")) return false;
    }
    if (action === "scan") {
      attemptedScan = true;
      attemptedLoad = true;
    }
    const seq = ++reqSeq;
    busy = true;
    pendingAction = action;
    if (action !== "rename") error = "";
    else editingError = "";

    renderOverview();
    renderPageControls();
    if (action === "rename") {
      const listEl = byId("wb-list");
      if (listEl) listEl.querySelectorAll("button, input").forEach((el) => { el.disabled = true; });
    } else {
      setListButtonsDisabled(true);
    }

    const res = await api("/api/workbenches/" + action, body).catch(() => ({ ok: false, error: "请求失败，请检查启动器连接" }));
    if (seq !== reqSeq || !enabled) return false;
    busy = false;
    pendingAction = "";

    if (res && res.auth) {
      clearAndHide(true);
      return false;
    }
    if (isValidSnapshot(res)) {
      const prevDefault = defaultId;
      const prevAuto = autoOpen;
      if (action === "rename") {
        editingId = "";
        editingValue = "";
        editingError = "";
      } else if (action === "remove" && body && editingId === body.id) {
        editingId = "";
        editingValue = "";
        editingError = "";
      }
      applySnapshot(res);

      if (action === "scan") {
        if (opts.manual) {
          toast(items.length
            ? translate("检测完成，共 {n} 个工作台", { n: items.length })
            : translate("检测完成，未发现已安装的工作台"));
        }
      } else if (action === "pick") {
        toast(res.cancelled === true ? translate("已取消选择") : translate("已添加工作台"));
      } else if (action === "rename") {
        toast(translate("已更新名称"));
      } else if (action === "remove") {
        toast(prevDefault === body.id && prevAuto
          ? translate("已移除默认工作台，自动打开已关闭")
          : translate("已从列表移除"));
      } else if (action === "default") {
        if (!body.id) toast(translate("已取消默认工作台"));
        else if (prevAuto && !autoOpen) toast(translate("已设为默认工作台，自动打开已重置为关闭"));
        else toast(translate("已设为默认工作台"));
      } else if (action === "auto") {
        toast(autoOpen ? translate("已开启引擎就绪后自动打开") : translate("已关闭自动打开"));
      } else if (action === "open") {
        const label = opts.name || (findItem(body.id) && findItem(body.id).name) || "";
        toast(label
          ? translate("已向 Windows 发起启动：{name}", { name: label })
          : translate("已向 Windows 发起启动"));
      }
      return true;
    }

    const msg = safeError(res);
    toast(translate(msg), true);
    if (action === "rename") {
      editingError = msg;
      renderOverview();
      renderPage();
      const input = byId("wb-list") && byId("wb-list").querySelector(".wb-rename-input");
      if (input) input.focus();
    } else {
      error = msg;
      renderOverview();
      renderPage();
    }
    return false;
  }

  function bindEvents() {
    const scanBtn = byId("wb-scan");
    if (scanBtn) {
      scanBtn.addEventListener("click", () => {
        runAction("scan", {}, { manual: true });
      });
    }
    const pickBtn = byId("wb-pick");
    if (pickBtn) {
      pickBtn.addEventListener("click", () => {
        runAction("pick", {});
      });
    }
    const autoBox = byId("wb-auto");
    if (autoBox) {
      autoBox.addEventListener("change", () => {
        if (!enabled || busy) {
          autoBox.checked = autoOpen;
          return;
        }
        const def = defaultItem();
        if (!def || !def.available) {
          autoBox.checked = false;
          return;
        }
        runAction("auto", { enabled: Boolean(autoBox.checked) });
      });
    }
    const errRetry = byId("wb-error-retry");
    if (errRetry) {
      errRetry.addEventListener("click", () => {
        if (!attemptedScan && currentPage === "workbenches") runAction("scan", {}, { manual: true });
        else if (!loaded) triggerLoad();
        else runAction("scan", {}, { manual: true });
      });
    }

    const listEl = byId("wb-list");
    if (listEl) {
      listEl.addEventListener("click", (ev) => {
        const target = ev.target instanceof Element ? ev.target.closest("[data-wb-action]") : null;
        if (!target || target.disabled || busy || !enabled) return;
        const row = target.closest("[data-wb-id]");
        const id = row ? row.dataset.wbId : "";
        const action = target.dataset.wbAction;
        const item = findItem(id);
        if (!id || !item) return;
        if (action === "open") {
          if (!item.available) return;
          runAction("open", { id }, { name: item.name });
        } else if (action === "default") {
          const isDefault = id === defaultId;
          if (!isDefault && !item.available) return;
          runAction("default", { id: isDefault ? "" : id });
        } else if (action === "rename") {
          startRename(id);
        } else if (action === "remove") {
          runAction("remove", { id });
        }
      });
    }

    const apiCopy = byId("wb-copy-api");
    if (apiCopy) {
      apiCopy.addEventListener("click", () => {
        const { apiUrl } = confirmedConnection();
        if (!apiUrl) return;
        copyText(apiUrl, translate("已复制 API 地址"), byId("wb-api-url"));
      });
    }
    const modelCopy = byId("wb-copy-model");
    if (modelCopy) {
      modelCopy.addEventListener("click", () => {
        const { requestModel } = confirmedConnection();
        if (!requestModel) return;
        copyText(requestModel, translate("已复制请求模型"), byId("wb-request-model"));
      });
    }

    const ovOpen = byId("ov-workbench-open");
    if (ovOpen) {
      ovOpen.addEventListener("click", () => {
        const def = defaultItem();
        if (!def || !def.available || busy || !enabled) return;
        runAction("open", { id: def.id }, { name: def.name });
      });
    }
    const ovOtherSel = byId("ov-workbench-other");
    if (ovOtherSel) {
      ovOtherSel.addEventListener("change", () => {
        const btn = byId("ov-workbench-other-open");
        if (btn) btn.disabled = busy || !ovOtherSel.value;
      });
    }
    const ovOtherOpen = byId("ov-workbench-other-open");
    if (ovOtherOpen) {
      ovOtherOpen.addEventListener("click", () => {
        const sel = byId("ov-workbench-other");
        const id = sel ? sel.value : "";
        const item = findItem(id);
        if (!item || !item.available || busy || !enabled) return;
        runAction("open", { id }, { name: item.name });
      });
    }
    const ovRetry = byId("ov-workbench-retry");
    if (ovRetry) {
      ovRetry.addEventListener("click", () => {
        triggerLoad();
      });
    }
    const ovManage = byId("ov-workbench-manage");
    if (ovManage) {
      ovManage.addEventListener("click", () => {
        if (!enabled) return;
        go("workbenches");
        location.hash = "workbenches";
      });
    }

    document.addEventListener("i18n:change", () => {
      renderConnection();
      if (!enabled) return;
      renderOverview();
      renderPageControls();
      if (!editingId) renderList();
    });
  }

  bindEvents();

  return {
    isEnabled() {
      return enabled;
    },
    sync(web, eng) {
      engine = eng || null;
      launcherDown = false;
      const nextEnabled = Boolean(web && web.workbenches_local === true && !web.remote);
      if (!nextEnabled) {
        clearAndHide(true);
        return;
      }
      const becameEnabled = !enabled;
      enabled = true;
      const nav = navBtn();
      if (nav) nav.hidden = false;
      const card = ovCard();
      if (card) card.hidden = false;

      renderConnection();
      if (becameEnabled) {
        renderOverview();
        renderPageControls();
        if (currentPage === "workbenches" && !attemptedScan) {
          runAction("scan", {}, { manual: false });
        } else if (currentPage === "overview" && !attemptedLoad) {
          triggerLoad();
        }
      }
    },
    observeEngine(eng) {
      engine = eng || null;
      launcherDown = false;
      renderConnection();
    },
    observeUnavailable(authFailed) {
      engine = { phase: "error", instance_verified: false, online: false, error: "启动器连接中断" };
      if (authFailed || !enabled) {
        clearAndHide(true);
      } else {
        launcherDown = true;
        renderConnection();
      }
    },
    onPage(page) {
      currentPage = page;
      if (!enabled) {
        const pageNode = pageEl();
        if (pageNode) pageNode.hidden = true;
        return;
      }
      renderConnection();
      if (page === "overview") {
        renderOverview();
        if (!attemptedLoad && !busy) triggerLoad();
      } else if (page === "workbenches") {
        renderPage();
        if (!attemptedScan && (!busy || pendingAction === "load")) {
          runAction("scan", {}, { manual: false });
        }
      }
    },
  };
};
