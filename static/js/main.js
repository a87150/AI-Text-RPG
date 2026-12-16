/** 装配层：初始化、事件绑定、模型 / 提供方选择与全局错误兜底。 */
import { api } from './api.js';
import { state } from './state.js';
import {
  $, toast, initTheme, toggleTheme, applyFont, initFont, renderMessages, syncAll,
  syncComposer, focusComposer, setConnectionBanner, modalOpen, renderContextDetail,
  saveDraftSoon, loadDraft,
  closeNav, toggleCharPop, closeCharPop, scrollToBottom,
} from './ui.js';
import {
  loadSessions, createSession, clearSession, compressSession, switchSideView,
  createStory, loadStories, openPickStory, closePickStory, selectStory,
  renderSessionList, renderStoryList, savedView, savedStory, savedSession,
  openSession, importCardStory,
} from './sessions.js';
import { refreshBackups, runBackup, saveBackupConf } from './backup.js';
import { sendFromInput, bindRetryEvents } from './chat.js';
import { bindMessageActions } from './msgops.js';
import { bindSearch } from './search.js';
import { bindCover, syncCoverThumb } from './cover.js';
import {
  openSettings, closeSettings, saveSettings, enhance, regenOpening,
  newRunFromSettings, setDraftMode, addLoreEntry, pushAllLore, popIdea, closeIdea, startEnhance,
  openAsk, closeAsk, runAsk,
} from './settings.js';

let busyNew = false;
let clearingKey = false;

/* ------------------------------ 模型 ------------------------------ */
const MODEL_SEP = '::';

function providerById(id) {
  const all = state.allProviders || state.providers;
  return all.find((p) => p.id === id) || state.providers.find((p) => p.id === id) || null;
}

function buildModelOptions(select) {
  select.innerHTML = '';

  for (const p of state.providers) {
    const group = document.createElement('optgroup');
    group.label = p.label;   // 云端只有配置好之后才会出现在这里

    const list = Array.isArray(p.models) ? p.models : [];
    if (!list.length) {
      const opt = document.createElement('option');
      opt.value = p.id + MODEL_SEP;
      opt.textContent = p.kind === 'ollama' ? '（未获取到本地模型）' : '（未设置模型名）';
      opt.disabled = true;
      group.appendChild(opt);
    }
    for (const name of list) {
      const opt = document.createElement('option');
      opt.value = p.id + MODEL_SEP + name;
      opt.textContent = name;
      group.appendChild(opt);
    }
    select.appendChild(group);
  }

  const cur = state.current;
  if (cur) {
    const key = cur.provider + MODEL_SEP + cur.model;
    const exists = Array.from(select.options).some((o) => o.value === key);
    if (!exists) {
      const opt = document.createElement('option');
      opt.value = key;
      opt.textContent = cur.model;
      select.appendChild(opt);
    }
    select.value = key;
    const p = providerById(cur.provider);
    select.title = '当前：' + (p ? p.label : cur.provider) + ' · ' + cur.model;
  } else {
    select.title = '没有可用模型';
  }
}

/** 侧栏与设置窗里的两个下拉保持同一份列表。 */
function fillModelSelect() {
  for (const id of ['#model-select', '#prefs-model']) {
    const select = $(id);
    if (select) buildModelOptions(select);
  }
}

async function loadModels(notify = true) {
  const select = $('#model-select');
  const refresh = $('#btn-refresh-models');
  if (select) select.disabled = true;
  if (refresh) refresh.disabled = true;
  try {
    const data = await api('/api/models');
    state.providers = data.providers || [];
    // /api/models 会跳过还没配好的云端提供方，但设置面板得能把它们列出来，
    // 否则 openai 这种没配 Key 的永远选不到，也就永远配不上。
    try {
      const all = await api('/api/providers');
      state.allProviders = Array.isArray(all) ? all : state.providers;
    } catch (e) {
      state.allProviders = state.providers;
    }
    state.current = data.current || null;
    state.model = state.current ? state.current.model : '';
    fillModelSelect();
    if (data.error && notify) toast(data.error, 'error');
  } catch (e) {
    setConnectionBanner(e.message);
    if (notify) toast('读取模型列表失败：' + e.message, 'error');
  } finally {
    if (refresh) refresh.disabled = false;
    if (select) select.disabled = false;
    syncAll();
  }
}

/** 设置面板的折叠状态：点标题开合，记到 localStorage，刷新后照旧。 */
const PREFS_KEY = 'lt.prefs';
const PREFS_OPEN = { mode: true, model: true };   // 头一次打开时先展开这两节

function bindPrefsSections() {
  const secs = [...document.querySelectorAll('#prefs-modal details[data-sec]')];
  if (!secs.length) return;
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(PREFS_KEY) || 'null'); } catch { saved = null; }
  for (const el of secs) {
    // 先定初始状态再挂监听，免得初始化自己写一遍存储
    const want = saved && typeof saved[el.dataset.sec] === 'boolean'
      ? saved[el.dataset.sec]
      : !!PREFS_OPEN[el.dataset.sec];
    el.open = want;
    el.addEventListener('toggle', () => {
      const map = {};
      for (const s of secs) map[s.dataset.sec] = s.open;
      try { localStorage.setItem(PREFS_KEY, JSON.stringify(map)); } catch { /* 隐私模式写不进去就算了 */ }
      if (el.dataset.sec === 'backup' && el.open) refreshBackups();
    });
  }
}

async function onModelChange(select) {
  select = select || $('#model-select');
  if (!select) return;
  const raw = select.value || '';
  const idx = raw.indexOf(MODEL_SEP);
  if (idx < 0) return;
  const provider = raw.slice(0, idx);
  const model = raw.slice(idx + MODEL_SEP.length);

  if (!model) {
    toast('先在设置的「接口」里填一个模型名', 'error');
    openPrefs();
    return;
  }
  const info = providerById(provider);
  if (info && info.kind === 'cloud' && !info.has_key) {
    toast(info.label + ' 还没有配置 API Key', 'error');
    openPrefs();
    return;
  }

  const previous = state.current;
  select.disabled = true;
  try {
    const result = await api('/api/model', { method: 'POST', body: { provider, model } });
    state.current = { provider: result.provider, model: result.model };
    state.model = result.model;
    toast('已切换模型：' + result.model, 'ok');
  } catch (e) {
    state.current = previous;
    toast('切换模型失败：' + e.message, 'error');
  } finally {
    select.disabled = false;      // 否则切过一次下拉就永久变灰
    fillModelSelect();
    syncAll();
  }
}

