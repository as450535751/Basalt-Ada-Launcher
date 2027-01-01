/* Logical IDs go to the engine; hardware samples use nvidia-smi physical indices. */
(() => {
  "use strict";
  const parts = text => String(text).split(",").map(s => s.trim());
  const label = d => `GPU ${d.id}` + (d.id === d.physical ? "" : `（物理 GPU ${d.physical}）`);

  function inventory(hw) {
    const view = hw?.gpu_view;
    const rows = new Map((hw?.gpus || []).map(g => [g.index, g]));
    if (view?.error || !view?.devices?.length || view.devices.some(d => !rows.has(d.physical))) {
      return { devices: [], error: view?.error || "等待确认可见 GPU 和设备顺序" };
    }
    return { devices: view.devices.map(d => ({ ...d, gpu: rows.get(d.physical) })), error: "" };
  }

  // A running service can have different devices from the form for its next launch.
  function ordered(hw, engine, settings) {
    const { devices } = inventory(hw);
    const active = engine?.running ? engine.active_config?.models?.[0] : settings;
    const spec = active?.gpu;
    const ids = spec === "all" ? devices.map(d => d.id) : (spec == null ? [] : parts(spec).map(Number));
    const selected = ids.map(id => devices.find(d => d.id === id));
    const known = selected.every(Boolean) && new Set(ids).size === ids.length;
    const positions = new Map(known ? selected.map((d, i) => [d.physical, i]) : []);
    const pool = (active?.["gpu-mode"] ?? active?.gpu_mode) === "pool";
    return (hw?.gpus || []).map(g => {
      const pos = positions.get(g.index);
      const rank = pos ?? Infinity;
      const role = pos == null ? "" : pos === 0 ? (pool ? "主卡 · 副本" : "主卡") : pool ? "副本" : "副卡";
      return { ...g, rank, role, deviceLabel: pos == null ? `物理 GPU ${g.index}` : label(selected[pos]) };
    }).sort((a, b) => a.rank - b.rank || a.index - b.index);
  }

  function mount($, changed, notify) {
    const box = $("#run-gpus"), mode = $("#run-gpu-mode"), share = $("#run-gpu-share");
    const slots = $("#run-running"), all = $("#run-gpu-all"), status = $("#run-gpu-status");
    const tensor = mode.querySelector('option[value="tensor"]');
    let devices = [], ids = [], deviceError = "", errors = {}, support = {}, signature = null;
    let locked = false;

    function tensorReason() {
      if (ids.length !== 2) return "tensor 仅支持双卡";
      if (support.ok !== true) return support.reason || "tensor 未开放：尚未确认当前模型包和引擎构建";
      if (ids.some(id => devices.find(d => d.id === id)?.gpu.compute !== support.compute)) {
        return `tensor 需要两张算力 ${support.compute} 的显卡`;
      }
      return "";
    }

    function problem() {
      if (deviceError) return deviceError;
      if (Object.keys(errors).length) return Object.values(errors).join("；");
      if (!ids.length) return "请至少选择一张 GPU";
      if (new Set(ids).size !== ids.length) return "GPU 编号重复，请重新选择";
      const missing = ids.find(id => !devices.some(d => d.id === id));
      if (missing !== undefined) return `GPU ${missing} 不可用，请重新选择`;
      if (ids.length > 1 && !mode.value) return "多卡必须明确选择并行模式";
      if (ids.length === 1 && mode.value) return "请将多卡模式改为单卡";
      if (mode.value === "tensor") {
        if (tensorReason()) return tensorReason();
        if (support.family === "mistral5-nano" && (slots.value !== "1" || $("#run-vision").value !== "off")) {
          return "Mistral 5 Nano 的 tensor 仅允许并发 1，需关闭视觉";
        }
      }
      if (share.value.trim()) {
        if (!["split", "peer"].includes(mode.value)) return "请清空 gpu-share；仅 peer 和 split 支持比例";
        const weights = parts(share.value);
        if (weights.length !== ids.length || weights.some(x => !/^(?:\d+\.?\d*|\.\d+)$/.test(x)
            || !Number.isFinite(Number(x)) || Number(x) <= 0)) return "gpu-share 需按顺序每卡一个有限正数";
      }
      const counts = parts(slots.value);
      if (counts.some(x => !/^\d{1,10}$/.test(x) || Number(x) < 1 || Number(x) > 64)) {
        return "每项并发数须为 1–64 的整数";
      }
      if (counts.length > 1 && (mode.value !== "pool" || counts.length !== ids.length)) {
        return "仅 pool 支持逐卡并发，请按 GPU 顺序每卡一个值，或填一个统一值";
      }
      return "";
    }

    function sync(busy = locked) {
      locked = busy;
      const reason = tensorReason();
      tensor.disabled = !!reason;
      tensor.title = reason;
      mode.disabled = locked || (ids.length < 2 && !mode.value && !errors.gpu_mode);
      share.disabled = locked || (!["peer", "split"].includes(mode.value) && !share.value && !errors.gpu_share);
      const reserve = $("#run-peer-reserve");
      reserve.disabled = locked || (!reserve.value && (mode.value !== "peer" || ids.length < 2));
      $("#run-gpu-clear").hidden = !share.value && !errors.gpu_share;
      $("#run-gpu-clear").disabled = locked;
      all.disabled = locked || !devices.length;
      slots.disabled = locked;
      box.querySelectorAll("input,button").forEach(el => { el.disabled = locked; });
      const error = problem();
      status.textContent = error || "";
      status.hidden = !error;
      const info = [];
      if (ids.length) info.push(`主卡 GPU ${ids[0]} · 顺序 ${ids.join(" → ")}`);
      if (mode.value === "pool") info.push("每卡加载完整副本；并发填统一值或按顺序填多个值，例如 4,2。");
      if (ids.length >= 2 && reason && mode.value !== "tensor") info.push(reason);
      $("#run-gpu-summary").textContent = info.join("。");
      return error;
    }

    function edit(field) {
      delete errors[field];
      sync();
      changed();
    }

    function reorder(next, useAll = false) {
      if (!next.length) {
        draw();
        notify("至少保留一张显卡", true);
        return;
      }
      // Carry every explicit per-card value with its device. A new card requires
      // an explicit weight/count. Never recycle the old card's value or default to 1.
      const changes = [];
      for (const input of [share, slots]) {
        const vector = parts(input.value);
        if (!input.value.trim() || (input === slots && vector.length === 1)) continue;
        if (vector.length !== ids.length) {
          draw();
          notify("请先补全或清空逐卡设置，再调整顺序", true);
          return;
        }
        changes.push([input, next.map(id => vector[ids.indexOf(id)] ?? "").join(",")]);
      }
      for (const [input, text] of changes) input.value = text;
      ids = next;
      all.checked = useAll;
      draw();
      edit("gpu");
    }

    function draw() {
      box.replaceChildren();
      const order = [...ids, ...devices.filter(d => !ids.includes(d.id)).map(d => d.id)];
      for (const [pos, id] of order.entries()) {
        const d = devices.find(dev => dev.id === id);
        const line = document.createElement("div");
        const item = document.createElement("label");
        const checkbox = document.createElement("input");
        const name = document.createElement("span");
        line.className = "gpu-order-row";
        checkbox.type = "checkbox";
        checkbox.value = String(id);
        checkbox.checked = pos < ids.length;
        const prefix = checkbox.checked ? (pos === 0 ? "主卡 · " : `第 ${pos + 1} 张 · `) : "";
        name.textContent = prefix + (d
          ? `${label(d)} · ${d.gpu.name || "GPU"} · ${d.gpu.vram_total_mib ?? "?"} MiB`
          : `GPU ${id} · 不可用`);
        checkbox.addEventListener("change", () => {
          reorder(checkbox.checked ? [...ids, id] : ids.filter((_, i) => i !== pos));
        });
        item.append(checkbox, name);
        line.append(item);
        if (pos > 0 && pos < ids.length && d) {
          const move = document.createElement("button");
          move.type = "button";
          move.className = "mini";
          move.textContent = pos === 1 ? "设为主卡" : "上移";
          move.setAttribute("aria-label", `GPU ${id} ${move.textContent}`);
          move.addEventListener("click", () => {
            const next = ids.slice();
            [next[pos - 1], next[pos]] = [next[pos], next[pos - 1]];
            reorder(next);
          });
          line.append(move);
        }
        box.append(line);
      }
      sync();
    }

    function refresh(hw, settings, reset) {
      const view = inventory(hw);
      devices = view.devices;
      deviceError = view.error;
      support = settings.tensor_status || {};
      const sig = JSON.stringify([deviceError, support, devices.map(d =>
        [d.id, d.physical, d.gpu.name, d.gpu.compute, d.gpu.vram_total_mib])]);
      const stale = signature !== sig;
      signature = sig;
      if (reset) {
        errors = { ...settings.gpu_errors };
        const spec = settings.gpu === undefined ? "0" : settings.gpu;
        all.checked = spec === "all";
        const tokens = spec == null || all.checked ? [] : parts(spec);
        if (tokens.some(x => !/^\d{1,10}$/.test(x))) errors.gpu = "GPU 编号无效，请重新选择";
        ids = tokens.filter(x => /^\d{1,10}$/.test(x)).map(Number);
        mode.value = settings.gpu_mode || "";
        if (settings.gpu_mode && !mode.value) errors.gpu_mode = "并行模式无法识别，请手动选择";
        share.value = settings.gpu_share ?? "";
        slots.value = settings.max_running === undefined ? 1 : (settings.max_running ?? "");
      }
      if (stale || reset) {
        if (all.checked) ids = devices.map(d => d.id);
        draw();
      } else sync();
      return stale;
    }

    function collect() {
      const running = slots.value.trim();
      return {
        gpu: all.checked ? "all" : ids.join(","),
        gpu_mode: mode.value,
        gpu_share: share.value.trim(),
        max_running: /^\d{1,10}$/.test(running) ? Number(running) : running,
      };
    }

    all.addEventListener("change", () => {
      const useAll = all.checked;
      all.checked = !useAll;
      reorder(useAll ? devices.map(d => d.id) : ids.slice(), useAll);
    });
    mode.addEventListener("change", () => edit("gpu_mode"));
    slots.addEventListener("input", () => edit("max_running"));
    share.addEventListener("input", () => edit("gpu_share"));
    $("#run-gpu-clear").addEventListener("click", () => { share.value = ""; edit("gpu_share"); });
    return { refresh, sync, problem, collect, count: () => ids.length };
  }

  window.BasaltGpu = { mount, ordered };
})();
