/* Presentation only. The engine response, not a second status poll, owns a reply's timings. */
window.createMetricsView = ($, t, fmtNum) => {
  const known = (v) => Number.isFinite(v) && v >= 0;
  const value = (n, unit = "") => known(n) ? fmtNum(n, 1) + unit : "—";
  const speed = (n) => value(n, " tok/s");
  const duration = (n) => known(n) ? `${n} ms` : "—";
  const counts = (a, b) => !known(a) && !known(b) ? "—" : `${value(a)} / ${value(b)}`;
  const accepted = (ok, total) => known(ok) && known(total) && total > 0 && ok <= total;
  const draft = (ok, total) => accepted(ok, total)
    ? `${value(100 * ok / total, "%")} (${ok}/${total})` : "—";
  const first = (m) => known(m.ttft_ms) && m.ttft_source ? duration(m.ttft_ms) : t("未提供");
  const clockNote = "从引擎记录的请求起点计至首个 token，可能包含思考或工具片段。";
  // Before 0.3.11.5 the same key could hold the preceding request's speed.
  function liveDecode(m) {
    if (m?.last_decode_tps === undefined || m.idle || m.running === 0) return null;
    if (/^(idle|reading|prefill|prefilling|waiting|queued)$/i.test(m.state)) return null;
    return known(m.decode_tps) ? m.decode_tps : null;
  }

  function overview(last) {
    $("#ov-dec").textContent = value(last.decode_tps);
    $("#ov-dec-hint").textContent = known(last.decode_tps) ? "最近一次请求" : "等待请求";
    $("#ov-pre").textContent = value(last.prompt_tps);
    $("#ov-pre-foot").textContent = [
      known(last.prefill_ms) ? `${t("预填充")} ${duration(last.prefill_ms)}` : "",
      known(last.prompt_tokens) ? t("新处理 {n}", { n: last.prompt_tokens }) : "",
    ].filter(Boolean).join(" · ") || "—";
    $("#ov-clock").textContent = last.ttft_source && known(last.ttft_ms)
      ? `${t("首 token（引擎）")} ${first(last)}` : "";
    const valid = accepted(last.drafts_ok, last.drafts);
    $("#ov-acc").textContent = valid ? value(100 * last.drafts_ok / last.drafts) : "—";
    $("#ov-acc-unit").style.visibility = valid ? "visible" : "hidden";
    $("#ov-acc-foot").textContent = valid ? t("草稿 {n}", { n: `${last.drafts_ok}/${last.drafts}` }) : "—";
  }

  function chatTimings(reply) {
    const m = reply.timings && typeof reply.timings === "object" ? reply.timings : {};
    if ("prefill_ms" in m || m.ttft_source) return m;
    // Stored 0.3.11.4 replies used ttft_ms for prompt_ms and sometimes counted cached input.
    const raw = reply.raw_timings || {};
    return { ...m, prefill_ms: raw.prompt_ms ?? (m.ttft_ms > 0 ? m.ttft_ms : null),
      prompt_tps: raw.prompt_n === 0 ? null : raw.prompt_per_second ?? (raw.prompt_n > 0 ? m.prompt_tps : null),
      prompt_tokens: raw.prompt_n };
  }

  function chatStats(reply) {
    const m = chatTimings(reply);
    $("#cs-ttft").textContent = first(m);
    $("#cs-clock").textContent = m.ttft_source ? t(clockNote) : "";
    $("#cs-prefill-ms").textContent = duration(m.prefill_ms);
    $("#cs-decode").textContent = speed(m.decode_tps);
    $("#cs-prefill").textContent = speed(m.prompt_tps);
    $("#cs-prefix").textContent = value(m.prefix_hit, "%");
    $("#cs-draft").textContent = draft(m.drafts_ok, m.drafts);
    $("#cs-tokens").textContent = value(reply.usage?.completion_tokens ?? m.decode_tokens);
  }

  function chatMeta(reply, usage) {
    const m = chatTimings(reply);
    const output = usage.completion_tokens ?? m.decode_tokens;
    const input = usage.prompt_tokens ?? m.input_tokens;
    return [
      `${t("首 token（引擎）")} ${first(m)}${m.ttft_source ? ` [${m.ttft_source}]` : ""}`,
      known(m.prefill_ms) ? `${t("预填充耗时")} ${duration(m.prefill_ms)}` : "",
      known(m.prompt_tps) ? `${t("预填充")} ${speed(m.prompt_tps)}` : "",
      known(m.decode_tps) ? `${t("解码")} ${speed(m.decode_tps)}` : "",
      known(input) ? t("输入 {n}", { n: input }) : "",
      known(m.prompt_tokens) ? t("新处理 {n}", { n: m.prompt_tokens }) : "",
      known(m.prefix_hit) ? `${t("前缀复用")} ${value(m.prefix_hit, "%")}` : "",
      known(output) ? t("输出 {n}", { n: output }) : "",
      known(reply.seconds) ? t("总耗时 {n} s", { n: reply.seconds }) : "",
      accepted(m.drafts_ok, m.drafts) ? t("草稿 {n}", { n: `${m.drafts_ok}/${m.drafts}` }) : "",
      reply.truncated ? "⚠ 输出被 max_tokens 截断" : "",
    ].filter(Boolean).join(" · ");
  }

  function displayMeta(text) {
    // Only the old generated metadata is relabelled; chat contents and storage are untouched.
    if (!/^首字 \d+ ms\b/.test(text)) return text;
    return text.replace(/^首字 /, t("预填充耗时") + " ").replace(/ · 预填充 \d+ tok\/s\b/, "");
  }

  function monitor(m, last) {
    const extra = [];
    // The old text endpoint reports cumulative cache/draft counters, not a request.
    const recent = m.cumulative
      ? { prefix_hit: last?.prefix_hit, draft_ok: last?.drafts_ok, draft_total: last?.drafts }
      : m;
    if (m.cumulative) {
      if (known(m.live_prefill_tps)) extra.push(`${t("实时预填充")} ${speed(m.live_prefill_tps)}`);
      if (known(m.prefix_hit)) extra.push(`${t("累计前缀复用")} ${value(m.prefix_hit, "%")}`);
      if (accepted(m.draft_ok, m.draft_total)) extra.push(`${t("累计草稿命中")} ${draft(m.draft_ok, m.draft_total)}`);
    }
    $("#ens-decode").textContent = speed(liveDecode(m));
    $("#ens-slots").textContent = counts(m.running, m.waiting);
    $("#ens-tokens").textContent = known(m.gen_tokens_total) ? m.gen_tokens_total.toLocaleString() : "—";
    $("#ens-requests").textContent = known(m.requests_total) ? m.requests_total.toLocaleString() : "—";
    $("#ens-last-decode").textContent = speed(m.last_decode_tps);
    $("#ens-prefill").textContent = speed(m.prefill_tps);
    $("#ens-prefill-ms").textContent = duration(m.prefill_ms);
    $("#ens-ttft").textContent = first(m);
    $("#ens-counts").textContent = counts(m.prompt_tokens, m.reused_tokens);
    $("#ens-prefix").textContent = value(recent.prefix_hit, "%");
    $("#ens-expert").textContent = value(m.expert_hit, "%");
    $("#ens-draft").textContent = draft(recent.draft_ok, recent.draft_total);
    $("#ens-clock").textContent = m.ttft_source ? `${t(clockNote)} [${m.ttft_source}]` : "";
    return extra;
  }

  return { overview, chatStats, chatMeta, displayMeta, monitor, liveDecode };
};