/* ------------------------------ 接口设置（Ollama / OpenAI 兼容） ------------------------------ */
function setProviderStatus(text, kind = '') {
  const el = $('#p-status');
  if (!el) return;
  el.textContent = text;
  el.className = kind;
}

const NEW_PROVIDER = '__new__';

function fillProviderForm() {
  const pid = $('#p-provider').value;
  const info = providerById(pid);
  const isNew = pid === NEW_PROVIDER;
  const local = !!info && info.kind === 'ollama';

  $('#p-label-field').hidden = !isNew && !(info && info.custom);
  $('#p-label').value = isNew ? '' : ((info && info.custom && info.label) || '');
  $('#p-base').value = isNew || !info ? '' : info.base_url;
  $('#p-base').disabled = local;
  $('#p-key').value = '';
  $('#p-key').disabled = local;
  $('#p-key').placeholder = isNew || !info ? 'sk-…'
    : (local ? '本地模型不需要 Key'
      : (info.has_key ? '已保存，留空表示不修改' : 'sk-…'));
  // 本地模型列表由 Ollama 自己报，手填一个模型名只会 404
  $('#p-models').value = isNew || !info || local ? '' : (info.models || []).join(', ');
  $('#p-models').disabled = local;
  $('#p-models-hint').textContent = local ? '本地模型自动读取，不能手填。' : '';
  const del = $('#p-del');
  if (del) del.hidden = !(info && info.custom);
  setProviderStatus(local ? '本地 Ollama：模型列表自动读取，无需配置。' : '');
}

function nextCustomId() {
  const used = new Set(state.providers.map((p) => p.id));
  for (let i = 1; i < 100; i += 1) {
    const id = 'custom' + i;
    if (!used.has(id)) return id;
  }
  return 'custom' + Date.now();
}

function fillProviderSelect() {
  const select = $('#p-provider');
  if (!select) return;
  select.innerHTML = '';
  for (const p of (state.allProviders || state.providers)) {
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = p.label;
    select.appendChild(opt);
  }
  const add = document.createElement('option');
  add.value = NEW_PROVIDER;
  add.textContent = '＋ 新增提供方…';
  select.appendChild(add);
  const preferred = state.current && providerById(state.current.provider)
    ? state.current.provider
    : (state.providers.some((p) => p.id === 'deepseek') ? 'deepseek' : '');
  if (preferred) select.value = preferred;
}

/* ------------------------------ 设置窗：外观与写作 ------------------------------ */
function currentTheme() {
  return document.documentElement.getAttribute('data-theme') || 'dark';
}


function currentMode() {
  return (state.conf && state.conf.mode) || 'normal';
}


const FONT_KEY = 'rp-font';

/** 写作风格的候选按钮。名字来自后端，写法描述留在提示词那一侧。 */
function buildStyleSeg() {
  const seg = $('#style-seg');
  if (!seg) return;
  seg.innerHTML = '';
  // 空串表示「不指定」，放第一个：想取消的时候不用去把输入框清空
  for (const name of ['', ...((state.conf && state.conf.style_presets) || [])]) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.style = name;
    btn.textContent = name || '不指定';
    btn.onclick = () => {
      const input = $('#w-style');
      if (input) input.value = name;
      syncStyleSeg();
    };
    seg.appendChild(btn);
  }
  const input = $('#w-style');
  // 自己写的词也要让按钮跟着变：正好撞上某个预设就高亮它，否则一个都不亮
  if (input) input.oninput = syncStyleSeg;
  syncStyleSeg();
}

function syncStyleSeg() {
  const seg = $('#style-seg');
  if (!seg) return;
  const input = $('#w-style');
  const cur = input ? String(input.value || '').trim() : '';
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', (btn.dataset.style || '') === cur);
  }
}

/** 内容尺度。选项固定，不像风格那样允许自己写——这是两档，不是连续量。 */
function buildRatingSeg() {
  const seg = $('#rating-seg');
  if (!seg) return;
  const hidden = $('#w-rating');
  const cur = (hidden && hidden.value) || '全年龄';
  seg.innerHTML = '';
  for (const name of ((state.conf && state.conf.ratings) || ['全年龄', '成人向'])) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.rating = name;
    btn.textContent = name;
    btn.onclick = () => {
      if (hidden) hidden.value = name;
      syncRatingSeg();
    };
    seg.appendChild(btn);
  }
  if (hidden && !hidden.value) hidden.value = cur;
  syncRatingSeg();
}

function syncRatingSeg() {
  const seg = $('#rating-seg');
  if (!seg) return;
  const hidden = $('#w-rating');
  const cur = hidden ? String(hidden.value || '') : '';
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', (btn.dataset.rating || '') === cur);
  }
}

function fillWritingForm() {
  const w = (state.conf && state.conf.writing) || {};
  for (const [id, key] of [
    ['#w-narrator-min', 'narrator_min'], ['#w-narrator-max', 'narrator_max'],
    ['#w-line-min', 'line_min'], ['#w-line-max', 'line_max'],
    ['#w-context', 'context_limit'], ['#w-keep', 'keep_recent'],
    ['#w-chars', 'max_characters'], ['#w-summary', 'summary_chars'],
  ['#w-gen-role-min', 'gen_role_min'], ['#w-gen-role-max', 'gen_role_max'],
  ['#w-gen-world-min', 'gen_world_min'], ['#w-gen-world-max', 'gen_world_max'],
  ['#w-gen-open-min', 'gen_open_min'], ['#w-gen-open-max', 'gen_open_max'],
  ]) {
    const el = $(id);
    if (el) el.value = w[key] == null ? '' : w[key];
  }
  const styleEl = $('#w-style');
  if (styleEl) styleEl.value = w.style || '';
  const ratingEl = $('#w-rating');
  if (ratingEl) ratingEl.value = w.rating || '全年龄';
  buildStyleSeg();
  buildRatingSeg();
  renderPricesTable((state.conf && state.conf.prices) || '');
  const font = $('#prefs-font');
  if (font) font.value = localStorage.getItem(FONT_KEY) || 'md';
  syncLanguageSeg();
  syncReasoningSeg();
  syncTierSeg();
  syncCreativitySeg();
}

