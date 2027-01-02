/* Local run-page controls. All engine actions are explicitly scoped to a backend observation. */
window.createModelTools = ({ store, run, api, updateRunLock, reload, poll, toast, t }) => {
  const el = id => document.getElementById(id);
  const root = el('model-tools');
  if (!root) return null;
  const mp = name => el('mp-' + name), mi = name => el('mi-' + name);
  const last = 'last-good';
  const time = seconds => new Date(seconds * 1000).toLocaleString();
  const duration = seconds => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  const source = { default: '默认', inherited: '继承', override: '用户覆盖', unsupported: '未支持' };
  const modes = { performance: '性能优先', balanced: '均衡模式', power: '节能模式', game: '游戏模式',
    server: '后台服务模式', custom: '自定义时间' };
  const phases = { loaded: '已加载', unloaded: '已卸载', asleep: '模型休眠' };
  let idle, editRevision, notice, editing = false, idleBusy = false, pendingConfirmation = false;
  let library, requested = '', reading = false, writing = false, sequence = 0, recovery = false;

  function status(panel, text = '', bad = false) {
    if (panel === mp) mp('reveal').hidden = true;
    panel('status').dataset.bad = String(bad);
    panel('status').textContent = text;
  }

  function locked() { return run.switching || run.busy; }
  function current() {
    return !!library && library.path === run.path && library.profile_revision === run.profileRevision;
  }
  const selected = () => library?.items.find(item => item.id === mp('choice').value);
  const label = row => row.id === last ? `${t('上次成功启动')} · ${time(row.at)}` : row.name;

  function controls() {
    const row = selected();
    mp('fields').disabled = !current() || reading || writing || run.dirty || locked();
    mp('refresh').disabled = reading || writing || locked() || run.dirty;
    const noName = !mp('name').value.trim();
    const invalid = store.settings.profile_review?.errors?.length || store.settings.profile_review?.launch_blockers?.length;
    // Leaving a run input can fire a second autosave. Keep focus in the name input while it settles.
    mp('name').disabled = !run.path || writing || locked();
    mp('import').disabled = mp('fields').disabled;
    mp('create').disabled = mp('fields').disabled || noName || !!invalid;
    mp('rename').disabled = noName || !row || row.id === last;
    mp('overwrite').disabled = !!invalid || !row || row.id === last || row.same;
    mp('apply').disabled = !row || row.same || !!row.errors.length || !!mp('against').value;
    mp('chooser').hidden = !row;
    mp('edits').hidden = !row || row.id === last;
    mp('preview').hidden = !row;
  }

  function compare() {
    controls();
    const row = selected();
    if (!row) return;
    const base = library.items.find(item => item.id === mp('against').value);
    const fields = base?.fields ?? store.settings.profile_review.rows.map(r => [r.field, r.value, r.source]);
    const before = new Map(fields.map(([key, ...rest]) => [key, rest]));
    const values = Object.fromEntries(row.fields.map(([k, v]) => [k, v]));
    mp('facts').textContent = `CTX ${values.max_context ?? '—'} · KV ${values.kv || t('引擎默认')} · GPU ${values.gpu ?? '—'} ${values.gpu_mode || ''}`;
    mp('validation').hidden = !row.errors.length && !base;
    mp('validation').textContent = row.errors.join(' · ') || (base ? '对比方案时不能应用，请将基准改为「下次启动」。' : '');
    mp('from').textContent = base ? label(base) : t('下次启动');
    mp('to').textContent = label(row);
    const tbody = mp('table').tBodies[0];
    tbody.replaceChildren();
    for (const [key, val, origin] of row.fields) {
      const old = before.get(key) || [null, 'unsupported'];
      const changed = val !== old[0] || origin !== old[1];
      if (!changed && !mp('all').checked) continue;
      const tr = tbody.insertRow();
      tr.dataset.changed = String(changed);
      tr.insertCell().textContent = key.replaceAll('_', '-');
      for (const [value, kind] of [old, [val, origin]]) {
        const cell = tr.insertCell();
        cell.textContent = kind === 'unsupported' ? '—' : value == null || value === '' ? t('引擎默认') : String(value);
        const flag = document.createElement('small');
        flag.textContent = t(source[kind]);
        cell.append(flag);
      }
    }
    mp('table').hidden = !tbody.rows.length;
    mp('equal').hidden = !!tbody.rows.length;
    mp('history').replaceChildren();
    if (!row.history.length) mp('history').textContent = t('此配置暂无性能记录');
    for (const h of row.history) {
      const p = document.createElement('p');
      p.textContent = `${time(h.at)} · ${h.engine || '—'} · ${h.input_tokens ?? '—'} → ${h.decode_tokens ?? '—'} tokens · ` +
        `TTFT ${h.ttft_ms ?? '—'} ms · ${t('预填充')} ${h.prompt_tps ?? '—'} tok/s · ${t('解码')} ${h.decode_tps ?? '—'} tok/s`;
      mp('history').append(p);
    }
  }

  function renderLibrary(want, against = '') {
    const choice = mp('choice');
    choice.replaceChildren();
    for (const row of library.items) choice.add(new Option(label(row), row.id));
    const found = library.items.find(x => x.id === want) || library.items.find(x => x.same) || library.items[0];
    if (found) choice.value = found.id;
    const match = library.items.find(x => x.same && x.id !== last);
    mp('match').textContent = match ? `${t('下次启动')} · ${match.name}` : '';
    choose(against);
  }

  function choose(against = '') {
    mp('against').replaceChildren(new Option(t('下次启动'), ''));
    for (const row of library.items) {
      if (row !== selected()) mp('against').add(new Option(label(row), row.id));
    }
    if (against && [...mp('against').options].some(opt => opt.value === against)) mp('against').value = against;
    compare();
  }

  async function refresh(want = mp('choice').value, message = '') {
    if (!idle || !run.path || run.dirty) return;
    const id = ++sequence;
    requested = JSON.stringify([run.path, run.profileRevision]);
    reading = true;
    status(mp, '正在读取方案…');
    controls();
    try {
      const res = await api('/api/model-presets');
      if (sequence !== id || !idle) return;
      if (res?.ok !== true) throw new Error(res?.error || t('读取方案失败'));
      if (res.path !== run.path || res.profile_revision !== run.profileRevision) throw new Error(t('模型参数或方案已变化，请刷新后重试'));
      library = res;
      renderLibrary(want);
      if (want === last && !res.items.some(row => row.id === last)) status(mp, '此模型还没有确认成功的启动记录。');
      else status(mp, message || (res.items.length ? '' : '尚无方案。输入名称后可保存当前参数。'));
    } catch (error) {
      if (sequence === id) {
        library = null;
        status(mp, error.message, true);
      }
    } finally {
      if (sequence === id) { reading = false; controls(); }
    }
  }

  async function change(action, extra = {}) {
    if (mp('fields').disabled || !current() || !idle) return;
    const row = selected();
    const name = mp('name').value.trim();
    const body = { path: run.path, revision: library.revision, profile_revision: run.profileRevision, ...extra };
    if (!['create', 'import'].includes(action)) body.id = row.id;
    if (['create', 'rename'].includes(action)) body.name = name;
    const prompt = { apply: '确认将此方案用于下次启动？当前服务不会重启。', delete: '确认删除此方案？',
      overwrite: '确认用下次启动的参数覆盖此方案？', import: '导入为新方案？不会更改下次启动参数。' }[action];
    if (prompt && !confirm(`${t(prompt)}\n${action === 'import' ? extra.name : label(row)}`)) return;
    writing = run.switching = true;
    updateRunLock();
    try {
      const res = await api('/api/model-presets/' + action, body);
      if (res?.ok !== true) throw new Error(res?.error || t('方案操作失败'));
      if (action === 'export') {
        if (!idle || !current() || !/^basalt-\d{8}-\d{6}-[a-f0-9]{8}\.json$/.test(res.file)) {
          throw new Error(t('方案操作失败'));
        }
        status(mp, `${t('方案已导出')} · data/preset-exports/${res.file}`);
        mp('reveal').hidden = !store.dataDir;
        mp('reveal').onclick = async () => {
          const path = `${store.dataDir}\\preset-exports\\${res.file}`;
          const result = await api('/api/models/reveal', { path }).catch(() => null);
          if (!result?.ok) toast(result?.error || t('方案操作失败'), true);
        };
        return;
      }
      if (action === 'apply') await reload();
      mp('name').value = '';
      await refresh(res.id, action === 'apply' ? '已更新下次启动参数，当前服务保持不变。' : '方案已保存');
    } catch (error) {
      status(mp, error.message, true);
    } finally {
      writing = run.switching = false;
      updateRunLock();
    }
  }

  mp('choice').onchange = () => choose();
  mp('recover').onclick = () => {
    recovery = true;
    requested = '';
    if (mp('panel').hidden) mp('toggle').click();
    else sync();
  };
  mp('against').onchange = mp('all').onchange = compare;
  mp('name').oninput = controls;
  mp('refresh').onclick = () => refresh();
  for (const action of ['apply','create','overwrite','rename','delete','export']) mp(action).onclick = () => change(action);
  mp('import').onclick = () => mp('file').click();
  mp('file').onchange = async () => {
    const file = mp('file').files[0];
    mp('file').value = '';
    if (!file) return;
    const before = library;
    if (file.size > 16384) return status(mp, '方案文件不能超过 16 KiB', true);
    try {
      const document = await file.text();
      const name = mp('name').value.trim() || JSON.parse(document)?.name;
      if (before !== library || typeof name !== 'string' || !name.trim()) throw new Error();
      await change('import', { name, document });
    } catch { status(mp, '请检查模型选择和方案文件', true); }
  };

  function editPolicy() {
    const mode = mi('mode').value;
    const fixed = mode !== 'custom';
    if (fixed) [mi('sleep-time').value, mi('unload-time').value] = idle.modes[mode];
    mi('sleep-time').disabled = fixed || !idle.checkpoint;
    mi('unload-time').disabled = fixed;
    const enabled = (idle.checkpoint && +mi('sleep-time').value > 0) || +mi('unload-time').value > 0;
    mi('auto').disabled = mi('notify').disabled = !enabled;
    if (!enabled) mi('auto').checked = false;
    mi('hint').textContent = mode === 'performance' ? '保持常驻，不按空闲时间释放。' :
      mode === 'game' ? '点击「释放显存」并确认。游戏期间请避免其他客户端发起新请求。' :
      mi('auto').checked ? '连续空闲达到阈值后执行；任一客户端发起请求都会重新计时。' :
        '仅提醒，不自动释放。可勾选自动执行。';
  }

  function resetPolicy() {
    editing = false;
    editRevision = idle.revision;
    mi('mode').value = idle.options.mode;
    mi('sleep-time').value = idle.options.sleep;
    mi('unload-time').value = idle.options.unload;
    mi('auto').checked = idle.options.automatic;
    mi('notify').checked = idle.options.notify;
    mi('checkpoint').hidden = !idle.checkpoint;
    mi('windows').hidden = idle.checkpoint;
    status(mi, idle.config_error ? '无法读取原调度设置，自动操作已关闭。' : '', idle.config_error);
    editPolicy();
  }

  function renderIdle() {
    const engine = store.engine;
    const valid = engine?.owned && !engine.external && idle.instance === engine.instance &&
      engine.online && engine.instance_verified && !engine.loading && !engine.external_sleep && !engine.paused && !engine.error;
    const state = valid && idle.phase ? t(phases[idle.phase]) : '';
    const next = valid && idle.next && (idle.options.automatic ? t(idle.next === 'sleep' ? '休眠' : '卸载') : t('仅提醒'));
    const clock = next ? `${next} ${duration(idle.seconds)}` : '';
    mi('summary').textContent = [t(modes[idle.options.mode]), clock || state].filter(Boolean).join(' · ');
    mi('model').textContent = valid ? idle.model : engine?.model || t('当前服务');
    mi('state').textContent = engine?.external ? t('外部服务由原程序管理') : idle.reason ||
      (valid ? [state, `${t('连续空闲')} ${duration(idle.idle)}`, clock].filter(Boolean).join(' · ') : t('等待重新确认模型状态'));
    mi('fields').disabled = idleBusy || locked();
    mi('sleep').hidden = !idle.checkpoint;
    for (const op of ['unload','sleep','load','skip','defer']) {
      mi(op).disabled = idleBusy || locked() || !valid || (['skip','defer'].includes(op) ? !next : !idle.actions.includes(op));
    }
    if (editing && idle.revision !== editRevision) status(mi, '调度设置已变化，请放弃修改后重新编辑。', true);
    mi('save').textContent = mi('mode').value === 'game' && !mi('unload').disabled && editing
      ? '保存并释放显存' : '保存调度设置';
    mi('save').disabled = !editing || idle.revision !== editRevision;
    mi('reset').disabled = !editing;
  }

  async function control(action) {
    if (!idle || idleBusy || locked()) return;
    const body = { ticket: idle.ticket };
    if (action === 'configure') {
      if (!mi('unload-time').reportValidity() || !mi('sleep-time').reportValidity()) return;
      if (mi('mode').value === 'game' && !mi('unload').disabled) {
        if (!confirm(`${t('卸载模型以释放显存？API 保持在线，下一次请求将重新加载。')}\n${idle.model}`)) return;
        action = 'game';
      } else delete body.ticket;
      body.revision = editRevision;
      body.options = { mode: mi('mode').value, automatic: mi('auto').checked, notify: mi('notify').checked,
        sleep: !idle.checkpoint && mi('mode').value === 'custom' ? 0 : Number(mi('sleep-time').value),
        unload: Number(mi('unload-time').value) };
    } else {
      const question = { unload: '卸载模型以释放显存？API 保持在线，下一次请求将重新加载。',
        load: '立即加载此模型？这可能占用大量显存。', sleep: '让此模型休眠并保留内存状态？' }[action];
      if (question && !confirm(`${t(question)}\n${idle.model}`)) return;
    }
    idleBusy = true;
    renderIdle();
    try {
      const result = await api('/api/model-idle/' + action, body);
      if (!result?.ok || !result.idle) throw new Error(result?.error || t('请核对调度状态'));
      if (!idle) return;
      idle = result.idle;
      if (action === 'configure' || action === 'game') resetPolicy();
      pendingConfirmation = ['unload','sleep','load'].includes(action);
      status(mi, result.idle.reason);
      await poll();
    } catch (error) { status(mi, error.message, true); }
    finally { idleBusy = false; sync(); }
  }
  mi('fields').oninput = () => { editing = true; editPolicy(); renderIdle(); };
  mi('save').onclick = () => control('configure');
  mi('reset').onclick = () => { resetPolicy(); renderIdle(); };
  for (const op of ['unload','sleep','load','skip','defer']) mi(op).onclick = () => control(op);

  for (const panel of [mp, mi]) panel('toggle').onclick = () => {
    const open = panel('panel').hidden;
    for (const item of [mp, mi]) {
      item('panel').hidden = item !== panel || !open;
      item('toggle').setAttribute('aria-expanded', String(!item('panel').hidden));
    }
    if (panel === mp && open) requested = '';
    sync();
  };

  function sync() {
    if (!idle || store.page !== 'run') return;
    renderIdle();
    mp('recover').hidden = !run.path || (store.engine?.phase !== 'error' && el('run-check-error').hidden);
    mp('recover').disabled = reading || writing || run.dirty || locked();
    if (mp('panel').hidden) return;
    if (mp('model').dataset.path !== (run.path || '')) {
      mp('model').dataset.path = run.path || '';
      mp('name').value = '';
      mp('match').textContent = '';
      library = null;
      requested = '';
    }
    mp('model').textContent = run.path ? run.path.split(/[\\/]/).pop() : t('请先选择模型');
    if (!run.path) status(mp);
    else if (!locked() && !run.dirty && requested !== JSON.stringify([run.path, run.profileRevision])) {
      refresh(recovery ? last : mp('choice').value);
      recovery = false;
    }
    controls();
  }

  function observe(value) {
    if (value && idle && idle.history_version !== value.history_version) requested = '';
    idle = value;
    root.hidden = !idle;
    if (!idle) {
      ++sequence;
      requested = '';
      library = editRevision = null;
      reading = editing = false;
      for (const node of ['model','match','choice','against','history','facts','validation','from','to','status']) mp(node).replaceChildren();
      mp('table').tBodies[0].replaceChildren();
      mp('reveal').hidden = true;
      mp('reveal').onclick = null;
      mp('name').value = '';
      delete mp('model').dataset.path;
      for (const node of ['state','model','summary','status']) mi(node).replaceChildren();
      return;
    }
    if (!editing && editRevision !== idle.revision) resetPolicy();
    if (pendingConfirmation && idle.phase) {
      pendingConfirmation = false;
      status(mi);
    }
    if (idle.notice && idle.notice.id !== notice) {
      notice = idle.notice.id;
      toast(idle.notice.text);
    }
    if (idle.history_error) status(mp, '无法保存本次启动或性能记录，请检查方案库。', true);
    sync();
  }
  document.addEventListener('i18n:change', () => {
    if (!idle) return;
    if (current()) renderLibrary(mp('choice').value, mp('against').value);
    sync();
  });
  return { sync, observe };
};
