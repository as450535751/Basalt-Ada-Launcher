/* 运行表单的模型约束、来源表和启动确认。实际允许的值由后端再次校验。 */
window.RunConfig = (() => {
  const field = id => document.getElementById("run-" + id);
  const sources = { inherited: "继承", override: "用户覆盖", default: "默认", unsupported: "未支持" };
  const format = (v, fallback = "引擎默认") => v == null || v === "" ? fallback :
    typeof v === "string" ? v : JSON.stringify(v);
  const keyName = name => name.replaceAll("_", "-");
  const number = id => field(id).value === "" ? null : Number(field(id).value);
  let family, rendered = null;

  function setResident(value) {
    const cells = Number(value) > 0;
    field("kvres-mode").value = cells ? "cells" : value ?? "";
    field("kvres").value = cells ? value : "";
  }

  function fill(s) {
    family = s.model_family;
    const muse = family === "muse", qwen = family === "qwen4" || family === "qwen4exp";
    const allowed = s.profile_review?.kv_options;
    for (const option of field("kv").options) {
      option.disabled = !!(allowed && option.value && !allowed.includes(option.value));
    }
    for (const option of field("kvres-mode").options) {
      option.disabled = muse && option.value === "cells" || qwen && ["host", "auto"].includes(option.value);
    }
    for (const option of field("vision").options) {
      option.disabled = muse && ["cpu", "gpu"].includes(option.value);
    }
    for (const option of field("gpu-mode").options) {
      if (option.value === "peer") option.disabled = muse;
    }
    setResident(s.kv_resident);
    field("kv-pool").value = s.kv_pool === true ? "on" : s.kv_pool ?? "";
    field("fit").checked = s.fit_max_tokens === true;
    field("experts").value = s.resident_experts == null ? "" : String(s.resident_experts);
    const device = /^\d+$/.test(String(s.vision));
    field("vision").value = device ? "gpu" : s.vision ?? "off";
    field("vision-gpu").value = device ? s.vision : "";
  }

  function sync(locked) {
    const cells = field("kvres-mode").value === "cells";
    const device = field("vision").value === "gpu";
    field("kvres-box").hidden = !cells;
    field("kvres").disabled = locked || !cells;
    field("vision-box").hidden = !device;
    field("vision-gpu").disabled = locked || !device;
    const muse = family === "muse";
    for (const id of ["experts", "ple", "cache", "resident"]) {
      // 已保存的不兼容选项仍可清空，不在切换时静默改值。
      field(id).disabled = locked || muse && !field(id).value;
    }
    const floor = Math.max(20480, 2056 * number("spec"));
    field("family-note").textContent = muse
      ? "Muse · host 和 auto 会使用主机内存；视觉支持 dynamic，专家选项不适用。"
      : family === "qwen4" || family === "qwen4exp" ? `${family} · 正数驻留至少 ${floor} cells（按当前 spec）。`
      : "未识别模型架构，请核对模型支持的 KV 和专家选项。";
  }

  function values() {
    const mode = field("kvres-mode").value;
    const experts = field("experts").value;
    return {
      kv_resident: mode === "cells" ? number("kvres") : mode === "0" ? 0 : mode || null,
      kv_pool: field("kv-pool").value.trim() || null,
      fit_max_tokens: field("fit").checked,
      resident_experts: experts ? experts === "true" : null,
      vision: field("vision").value === "gpu" ? number("vision-gpu") : field("vision").value,
      peer_reserve_mib: number("peer-reserve"),
      resident_budget_gib: number("resident"), spec: number("spec"),
    };
  }

  function render(s) {
    const review = s.profile_review || {};
    if (rendered === review.revision) return;
    rendered = review.revision;
    field("check-error").hidden = true;
    field("diff").hidden = !review.rows;
    const errors = [...(review.errors || []), ...(review.launch_blockers || [])], rows = review.rows || [];
    const status = field("review-status");
    status.dataset.blocked = String(!!errors.length);
    status.textContent = [...(errors.length ? ["已阻止启动，请核对以下设置：", ...errors] : []),
      ...(review.warnings || [])].join("\n");
    field("diff-title").textContent = `部署原值与下次启动 · ${rows.filter(r => r.source === "override").length} 项覆盖`
      + (errors.length ? ` · ${errors.length} 项未支持` : "");
    if (errors.length) field("diff").open = true;
    const body = field("diff-rows");
    body.replaceChildren();
    for (const row of rows) {
      const tr = document.createElement("tr");
      tr.dataset.source = row.source;
      for (const text of [keyName(row.field), format(row.original, row.reason ? "未读取" : "未设置"),
        row.reason ? "已阻止" : format(row.value), sources[row.source]]) {
        const td = document.createElement("td");
        td.textContent = text;
        tr.append(td);
      }
      body.append(tr);
    }
  }

  function checkError(note) {
    field("check-error").hidden = !note;
    field("check-error").textContent = note || "";
  }

  function confirmStart(s, engine, restart) {
    const review = s.profile_review;
    if (!s.preview || !review?.revision || review.errors.length || review.launch_blockers?.length) return false;
    if (!restart && !review.needs_confirmation) return true;
    const active = engine?.active_config;
    const old = { ...active?.engine, ...active?.models?.[0], port: active?.server?.port };
    const changes = [];
    for (const r of review.rows) {
      const key = keyName(r.field);
      const before = restart && active ? old[key] : r.original;
      if (restart && active ? format(before) !== format(r.value) : r.source === "override") {
        changes.push(`${key}：${format(before, restart ? "引擎默认" : "未设置")} → ${format(r.value)}`);
      }
    }
    const lines = [
      restart ? "确认应用并重启？检查通过后会中断当前请求。" : "确认按下列设置启动？",
      `${s.alias} · API ${s.port} · GPU ${s.gpu} ${s.gpu_mode || ""} · 上下文 ${s.max_context}`,
      `KV ${format(s.kv)} · 驻留 ${format(s.kv_resident)} · spec ${format(s.spec)}`,
      s.lan ? "允许局域网访问" : "仅限本机访问",
      ...(s.extra_args ? ["另有手填附加参数，不在配置文件检查范围内。"] : []),
      ...review.warnings, ...(changes.length ? [restart ? "与当前启动配置相比：" : "用户覆盖：", ...changes] : []),
    ];
    return window.confirm(lines.join("\n"));
  }

  return { fill, sync, values, render, setResident, checkError, confirmStart };
})();