function fillMemoryForm() {
  const m = (state.conf && state.conf.memory) || {};
  const enabled = $('#mem-enabled');
  if (enabled) enabled.checked = !!m.enabled;
  const model = $('#mem-model');
  if (model) model.value = m.model || 'nomic-embed-text';
  const topk = $('#mem-topk');
  if (topk) topk.value = m.top_k || 3;
}

async function saveMemoryConf() {
  const enabled = $('#mem-enabled');
  const model = $('#mem-model');
  const topk = $('#mem-topk');
  const body = {
    enabled: !!(enabled && enabled.checked),
    model: model ? model.value.trim() : '',
    top_k: topk ? Number(topk.value) : 3,
  };
  try {
    const res = await api('/api/memory', { method: 'POST', body });
    state.conf = Object.assign({}, state.conf, { memory: res.memory || res });
    return true;
  } catch (e) {
    return false;
  }
}

function currentReasoning() {
  return (state.conf && state.conf.reasoning_effort) || 'medium';
}

function syncReasoningSeg() {
  const seg = $('#reasoning-seg');
  if (!seg) return;
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', btn.dataset.level === currentReasoning());
  }
  // 服务端拒过这个字段就别再假装它生效了，说清楚发生了什么事
  const ok = !state.conf || state.conf.reasoning_supported !== false;
  seg.classList.toggle('unsupported', !ok);
  const hint = $('#reasoning-hint');
  if (hint) {
    hint.textContent = ok ? '' : '当前提供方不认这个字段，请求里的档位已自动去掉';
    hint.hidden = ok;
  }
}

function currentLanguage() {
  return (state.conf && state.conf.writing && state.conf.writing.language) || 'zh';
}

function syncLanguageSeg() {
  const seg = $('#language-seg');
  if (!seg) return;
  const lang = currentLanguage();
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', btn.dataset.lang === lang);
  }
}

// 之前三处都调了它，但没人写过这个函数。openPrefs() 里那一声
// 直接抛 ReferenceError，后面 remove('hidden') 永远执行不到——弹窗不出来，
// 表现就是“设置按钮点不开”。
function syncThemeSeg() {
  const seg = $('#prefs-theme');
  if (!seg) return;
  const theme = document.documentElement.dataset.theme || 'dark';
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', btn.dataset.themeValue === theme);
  }
}

function currentCreativity() {
  return (state.conf && state.conf.creativity) || 'standard';
}

function syncCreativitySeg() {
  const seg = $('#creativity-seg');
  if (!seg) return;
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', btn.dataset.creativity === currentCreativity());
  }
  const hint = $('#creativity-hint');
  const temps = (state.conf && state.conf.creativity_temps) || {};
  const temp = temps[currentCreativity()];
  if (hint && temp) {
    const base = (state.conf.creativity_labels || {})[currentCreativity()] || '';
    hint.textContent = base + '（温度 ' + temp + '）';
  }
}

function currentTier() {
  return (state.conf && state.conf.tier) || 'basic';
}

function syncTierSeg() {
  const seg = $('#tier-seg');
  if (!seg) return;
  for (const btn of seg.querySelectorAll('button')) {
    btn.classList.toggle('active', btn.dataset.tier === currentTier());
  }
  const hint = $('#tier-hint');
  if (hint) {
    const labels = (state.conf && state.conf.tier_labels) || {};
    const budget = (state.conf && state.conf.tier_context) || 0;
    const base = labels[currentTier()] || '初级给单行标记加两条示例，高级直接要结构化 JSON。';
    const lim = (state.conf && state.conf.tier_limits) || {};
    const bits = [];
    if (budget) bits.push('上下文 ' + budget + ' 字');
    if (lim.history_msgs) bits.push('历史 ' + lim.history_msgs + ' 条');
    const keep = (state.conf && state.conf.tier_keep) || 0;
    if (keep) bits.push('压缩后留 ' + keep + ' 条');
    if (lim.role_chars) bits.push('人设每条 ' + lim.role_chars + ' 字');
    if (lim.facts) bits.push('账本 ' + lim.facts + ' 条');
    if (lim.anchor_every) bits.push('每 ' + lim.anchor_every + ' 轮重插人设');
    hint.textContent = base + (bits.length ? '（' + bits.join(' · ') + '）' : '');
  }
}

async function saveImageConf() {
  const url = $('#img-url');
  const to = $('#img-timeout');
  const body = { url: url ? url.value.trim() : '' };
  const n = Number(to && to.value);
  if (Number.isFinite(n) && n > 0) body.timeout = n;
  try {
    const res = await api('/api/image-config', { method: 'PUT', body });
    state.conf = Object.assign({}, state.conf, { image: res });
    return true;
  } catch (e) {
    return false;
  }
}

// ---------- 设置里的两张键值表：单价、说话风格 ----------

/** 表格里每一行丢掉的空行不要，剩下的按 [键, ...] 交出去。 */
function readTable(tableId, cols) {
  const tbody = document.querySelector('#' + tableId + ' tbody');
  if (!tbody) return [];
  const rows = [];
  for (const tr of tbody.querySelectorAll('tr')) {
    const cells = [...tr.querySelectorAll('input, select')];
    if (cells.length < cols) continue;
    rows.push(cells.map((c) => String(c.value || '').trim()));
  }
  return rows;
}

function tableRow(tableId, html) {
  const tbody = document.querySelector('#' + tableId + ' tbody');
  if (!tbody) return null;
  const tr = document.createElement('tr');
  tr.innerHTML = html;
  const del = tr.querySelector('.kv-del');
  if (del) del.onclick = () => { tr.remove(); markDirty(tableId); };
  tbody.appendChild(tr);
  return tr;
}

function markDirty(tableId) {
  const note = document.querySelector('[data-note="' + (tableId === 'prices-table' ? 'prices' : 'styles') + '"]');
  if (note) {
    note.textContent = '表格已改动，记得点「保存」生效';
    note.classList.remove('bad', 'ok');
  }
}

