/* 对话只保留在本标签页。历史记录只包含已结束的轮次，不保存进行中的请求。 */
(() => {
  const KEY = "basalt.chat";
  const hasName = value => typeof value === "string" && !!value.trim();
  // 引擎无法确认外部监听进程时，实例名只有端口，不能据此认定重启前后是同一服务。
  const singleTurn = instance => /^external:\d+$/.test(instance);
  const matches = (chat, instance, model) => chat.instance === instance && chat.model === model;
  const available = engine => engine.instance_verified !== false && !engine.error &&
    engine.online !== false && engine.running !== false;

  function validChat(chat) {
    if (!chat || !Number.isSafeInteger(chat.id) || chat.id < 1 ||
        !hasName(chat.instance) || singleTurn(chat.instance) || !hasName(chat.model) ||
        !Number.isFinite(chat.updated) || !Array.isArray(chat.messages) ||
        !chat.messages.length || chat.messages.length % 2 ||
        !Array.isArray(chat.decode) || chat.decode.length > 50 || !chat.decode.every(Number.isFinite)) {
      return false;
    }
    const last = chat.last;
    if (last !== null && (!last || !matches(last, chat.instance, chat.model) ||
        ![last.timings?.decode_tps, last.usage?.prompt_tokens, last.usage?.completion_tokens]
          .every(value => value == null || Number.isFinite(value)))) return false;
    return chat.messages.every((m, i) => m && m.role === (i % 2 ? "assistant" : "user") &&
      typeof m.content === "string" && (i % 2 === 0 || !!m.error === !!chat.messages[i - 1].error));
  }

  window.createChatSessions = () => {
    let sessions = [];
    let resume = null;
    let serial = 0;
    let memoryOnly = false;
    try {
      const saved = JSON.parse(sessionStorage.getItem(KEY));
      // 旧版的 last 只能证明最后一次请求的归属，不能用于认领整个消息数组。
      if (saved?.version === 2 && Array.isArray(saved.sessions)) {
        const byId = new Map();
        for (const chat of saved.sessions) {
          if (!chat) continue;
          // 编号重复时无法确定被选中的是哪一份，保留其余无歧义的会话。
          const valid = !byId.has(chat.id) && validChat(chat);
          byId.set(chat.id, valid ? chat : null);
          if (valid) serial = Math.max(serial, chat.id);
        }
        sessions = [...byId.values()].filter(Boolean);
        resume = byId.get(saved.active);
      } else if (saved) {
        sessionStorage.removeItem(KEY);
      }
    } catch { /* 存储禁用或数据损坏时从空白对话开始 */ }

    function empty(instance, model) {
      return { id: null, instance, model, messages: [], decode: [], last: null };
    }
    let current = empty("", "");
    const choices = () => sessions.filter(c => matches(c, current.instance, current.model));

    function persist() {
      try {
        if (sessions.length) {
          sessionStorage.setItem(KEY, JSON.stringify({ version: 2, active: current.id, sessions }));
        } else {
          sessionStorage.removeItem(KEY);
        }
        memoryOnly = false;
      } catch {
        // 写满时也要使之前的 active 失效，避免刷新撤销清空或切换。
        try { sessionStorage.removeItem(KEY); } catch { /* 存储不可用 */ }
        memoryOnly = true;
      }
    }

    function sync(engine, unverifiedTarget) {
      const instance = hasName(engine.instance) ? engine.instance : "";
      const model = instance && available(engine) && hasName(engine.request_model) ? engine.request_model : "";
      const previous = current.instance ? current : resume;
      // 探测失败时冻结原对话，已观察到换实例或用户改选了目标则仍须隔离。
      if (previous && unverifiedTarget &&
          (!unverifiedTarget.instance || unverifiedTarget.instance === previous.instance) &&
          (!unverifiedTarget.target || unverifiedTarget.target === previous.model)) return false;
      // 按需加载期间 request_model 暂缺。保持原请求，等同一目标再次确认后才接收结果。
      if (previous && engine.loading && available(engine) && !model && previous.instance === instance &&
          (!engine.target_model || engine.target_model === previous.model) &&
          (!engine.model || engine.model === previous.model)) return false;
      return setTarget(model ? instance : "", model, true);
    }

    function setTarget(instance, model, restore = false) {
      if (!resume && matches(current, instance, model)) return false;
      // 仅首次确认目标时允许刷新恢复；运行中 A → B → A 也要从空白对话开始。
      current = restore && resume && matches(resume, instance, model) ? resume : empty(instance, model);
      resume = null;
      persist();
      return true;
    }

    function select(id, clear = false) {
      const selected = id === null ? empty(current.instance, current.model) : choices().find(c => c.id === id);
      if (!selected || selected === current) return false;
      if (clear) sessions = sessions.filter(c => c !== current);
      current = selected;
      persist();
      return true;
    }

    function commit() {
      if (singleTurn(current.instance)) return;
      if (current.id === null) current.id = ++serial;
      current.updated = Date.now();
      sessions = [current, ...sessions.filter(c => c !== current)];
      persist();
    }

    return {
      get current() { return current; },
      get singleTurn() { return singleTurn(current.instance); },
      get memoryOnly() { return memoryOnly; },
      // 多模型服务可能同时在加载其他模型。能否发送以已确认的 request_model 为准。
      confirmed: engine => !!current.instance && !!engine && available(engine) &&
        matches(current, engine.instance, engine.request_model),
      sync, setTarget, choices, select, commit,
    };
  };
})();
