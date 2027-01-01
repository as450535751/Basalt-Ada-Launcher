/* 每个页面独立选择请求目标；只在用户发送时允许触发一次经确认的加载。 */
window.createServiceView = function (store, onChoice, t) {
  const $ = (id) => document.getElementById(id);
  const pickers = Array.from(document.querySelectorAll("[data-request-target]"));
  const states = {
    loaded: "已加载", loading: "加载中", unloaded: "未加载", asleep: "模型休眠", ready: "可按需加载",
    external_sleep: "显式休眠", paused: "服务已暂停", failed: "加载失败",
    missing: "模型已移除", empty: "暂无模型", unknown: "状态未确认", choose: "请选择请求模型",
  };
  let choice = null;
  let pending = false;

  function path(url) {
    if (!choice) return url;
    return `${url}?${new URLSearchParams(choice)}`;
  }

  function canSend(e) {
    return !!(e?.request_model && e.instance && e.instance_verified !== false &&
      e.online !== false && e.running !== false &&
      !pending && (!choice || (e.instance === choice.instance && e.request_model === choice.target)) && !e.error &&
      (!e.loading || (e.loaded && e.model && e.model !== e.request_model && !e.model_state)) &&
      !e.external_sleep && !e.paused);
  }

  function hint(e) {
    if (pending) return "正在确认请求模型…";
    if (e.external_sleep || e.paused) return "请在原服务中恢复，启动器不会自动唤醒。";
    if (e.error) return e.error;
    if (e.instance_verified === false) return "无法确认服务实例，已禁用对话和测试请求。";
    if (choice && e.request_model && choice.target !== e.request_model) return "请求模型已变化，请重新选择。";
    if (e.loading) return "请等待模型加载完成。";
    if (e.model_state === "asleep" && !e.request_model) return "未确认可自动恢复，请在原服务中检查休眠状态。";
    if (e.request_model && !e.loaded) return "发送前会确认加载模型，请留意显存占用。";
    if (e.request_model) return "每条回复下面给出引擎自己测的速度";
    if (["unloaded", "ready"].includes(e.model_state)) return "请选择已加载的模型，或在原服务中加载。";
    return states[e.model_state] || "请先在运行页确认服务和模型";
  }

  function confirmRequest(e) {
    if (!canSend(e)) return false;
    const next = store.settings.alias;
    if (!e.loaded) {
      return window.confirm(t("发送请求将加载或恢复模型 {model}，可能占用显存。继续？", { model: e.request_model }));
    }
    if (next && next !== e.request_model) {
      return window.confirm(t("本次请求将发送给 {model}。下次启动选择的是 {next}。继续？",
        { model: e.request_model, next }));
    }
    return true;
  }

  function fill(select, entries, selected) {
    // 轮询期间不反复重建相同的选项，保留焦点和键盘选择。
    const sig = JSON.stringify(entries);
    if (select.dataset.entries !== sig) {
      select.replaceChildren(...entries.map(([id, text, disabled]) => {
        const option = document.createElement("option");
        option.value = id;
        option.textContent = text;
        option.disabled = !!disabled;
        return option;
      }));
      select.dataset.entries = sig;
    }
    select.value = selected;
  }

  function updateEffort(e) {
    const select = $("chat-effort");
    const caps = e.capabilities || {};
    const known = Array.isArray(caps.efforts);
    const choices = known ? caps.efforts : ["off", "low", "medium", "high", "xhigh"];
    const previous = select.value;
    const value = choices.includes(previous) ? previous
      : previous === "off" && choices.includes("none") ? "none"
      : known ? "" : "off";
    const entries = choices.map(level => [level, level]);
    if (known) entries.unshift(["", t("服务默认") + (caps.default_effort ? ` · ${caps.default_effort}` : "")]);
    fill(select, entries, value);
    select.disabled = !choices.length;
  }

  // 返回待复核的实例和目标，供对话判断是否继续等待。它们不能作为发送依据。
  function observe(e, prev) {
    // 未能读取监听进程时，只有端口的占位标识不能证明实例已更换。
    const unverified = e.instance_verified === false;
    const instance = unverified && !e.owned && !e.listener_pid ? "" : e.instance;
    const portChanged = prev.port && e.port && prev.port !== e.port;
    if (portChanged || e.phase === "checking" || (instance && choice && choice.instance !== instance)) choice = null;
    pending = false;
    // 只展示原目标，不复用上一次的可选列表、加载状态或发送许可。
    const waiting = unverified && !portChanged;
    const last = waiting && (!instance || instance === store.chat.instance) ? store.chat.model : "";
    const rows = unverified ? [] : e.model_states || [];
    const entries = rows.map(row => [row.id, `${row.id} · ${t(states[row.state] || states.unknown)}`, !row.selectable]);
    const selected = unverified ? choice?.target || last : e.target_model || e.request_model || "";
    if (selected && !rows.some(row => row.id === selected)) {
      entries.unshift([selected, `${selected} · ${t(unverified ? states.unknown : states.missing)}`, true]);
    }
    if (!selected) entries.unshift(["", t("请选择请求模型"), true]);
    for (const select of pickers) {
      select.parentElement.hidden = unverified ? !selected : !e.online || (!rows.length && !selected);
      fill(select, entries, selected);
      select.disabled = !rows.some(row => row.selectable && row.id !== selected);
    }
    if (unverified) $("chat-effort").disabled = true;
    else updateEffort(e);
    return waiting ? { instance: instance || choice?.instance, target: choice?.target } : null;
  }

  for (const select of pickers) {
    select.addEventListener("change", () => {
      const e = store.engine;
      if (select.disabled || !e?.online || !e.instance || e.instance_verified === false ||
          !e.model_states?.some(r => r.id === select.value && r.selectable)) return;
      choice = { instance: e.instance, target: select.value };
      pending = true;
      for (const picker of pickers) {
        picker.value = choice.target;
        picker.disabled = true;
      }
      $("chat-send").disabled = $("dt-test").disabled = true;
      $("chat-hint").textContent = hint(e);
      onChoice(choice);
    });
  }

  function version(value, variant) {
    const family = variant === "ada" ? "Basalt-Ada" : variant === "official" ? "Basalt" : "";
    return [family, value ? `v${value}` : t("版本未知")].filter(Boolean).join(" ");
  }

  function versions(e) {
    const local = version(store.engineVersion, store.engineVariant);
    const online = version(e.service_version, e.service_variant);
    $("top-engine").textContent = t("本地 {v}", { v: local });
    $("top-service").hidden = !e.online;
    $("top-service").textContent = e.online ? t("服务 {v}", { v: online }) : "";
    $("ov-engine-name").textContent = e.online ? (e.external ? "外部服务" : "在线服务") : "本地引擎";
    $("ov-engine-ver").textContent = e.online ? online : local;
    $("ov-local-engine").textContent = e.online ? `${t("本地引擎")} · ${local}` : "";
    $("ov-branch").textContent = e.online && !["ada", "official"].includes(e.service_variant)
      ? "服务分支未确认" : "";
  }

  function capabilities(e) {
    const c = e.capabilities || {};
    const parts = [];
    const ctx = e.live?.context?.max_positions || c.context || e.reported_context;
    if (ctx) parts.push(`${t("上下文")} ${Number(ctx).toLocaleString()}`);
    if (c.kv || e.reported_kv) parts.push(`KV ${c.kv || e.reported_kv}`);
    if (c.kv_supported?.length) parts.push(`${t("KV 支持")} ${c.kv_supported.join(" / ")}`);
    if (c.kv_default) parts.push(`${t("KV 默认")} ${c.kv_default}`);
    if (c.kv_experimental?.length) parts.push(`${t("KV 实验性")} ${c.kv_experimental.join(" / ")}`);
    const inputs = c.input_modalities;
    if (inputs?.length) parts.push(`${t("输入")} ${inputs.join(" / ")}`);
    const vision = c.vision_enabled === false ? "视觉已关闭"
      : c.vision_available === false ? "视觉不可用" : c.vision_available === true ? "视觉可用"
      : c.vision_enabled === true ? "视觉已开启" : inputs?.includes("image") ? "支持图像输入"
      : inputs?.length ? "不支持图像输入" : "视觉未确认";
    parts.push(t(vision));
    if (c.efforts?.length) parts.push(`${t("思考")} ${c.efforts.join(" / ")}`);
    if (c.default_effort) parts.push(`${t("默认档位")} ${c.default_effort}`);
    return parts.join(" · ");
  }

  return { path, canSend, hint, confirmRequest, observe, versions, capabilities,
    current: e => e.paused || e.external_sleep ? "" : e.current_model,
    state: e => states[e.model_state] };
};