/** 单价表：模型名 / 输入 / 输出 / 缓存命中 / 币种。 */
function renderPricesTable(text) {
  const tbody = document.querySelector('#prices-table tbody');
  if (!tbody) return;
  tbody.innerHTML = '';
  const lines = String(text || '').split(String.fromCharCode(10));
  for (const line of lines) {
    const body = line.trim();
    if (!body || body.startsWith('#')) continue;
    const parts = body.split(/\s+/);
    if (parts.length < 3) continue;
    const [name, inp, out, cache, cur] = parts;
    tableRow('prices-table',
      '<td><input data-f="name" placeholder="模型名" value="' + esc(name) + '"></td>'
      + '<td><input data-f="in" type="number" step="0.01" min="0" value="' + esc(inp) + '"></td>'
      + '<td><input data-f="out" type="number" step="0.01" min="0" value="' + esc(out) + '"></td>'
      + '<td><input data-f="cache" type="number" step="0.01" min="0" value="' + esc(cache || '') + '"></td>'
      + '<td><select data-f="cur">' + curOptions(cur || 'CNY') + '</select></td>'
      + '<td><button type="button" class="kv-del" title="删掉这行">×</button></td>');
  }
  syncPricesEmpty();
}

function curOptions(sel) {
  return ['CNY', 'USD'].map((c) => '<option value="' + c + '"' + (c === sel ? ' selected' : '') + '>' + c + '</option>').join('');
}

function syncPricesEmpty() {
  const tbody = document.querySelector('#prices-table tbody');
  if (!tbody) return;
  const empty = document.querySelector('#prices-table .kv-empty');
  if (!tbody.children.length && !empty) {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td class="kv-empty" colspan="6">还没有单价，点上面的「加一行」加一个</td>';
    tbody.appendChild(tr);
  } else if (tbody.children.length > 1 || (tbody.children.length === 1 && !tbody.querySelector('.kv-empty'))) {
    if (empty) empty.closest('tr').remove();
  }
}

/** 表里返回给后端的仍然是原来那行文本，格式没变。 */
function pricesText() {
  return readTable('prices-table', 3)
    .filter((c) => c[0] && c[1] !== '' && c[2] !== '')
    .map((c) => [c[0], c[1], c[2], c[3] || '0', c[4] || 'CNY'].join(' '))
    .join(String.fromCharCode(10));
}

/** 风格表：风格名 / 描述。 */
function renderStylesTable(text) {
  const tbody = document.querySelector('#styles-table tbody');
  if (!tbody) return;
  tbody.innerHTML = '';
  for (const line of String(text || '').split(String.fromCharCode(10))) {
    const body = line.trim();
    if (!body || body.startsWith('#')) continue;
    const at = body.indexOf('=');
    if (at < 1) continue;
    tableRow('styles-table',
      '<td><input data-f="name" placeholder="风格名" value="' + esc(body.slice(0, at).trim()) + '"></td>'
      + '<td><input data-f="desc" placeholder="说话很小声，害羞，有点结巴" value="' + esc(body.slice(at + 1).trim()) + '"></td>'
      + '<td><button type="button" class="kv-del" title="删掉这行">×</button></td>');
  }
  syncStylesEmpty();
}

function syncStylesEmpty() {
  const tbody = document.querySelector('#styles-table tbody');
  if (!tbody) return;
  const empty = document.querySelector('#styles-table .kv-empty');
  if (!tbody.children.length && !empty) {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td class="kv-empty" colspan="3">还没有风格，点上面的「加一条」加一个</td>';
    tbody.appendChild(tr);
  } else if (tbody.children.length > 1 || (tbody.children.length === 1 && !tbody.querySelector('.kv-empty'))) {
    if (empty) empty.closest('tr').remove();
  }
}

function stylesText() {
  return readTable('styles-table', 2)
    .filter((c) => c[0] && c[1])
    .map((c) => c[0] + '=' + c[1])
    .join(String.fromCharCode(10));
}

function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/** 两张表的「加一行」按钮。 */
/** 表格里改了任何一格都提示还没保存。 */
function bindTableDirty() {
  for (const [id, noteKey] of [['prices-table', 'prices'], ['styles-table', 'styles']]) {
    const tbody = document.querySelector('#' + id + ' tbody');
    if (!tbody) continue;
    tbody.addEventListener('input', () => markDirty(id), true);
    tbody.addEventListener('change', () => markDirty(id), true);
  }
}

function bindTableAdd() {
  const addPrice = $('#prices-add');
  if (addPrice) {
    addPrice.onclick = () => {
      const empty = document.querySelector('#prices-table .kv-empty');
      if (empty) empty.closest('tr').remove();
      const tr = tableRow('prices-table',
        '<td><input data-f="name" placeholder="模型名"></td>'
        + '<td><input data-f="in" type="number" step="0.01" min="0"></td>'
        + '<td><input data-f="out" type="number" step="0.01" min="0"></td>'
        + '<td><input data-f="cache" type="number" step="0.01" min="0"></td>'
        + '<td><select data-f="cur">' + curOptions('CNY') + '</select></td>'
        + '<td><button type="button" class="kv-del" title="删掉这行">×</button></td>');
      if (tr) { const inp = tr.querySelector('input'); if (inp) inp.focus(); }
    };
  }
  const addStyle = $('#styles-add');
  if (addStyle) {
    addStyle.onclick = () => {
      const empty = document.querySelector('#styles-table .kv-empty');
      if (empty) empty.closest('tr').remove();
      const tr = tableRow('styles-table',
        '<td><input data-f="name" placeholder="风格名"></td>'
        + '<td><input data-f="desc" placeholder="说话很小声，害羞，有点结巴"></td>'
        + '<td><button type="button" class="kv-del" title="删掉这行">×</button></td>');
      if (tr) { const inp = tr.querySelector('input'); if (inp) inp.focus(); }
    };
  }
}

async function saveSpeechConf() {
  const val = (sel) => { const el = $(sel); return el ? el.value.trim() : ''; };
  const body = {
    mode: state.speechMode || 'stream',
    model: val('#sp-model'),
    python: val('#sp-python'),
    device: val('#sp-device'),
    voice: val('#sp-voice'),
    threads: val('#sp-threads') || 0,
    idle: val('#sp-idle'),
    styles: stylesText(),
  };
  try {
    const res = await api('/api/speech-config', { method: 'PUT', body });
    state.conf = Object.assign({}, state.conf, { speech: res });
    return true;
  } catch (e) {
    return false;
  }
}

// 设置里这几张表都能存成 json 带走；导入时先让后端校验，通过了才落盘
const JSON_PAIRS = [
  { key: 'workflow', url: '/api/image-workflow', file: 'workflow.json', after: null },
  { key: 'prices', url: '/api/prefs/prices', file: 'prices.json', after: 'writing' },
  { key: 'voices', url: '/api/prefs/voices', file: 'voices.json', after: 'speech' },
  { key: 'styles', url: '/api/prefs/styles', file: 'styles.json', after: 'speech' },
];

function notePair(key, text, bad) {
  const el = document.querySelector('[data-note="' + key + '"]');
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('bad', !!bad);
}

async function exportJson(pair) {
  try {
    const res = await fetch(pair.url);
    if (!res.ok) {
      const info = await res.json().catch(() => ({}));
      throw new Error(info.error || ('HTTP ' + res.status));
    }
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = pair.file;
    a.click();
    URL.revokeObjectURL(a.href);
    notePair(pair.key, '已导出');
  } catch (e) {
    notePair(pair.key, '导出失败：' + (e && e.message ? e.message : e), true);
  }
}

async function importJson(pair, file) {
  if (!file) return;
  try {
    let data;
    try {
      data = JSON.parse(await file.text());
    } catch (e) {
      throw new Error('不是合法的 json');
    }
    const res = await api(pair.url, { method: 'POST', body: data });
    const n = res && (res.count != null ? res.count : res.nodes);
    notePair(pair.key, '已导入' + (n != null ? '，' + n + ' 条' : ''));
    // 输入框还是旧内容，重新拉一份填回去
    if (pair.after) {
      state.conf = await api('/api/config');
      if (pair.after === 'writing') fillWritingForm();
      else fillSpeechForm();
    }
  } catch (e) {
    notePair(pair.key, '导入失败：' + (e && e.message ? e.message : e), true);
  }
}

function bindJsonButtons() {
  for (const pair of JSON_PAIRS) {
    const exp = $('#' + pair.key + '-export');
    const imp = $('#' + pair.key + '-import');
    const file = $('#' + pair.key + '-file');
    if (!exp || exp.dataset.bound) continue;
    exp.dataset.bound = '1';
    exp.addEventListener('click', () => exportJson(pair));
    if (imp && file) {
      imp.addEventListener('click', () => file.click());
      file.addEventListener('change', () => {
        importJson(pair, file.files && file.files[0]);
        file.value = '';
      });
    }
  }
}

let tablesBound = false;

/** 打开设置时调一次：按钮和「已改动」提示只绑一遍。 */
export function bindSettingsTables() {
  if (tablesBound) return;
  tablesBound = true;
  bindTableAdd();
  bindTableDirty();
}

function fillImageForm() {
  const c = (state.conf && state.conf.image) || {};
  const url = $('#img-url');
  const to = $('#img-timeout');
  if (url) url.value = c.url || '';
  if (to) to.value = c.timeout == null ? '' : c.timeout;
}

function fillSpeechForm() {
  const c = (state.conf && state.conf.speech) || {};
  const set = (sel, v) => { const el = $(sel); if (el) el.value = v == null ? '' : v; };
  state.speechMode = c.mode === 'manual' ? 'manual' : 'stream';
  syncSpeechModeSeg();
  set('#sp-model', c.model);
  set('#sp-python', c.python);
  set('#sp-device', c.device);
  set('#sp-voice', c.voice);
  set('#sp-threads', c.threads);
  set('#sp-idle', c.idle);
  renderStylesTable(c.styles);
}

function syncSpeechModeSeg() {
  const seg = $('#speech-mode-seg');
  if (!seg) return;
  for (const b of seg.querySelectorAll('button[data-smode]')) {
    b.classList.toggle('active', b.dataset.smode === (state.speechMode || 'stream'));
  }
}

const SAVE_LABELS = { mode: '模式', model: '模型设置', writing: '写作参数',
  image: '生图设置', speech: '语音设置', memory: '记忆设置' };

/** 分节保存共用一条路径：表单里的值本来就是一份，分开提交只会多出两条出错分支。 */
async function saveSection(btn) {
  const sec = (btn && btn.dataset.save) || 'writing';
  const label = SAVE_LABELS[sec] || '设置';
  const note = document.querySelector('.prefs-note[data-note="' + sec + '"]');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  let ok = false;
  if (sec === 'image') ok = await saveImageConf();
  else if (sec === 'speech') ok = await saveSpeechConf();
  else if (sec === 'memory') ok = await saveMemoryConf();
  else ok = await saveWriting(true);
  if (btn) { btn.disabled = false; btn.textContent = '保存' + label; }
  if (note) {
    note.textContent = ok ? label + '已保存' : '保存失败，检查刚才的数字有没有填错';
    note.className = 'prefs-note ' + (ok ? 'ok' : 'bad');
  }
}

async function resetAll() {
  if (!confirm('把模式、档位、思考强度、创意程度、写作字数都恢复默认？\n模型选择和接口 Key 不动。')) return;
  try {
    await api('/api/writing/reset', { method: 'POST' });
    state.conf = await api('/api/config');
    applyFont('md');
    fillWritingForm();
    syncTierSeg();
    syncLanguageSeg();
    syncLanguageSeg();
  syncReasoningSeg();
    syncCreativitySeg();
    toast('已恢复默认', 'ok');
  } catch (e) {
    toast('恢复默认失败：' + e.message, 'error');
  }
}

async function saveWriting(quiet = false) {
  // 空着的项不提交：后端收到 0 会把参数压到下限
  const body = {};
  for (const [id, key] of [
    ['#w-narrator-min', 'narrator_min'], ['#w-narrator-max', 'narrator_max'],
    ['#w-line-min', 'line_min'], ['#w-line-max', 'line_max'],
    ['#w-context', 'context_limit'], ['#w-keep', 'keep_recent'],
    ['#w-chars', 'max_characters'], ['#w-summary', 'summary_chars'],
  ['#w-gen-role-min', 'gen_role_min'], ['#w-gen-role-max', 'gen_role_max'],
  ['#w-gen-world-min', 'gen_world_min'], ['#w-gen-world-max', 'gen_world_max'],
  ['#w-gen-open-min', 'gen_open_min'], ['#w-gen-open-max', 'gen_open_max'],
  ]) {
    const el = $(id);
    const raw = el ? String(el.value || '').trim() : '';
    const value = Number(raw);
    if (raw !== '' && Number.isFinite(value)) body[key] = value;
  }
  // 风格允许清空（= 不额外规定文风），所以不能跟数字那样"空着就不提交"：
  // 不提交的话后端保留旧值，用户以为清掉了，其实每轮还在按旧风格写
  const styleInput = $('#w-style');
  body.style = styleInput ? String(styleInput.value || '').trim() : '';
  const ratingInput = $('#w-rating');
  body.rating = ratingInput ? String(ratingInput.value || '') : '';
  // 表格读到空、而本来有价格，说明表格没渲染好（DOM 没就绪、或者哪一步炸了）。
  // 这种时候提交空值会把用户存的单价整表清掉，比不保存糟得多——宁可保留原样。
  const nextPrices = pricesText();
  const prevPrices = (state.conf && state.conf.prices) || '';
  body.prices = (!nextPrices && prevPrices) ? prevPrices : nextPrices;
  body.language = currentLanguage();
  body.reasoning_effort = currentReasoning();
  body.tier = currentTier();
  body.creativity = currentCreativity();
  try {
    const res = await api('/api/writing', { method: 'POST', body });
    state.conf = Object.assign({}, state.conf, {
      writing: res.writing || state.conf.writing,
      mode: res.mode || currentMode(),
      reasoning_effort: res.reasoning_effort || currentReasoning(),
      reasoning_supported: res.reasoning_supported !== undefined
        ? res.reasoning_supported : (state.conf && state.conf.reasoning_supported),
      tier: res.tier || currentTier(),
      creativity: res.creativity || currentCreativity(),
      prices: res.prices !== undefined ? res.prices : state.conf.prices,
    });
    fillWritingForm();
    syncTierSeg();
    syncLanguageSeg();
    syncLanguageSeg();
  syncReasoningSeg();
    syncCreativitySeg();
    if (!quiet) toast('设置已保存', 'ok');
    return true;
  } catch (e) {
    if (!quiet) toast('保存失败：' + e.message, 'error');
    return false;
  }
}

/**
 * 点遮罩关闭。不能只看 e.target：从弹窗里按下再滑到遮罩上松手，click 会派发给
 * 两者的共同祖先（也就是遮罩），拖动选字、滑一下就整窗消失。得按下和松开都
 * 在遮罩上、且没移动超过一点，才算真的点了遮罩。
 */
function bindBackdropClose(modalId, close) {
  const el = document.getElementById(modalId);
  if (!el) return;
  let onBackdrop = false;
  let downX = 0;
  let downY = 0;
  el.addEventListener('pointerdown', (e) => {
    onBackdrop = e.target === el;
    downX = e.clientX;
    downY = e.clientY;
  });
  el.addEventListener('click', (e) => {
    const moved = Math.hypot(e.clientX - downX, e.clientY - downY) > 8;
    const hit = e.target === el && onBackdrop && !moved;
    onBackdrop = false;
    if (hit) close();
  });
}

function openPrefs() {
  // 哪一步抛错，弹窗都不会出现，用户只看得到“点了没反应”。
  // 把它变成可见的提示，比只在控制台里烂掉强。
  try {
    fillProviderSelect();
    fillProviderForm();
    fillModelSelect();
    fillWritingForm();
    fillMemoryForm();
    fillImageForm();
    fillSpeechForm();
    bindJsonButtons();
    bindSettingsTables();
    syncThemeSeg();
    syncLanguageSeg();
    $('#prefs-modal').classList.remove('hidden');
  } catch (e) {
    console.error('openPrefs failed', e);
    toast('设置打不开：' + (e && e.message ? e.message : e), 'error');
  }
}

function closePrefs() {
  $('#prefs-modal').classList.add('hidden');
  setTimeout(() => focusComposer({ force: true }), 0);
}

async function saveProviderForm() {
  let pid = $('#p-provider').value;
  if (!pid) return;
  const isNew = pid === NEW_PROVIDER;
  if (isNew) pid = nextCustomId();
  const btn = $('#p-save');
  btn.disabled = true;
  setProviderStatus('保存中…');
  try {
    const body = {
      base_url: ($('#p-base').value || '').trim(),
      models: ($('#p-models').value || '').trim(),
    };
    if (isNew || (providerById(pid) || {}).custom) body.label = ($('#p-label').value || '').trim();
    if (isNew && !body.label) throw new Error('先给它起个名字');
    const key = ($('#p-key').value || '').trim();
    if (key) body.api_key = key;
    if (clearingKey) body.clear_key = true;
    await api('/api/providers/' + pid, { method: 'POST', body });
    await loadModels(false);
    fillProviderSelect();
    $('#p-provider').value = pid;
    fillProviderForm();
    setProviderStatus('✅ 已保存', 'ok');
    toast(isNew ? '新提供方已加上' : '接口设置已保存', 'ok');
  } catch (e) {
    setProviderStatus('❌ ' + e.message, 'error');
  } finally {
    clearingKey = false;
    btn.disabled = false;
  }
}

async function removeProvider() {
  const pid = $('#p-provider').value;
  const info = providerById(pid);
  if (!info || !info.custom) return;
  if (!confirm('删掉提供方「' + info.label + '」？它的地址和 Key 都会一起清掉。')) return;
  try {
    await api('/api/providers/' + pid, { method: 'DELETE' });
    await loadModels(false);
    fillProviderSelect();
    fillProviderForm();
    toast('已删除 ' + info.label, 'ok');
  } catch (e) {
    setProviderStatus('❌ ' + e.message, 'error');
  }
}

async function clearProviderKey() {
  const pid = $('#p-provider').value;
  const info = providerById(pid);
  if (!pid || !info || !info.has_key) {
    setProviderStatus('这个提供方还没有保存 Key');
    return;
  }
  clearingKey = true;
  try {
    await saveProviderForm();
    setProviderStatus('已清除保存的 Key', 'ok');
  } finally {
    clearingKey = false;
  }
}

/* ------------------------------ 新建 ------------------------------ */
/** 故事列表顶上的「＋」：建一份空设定，直接在右侧打开它。 */
async function newStory() {
  if (busyNew || state.busy) return;
  busyNew = true;
  const btn = $('#btn-new-story');
  if (btn) btn.disabled = true;
  try {
    switchSideView('stories');
    const story = await createStory();
    await selectStory(story.id);
  } catch (e) {
    toast('新建故事失败：' + e.message, 'error');
  } finally {
    busyNew = false;
    if (btn) btn.disabled = false;
  }
}

async function refreshBackendStatus() {
  const btn = $('#btn-retry-conn');
  if (btn) btn.disabled = true;
  try {
    state.conf = await api('/api/config');
    const ver = $('#app-ver');
    if (ver) ver.textContent = state.conf.version ? 'v' + state.conf.version : '';
    setConnectionBanner('');
    await loadModels(false);
  } catch (e) {
    setConnectionBanner('后端不可用：' + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** 把导出出去的会话 JSON 装回来：既是导出的对称，也是换机器时的底。 */
async function importSessionFile(e) {
  const input = e.target;
  const file = input.files && input.files[0];
  input.value = '';                     // 清掉选择，同一个文件能再选一次
  if (!file) return;
  try {
    const raw = await file.text();
    let data;
    try { data = JSON.parse(raw); } catch (err) {
      toast('这不是一份 JSON 文件', 'error');
      return;
    }
    const r = await api('/api/sessions/import', { method: 'POST', body: data });
    await loadSessions();
    switchSideView('sessions');
    await openSession(r.id);
    toast('已导入 ' + r.messages + ' 条消息、' + r.characters + ' 个角色', 'ok');
  } catch (err) {
    toast('导入失败：' + err.message, 'error');
  }
}

/** 导入角色卡：文件交给后端解析成故事，成功后直接打开那份设定。 */
async function importCardFile(e) {
  const input = e.target;
  const file = input.files && input.files[0];
  input.value = '';                     // 同一个文件能再选一次
  if (!file) return;
  const btn = $('#btn-import-card');
  if (btn) btn.disabled = true;
  try {
    const story = await importCardStory(file);
    toast('已导入角色卡：' + (story.title || '未命名故事'), 'ok');
  } catch (err) {
    toast('导入失败：' + err.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** 导入故事：读 JSON 交给后端建一份新故事，然后打开它。 */
async function importStoryFile(e) {
  const input = e.target;
  const file = input.files && input.files[0];
  input.value = '';                     // 同一个文件能再选一次
  if (!file) return;
  if (file.size >= 2 * 1024 * 1024) {
    toast('故事文件太大（上限 2 MB）', 'error');
    return;
  }
  const btn = $('#btn-import-story');
  if (btn) btn.disabled = true;
  try {
    const raw = await file.text();
    let data;
    try { data = JSON.parse(raw); } catch (err) {
      toast('这不是一份 JSON 文件', 'error');
      return;
    }
    const story = await api('/api/stories/import', { method: 'POST', body: data });
    await loadStories();
    await selectStory(story.id);
    toast('已导入故事：' + (story.title || '未命名故事'), 'ok');
  } catch (err) {
    toast('导入失败：' + err.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** 导出文件名：去掉文件系统不接受的字符。 */
function exportFileName(title, fallback) {
  return (title || fallback).replace(/[\\/:*?"<>|]/g, '').trim() || fallback;
}

/** 顶栏导出：故事页导故事 JSON，对话页导 Markdown。 */
function exportCurrent() {
  if (state.sideView === 'stories') {
    if (!state.selectedStory) { toast('先选一份故事', 'error'); return; }
    const picked = (state.stories || []).find((s) => s.id === state.selectedStory);
    const name = exportFileName(picked && picked.title, 'story');
    const a = document.createElement('a');
    a.href = '/api/stories/' + state.selectedStory + '/export.json';
    a.download = name + '.json';
    a.click();
    toast('已导出 ' + name + '.json', 'ok');
    return;
  }
  if (!state.session) { toast('先选一局对话', 'error'); return; }
  const name = exportFileName(state.session.title, 'story');
  const a = document.createElement('a');
  a.href = '/api/sessions/' + state.session.id + '/export.md';
  a.download = name + '.md';
  a.click();
  toast('已导出 ' + name + '.md', 'ok');
}

function openContext() {
  renderContextDetail();
  $('#ctx-modal').classList.remove('hidden');
}

function closeContext() {
  $('#ctx-modal').classList.add('hidden');
  setTimeout(() => focusComposer({ force: true }), 0);
}

/* ------------------------------ 绑定 ------------------------------ */
function bindUI() {
  // 侧栏高度变了，一页能装几条也跟着变
  let resizeTimer = 0;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      renderSessionList();
      renderStoryList();
    }, 200);
  });
  $('#btn-nav').onclick = () => document.body.classList.toggle('nav-open');
  $('#nav-mask').onclick = closeNav;
  $('#btn-backup-now').onclick = runBackup;
  $('#btn-backup-save').onclick = saveBackupConf;
  bindPrefsSections();
  $('#pick-cancel').onclick = closePickStory;
  $('#pick-story-modal').addEventListener('click', (e) => {
    if (e.target.id === 'pick-story-modal') closePickStory();   // 点背景也能退
  });
  $('#btn-new-story').onclick = newStory;
  $('#btn-new-session').onclick = () => openPickStory();
  $('#btn-import-card').onclick = () => $('#import-card-file').click();
  $('#import-card-file').onchange = importCardFile;
  $('#btn-import-story').onclick = () => $('#import-story-file').click();
  $('#import-story-file').onchange = importStoryFile;
  $('#btn-import-session').onclick = () => $('#import-file').click();
  $('#import-file').onchange = importSessionFile;
  $('#btn-send').onclick = sendFromInput;
  const _setBtn = $('#btn-settings');
  if (_setBtn) _setBtn.onclick = () => openSettings();
  $('#btn-clear').onclick = clearSession;
  $('#btn-export').onclick = exportCurrent;
  $('#btn-compress').onclick = () => compressSession($('#btn-compress'));
  $('#btn-theme').onclick = () => { toggleTheme(); syncThemeSeg(); };
  $('#btn-context').onclick = openContext;
  $('#btn-ctx-close').onclick = closeContext;
  $('#btn-refresh-models').onclick = () => loadModels(true);
  $('#btn-prefs').onclick = openPrefs;
  $('#prefs-close').onclick = closePrefs;
  $('#prefs-reset').onclick = resetAll;
  for (const btn of document.querySelectorAll('#prefs-modal .prefs-save')) {
    btn.onclick = () => saveSection(btn);
  }
  $('#tier-seg').onclick = (e) => {
    const btn = e.target.closest('button[data-tier]');
    if (!btn) return;
    state.conf = Object.assign({}, state.conf, { tier: btn.dataset.tier });
    syncTierSeg();
    // 只发 tier：换档就是要重置整份预算（上下文、保留条数、摘要字数）。
    // 走 saveWriting() 会连表单里的旧值一起发过去，那些值又把档位默认盖回去，等于没换
    api('/api/writing', { method: 'POST', body: { tier: btn.dataset.tier } }).then(async () => {
      state.conf = await api('/api/config');
      fillWritingForm();
      syncTierSeg();
      syncLanguageSeg();
    });
  };
  $('#reasoning-seg').onclick = (e) => {
    const btn = e.target.closest('button[data-level]');
    if (!btn) return;
    state.conf = Object.assign({}, state.conf, { reasoning_effort: btn.dataset.level });
    syncReasoningSeg();
  };
  $('#creativity-seg').onclick = (e) => {
    const btn = e.target.closest('button[data-creativity]');
    if (!btn) return;
    state.conf = Object.assign({}, state.conf, { creativity: btn.dataset.creativity });
    syncCreativitySeg();
  };
  $('#speech-mode-seg').onclick = (e) => {
    const btn = e.target.closest('button[data-smode]');
    if (!btn) return;
    state.speechMode = btn.dataset.smode;
    syncSpeechModeSeg();
  };
  $('#prefs-refresh').onclick = () => loadModels(true);
  $('#prefs-font').onchange = (e) => applyFont(e.target.value);
  $('#prefs-model').onchange = (e) => onModelChange(e.target);
  // 默认模式已从设置里去掉：建局时选，之后在各自的「设定」里切
  const langSeg = $('#language-seg');
  if (langSeg) {
    langSeg.onclick = (e) => {
      const btn = e.target.closest('button[data-lang]');
      if (!btn || btn.dataset.lang === currentLanguage()) return;
      state.conf = Object.assign({}, state.conf, {
        writing: Object.assign({}, state.conf && state.conf.writing,
          { language: btn.dataset.lang }),
      });
      syncLanguageSeg();
      saveWriting(true);
    };
  }
  $('#prefs-theme').onclick = (e) => {
    const btn = e.target.closest('button[data-theme-value]');
    if (!btn || btn.dataset.themeValue === currentTheme()) return;
    toggleTheme();
    syncThemeSeg();
  };
  $('#btn-retry-conn').onclick = refreshBackendStatus;
  $('#model-select').onchange = (e) => onModelChange(e.target);

  $('#btn-enhance').onclick = () => popIdea();
  $('#btn-idea-start').onclick = startEnhance;
  $('#btn-idea-cancel').onclick = closeIdea;
  $('#btn-ask-cancel').onclick = closeAsk;
  $('#btn-ask-start').onclick = runAsk;
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.field-ai');
    if (!btn) return;
    e.preventDefault();
    const field = btn.dataset.field;
    const map = {
      user_role: { key: 'user_role', label: '我扮演的角色', sel: '#f-user-role' },
      world: { key: 'world', label: '故事背景与世界观', sel: '#f-world' },
      opening: { key: 'opening', label: '开场白', sel: '#f-opening' },
    };
    const item = map[field];
    if (!item) return;
    openAsk({
      field,
      label: item.label,
      read: () => ($(item.sel).value || ''),
      write: (text) => { $(item.sel).value = text; },
      key: item.key,
    });
  });
  $('#btn-regen-opening').onclick = regenOpening;
  $('#btn-new-run').onclick = newRunFromSettings;
  $('#chat-sub').onclick = (e) => {
    const chip = e.target.closest('.char-chip');
    if (chip) toggleCharPop(chip.dataset.name, chip);
  };
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#char-pop') && !e.target.closest('.char-chip')) closeCharPop();
  });
  $('#side-seg').onclick = (e) => {
    const btn = e.target.closest('button[data-view]');
    if (btn) switchSideView(btn.dataset.view);
  };
  $('#btn-add-lore').onclick = addLoreEntry;
  $('#btn-push-lore').onclick = pushAllLore;
  $('#f-mode').onclick = (e) => {
    const btn = e.target.closest('button[data-mode-value]');
    if (!btn) return;
    setDraftMode(btn.dataset.modeValue);
  };
  $('#btn-save').onclick = saveSettings;
  $('#btn-cancel').onclick = closeSettings;

  $('#p-provider').onchange = fillProviderForm;
  $('#p-save').onclick = saveProviderForm;
  $('#p-del').onclick = removeProvider;
  $('#p-clear-key').onclick = clearProviderKey;

  // 点按钮时不让它抢走输入框焦点 —— 这是「发完消息要重新点输入框」的根源。
  // 必须挂在 document 上做成委托：消息工具条、侧栏条目、搜索结果、分页按钮
  // 全是运行期才创建的，启动时同步遍历一遍只看得到那会儿已经存在的那些，
  // 点完照样丢焦点，之后按 Enter 就不再发送了
  document.addEventListener('mousedown', (e) => {
    if (e.target.closest('button')) e.preventDefault();
  });

  $('#jump-latest').onclick = () => scrollToBottom(true);
$('#input').addEventListener('input', () => { syncComposer(); saveDraftSoon(); });
  $('#input').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
    e.preventDefault();
    sendFromInput();
  });

  bindBackdropClose('settings-modal', closeSettings);
  bindBackdropClose('prefs-modal', closePrefs);
  bindBackdropClose('ctx-modal', closeContext);

  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !modalOpen()) return;
    if (!$('#prefs-modal').classList.contains('hidden')) closePrefs();
    else if (!$('#ctx-modal').classList.contains('hidden')) closeContext();
    else closeSettings();
  });

  window.addEventListener('unhandledrejection', (e) => {
    const reason = e.reason;
    if (reason && reason.name === 'ApiError') return; // 已由各调用点提示
    toast('出现未预期的错误：' + ((reason && reason.message) || reason), 'error');
  });
}

/* ------------------------------ 启动 ------------------------------ */
async function boot() {
  initTheme();
  initFont();
  bindRetryEvents();
  bindMessageActions();
  bindSearch();
  bindUI();
  bindCover();
  await refreshBackendStatus();
  await loadSessions();
  await loadStories();
  // 上次停在故事页就回故事页，连选中的那份一起还原
  const view = savedView();
  if (view === 'stories') {
    const storyId = savedStory();
    if (storyId && (state.stories || []).some((s) => s.id === storyId)) {
      await selectStory(storyId);
    } else {
      switchSideView('stories');
    }
  } else {
    switchSideView('sessions');
    const sid = savedSession();
    if (sid && (state.sessions || []).some((s) => s.id === sid)) await openSession(sid);
  }
  renderMessages();
  syncAll();
  focusComposer({ force: true });
}

boot();
