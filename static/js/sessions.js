/** 侧栏故事列表与故事级操作（打开 / 删除 / 清空 / 压缩 / 同步）。 */
import { api, streamSSE, StreamEventError } from './api.js';
import { state } from './state.js';
import {
  $, toast, renderMessages, syncAll, focusComposer, syncHeader, closeNav, loadDraft,
  stopSpeaking, stopBusyWatch, renderStreaming, setAiStatus, scrollToBottom,
} from './ui.js';
// 循环引用（settings 也用 sessions 的函数）：函数声明会被提升，运行期调用没问题
import { openSettings } from './settings.js';
import { syncCoverThumb } from './cover.js';

export async function loadSessions() {
  try {
    state.sessions = await api('/api/sessions');
    renderSessionList();
    if (state.sideView === 'stories') renderStoryList();
  } catch (e) {
    renderSessionList();
    toast('读取对话列表失败：' + e.message, 'error');
  }
}

const PAGE_SIZE = 10;

/** 一页装几条要看列表有多高，固定条数会在还有大片空白时就翻页。 */
function pageSize(box, itemHeight = 80) {
  // 这里要量百分百高度的滚动容器，不是列表自身：列表在调用前已经
  // 被 innerHTML='' 清空，clientHeight 塌成 0 了，永远落回 PAGE_SIZE。
  // 量到一个有高度的祖先就停。本来一路往上走也行，但隐藏的
  // #session-block / #story-block 是 display:none，会一直量到整个侧栏，每页条数偏大。
  let host = box ? box.parentElement : null;
  while (host && host !== document.body && !host.clientHeight) host = host.parentElement;
  if (host === document.body) host = null;
  const h = host ? host.clientHeight : 0;
  // 父容器里除了列表还有「新建」按钮和翻页条，能放条目的只有中间那一截。
  // 翻页条此刻通常还是隐藏的（量出来 0），先按它显出来的高度扣掉，
  // 否则正好卡在临界值时，翻页条一出现就又溢出、继续冒滚动条。
  let used = 0;
  if (host) for (const el of host.children) if (el !== box) used += el.offsetHeight || 0;
  const avail = h - used - 44;
  // 一条按 80px 算（.session-item 高 76 加 4px 间距），末尾再留 8px，
  // 免得刚好填满时因为一像素误差冒出滚动条。
  const size = avail > 0 ? Math.max(3, Math.floor((avail - 8) / itemHeight)) : PAGE_SIZE;
  state.pageSize = size;
  return size;
}

/** 条目多了一页页翻，别把侧栏塞成一条长卷。 */
function renderPager(sel, total, page, onGo, size) {
  const box = $(sel);
  if (!box) return;
  const per = size || state.pageSize || PAGE_SIZE;
  const pages = Math.ceil(total / per);
  box.innerHTML = '';
  box.classList.toggle('hidden', pages <= 1);
  if (pages <= 1) return;
  const mk = (label, target, disabled, title) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.title = title;
    b.disabled = disabled;
    b.onclick = () => onGo(target);
    return b;
  };
  box.append(
    mk('‹', page - 1, page <= 0, '上一页'),
    Object.assign(document.createElement('span'), { textContent: (page + 1) + ' / ' + pages }),
    mk('›', page + 1, page >= pages - 1, '下一页'),
  );
}

export function renderSessionList() {
  const box = $('#session-list');
  if (!box) return;
  box.innerHTML = '';

  if (!state.sessions.length) {
    const empty = document.createElement('div');
    empty.className = 'session-empty';
    empty.textContent = '还没有对话，点上面开一局。';
    box.appendChild(empty);
    renderPager('#session-pager', 0, 0, () => {});
    return;
  }

  const size = pageSize(box);
  const pages = Math.max(1, Math.ceil(state.sessions.length / size));
  if (state.sessionPage >= pages) state.sessionPage = pages - 1;
  const visible = state.sessions.slice(state.sessionPage * size, (state.sessionPage + 1) * size);
  renderPager('#session-pager', state.sessions.length, state.sessionPage, (page) => {
    state.sessionPage = page;
    renderSessionList();
  });

  for (const s of visible) {
    const item = document.createElement('div');
    item.className = 'session-item'
      + (state.session && state.session.id === s.id ? ' active' : '');

    const body = document.createElement('div');
    body.className = 'si-body';
    const cover = (storyOf(s) || {}).cover || '';
    if (cover) body.appendChild(miniCover(thumbOf(s)));
    const title = document.createElement('div');
    title.className = 'si-title';
    title.textContent = s.title || '未命名故事';
    const meta = document.createElement('div');
    meta.className = 'si-meta';
    // 两种模式都显示角色数：一般模式也有配角，只是不用角色扮演的说话格式
    meta.textContent = (s.mode === 'rp' ? '扮演' : '一般')
      + ' · ' + ((s.char_count || 0) + ' 个角色')
      + ' · ' + ((s.message_count || 0) + ' 条')
      + (s.has_summary ? ' · 已压缩' : '');
    const text = document.createElement('div');
    text.className = 'si-text';
    text.append(title, meta);
    body.append(text);

    const del = document.createElement('button');
    del.className = 'si-del';
    del.type = 'button';
    del.textContent = '×';
    del.title = '删除这个故事';
    del.onclick = (e) => {
      e.stopPropagation();
      removeSession(s);
    };

    item.append(body, del);
    item.onclick = () => openSession(s.id);
    box.appendChild(item);
  }
}

/** 故事视图：一份设定 + 它开过的所有对话。 */
export async function loadStories() {
  try {
    state.stories = await api('/api/stories');
  } catch (e) {
    state.stories = [];
    toast('读取故事列表失败：' + e.message, 'error');
  }
  renderStoryList();
}

/** 导入 SillyTavern 角色卡（PNG / JSON）：文件交给后端解析成故事，再直接打开那份设定。 */
export async function importCardStory(file) {
  if (!file) throw new Error('没有选中角色卡文件');
  if (file.size >= 2 * 1024 * 1024) {
    throw new Error('角色卡文件太大（上限 2 MB）');
  }
  const fd = new FormData();
  fd.append('file', file);
  const res = await fetch('/api/stories/import-card', {
    method: 'POST',
    headers: { 'X-Card-Upload': '1' },
    body: fd,
  });
  let data = null;
  try { data = await res.json(); } catch (e) { /* 下面按状态码报错 */ }
  if (!res.ok) throw new Error((data && data.error) || ('导入失败（' + res.status + '）'));
  switchSideView('stories');
  await loadStories();
  await selectStory(data.id);
  return data;
}

function runsOf(storyId) {
  return (state.sessions || []).filter((s) => s.story_id === storyId);
}

const PICK_PER_PAGE = 10;

/** 新对话弹窗里的「我扮演」下拉：列出身份库，默认沿用故事设定。 */
function fillPickPersona() {
  const sel = $('#pick-persona');
  if (!sel) return;
  const list = (state.conf && state.conf.personas) || [];
  sel.innerHTML = '';
  const fallback = document.createElement('option');
  fallback.value = '';
  fallback.textContent = list.length ? '沿用设定' : '还没有存过身份';
  sel.appendChild(fallback);
  for (const p of list) {
    const o = document.createElement('option');
    o.value = p.name;
    o.textContent = p.name;
    sel.appendChild(o);
  }
  sel.value = '';
  sel.disabled = !list.length;
}

function personaNamed(name) {
  if (!name) return null;
  return ((state.conf && state.conf.personas) || []).find((p) => p.name === name) || null;
}

/** 对话视图的「＋」：先挑一份故事当模板，再开一局。 */
export async function openPickStory() {
  if (state.busy) { toast('正在生成回复，稍后再开新对话', 'error'); return; }
  await loadStories();
  state.pickPage = 0;
  renderPickList();
  fillPickPersona();
  const auto = $('#pick-auto-opening');
  if (auto) auto.checked = false;
  $('#pick-blank').onclick = () => {
    if (auto && auto.checked) {
      toast('空白故事没有上下文，自动开场白要等设定写好后再用', 'error');
    }
    startRun('', {
      autoOpening: false,
      personaName: ($('#pick-persona') && $('#pick-persona').value) || '',
    });
  };
  $('#pick-story-modal').classList.remove('hidden');
}

function renderPickList() {
  const box = $('#pick-list');
  if (!box) return;
  box.innerHTML = '';
  const stories = state.stories || [];
  const pages = Math.max(1, Math.ceil(stories.length / PICK_PER_PAGE));
  if (state.pickPage >= pages) state.pickPage = pages - 1;

  if (!stories.length) {
    const empty = document.createElement('div');
    empty.className = 'pick-empty';
    empty.textContent = '还没有故事设定。先去「故事」里建一份，或者从空白开始。';
    box.appendChild(empty);
  }

  const start = state.pickPage * PICK_PER_PAGE;
  for (const story of stories.slice(start, start + PICK_PER_PAGE)) {
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'pick-item';

    // 有封面就放缩略图，没有就留个占位块，卡片高度才齐
    const shot = document.createElement('div');
    shot.className = 'pi-shot';
    const src = story.thumb || story.cover;
    if (src) {
      const img = document.createElement('img');
      img.src = src;
      img.alt = '';
      img.loading = 'lazy';
      // 小图可能已经被清掉了，加载失败就退成占位块，别留个破图
      img.onerror = () => {
        shot.innerHTML = '';
        shot.classList.add('pi-shot-empty');
        shot.textContent = '无封面';
      };
      shot.appendChild(img);
    } else {
      shot.classList.add('pi-shot-empty');
      shot.textContent = '无封面';
    }

    const body = document.createElement('div');
    body.className = 'pi-body';
    const title = document.createElement('b');
    title.textContent = story.title || '未命名故事';
    title.title = title.textContent;
    const meta = document.createElement('span');
    meta.textContent = story.character_count + ' 个角色 · 开过 ' + (story.runs || 0) + ' 局';
    body.append(title, meta);
    const go = document.createElement('i');
    go.className = 'pi-go';
    go.textContent = '›';
    item.append(shot, body, go);
    item.onclick = () => startRun(story.id, {
      autoOpening: !!($('#pick-auto-opening') && $('#pick-auto-opening').checked),
      personaName: ($('#pick-persona') && $('#pick-persona').value) || '',
    });
    box.appendChild(item);
  }

  renderPager('#pick-pager', stories.length, state.pickPage, (page) => {
    state.pickPage = page;
    renderPickList();
  }, PICK_PER_PAGE);
}

export function closePickStory() {
  const el = $('#pick-story-modal');
  if (el) el.classList.add('hidden');
}

/** 新开一局时选了口「让 AI 写开场白」：把空会话的开场流式写进对话视图。 */
export async function streamOpening(sid) {
  const s = state.session;
  if (!s || s.id !== sid) return;
  const box = $('#messages');
  if (!box) return;
  const empty = box.querySelector('.empty');
  if (empty) empty.remove();
  const turnBox = document.createElement('div');
  turnBox.className = 'turn';
  box.appendChild(turnBox);
  const plain = (s.mode || (state.conf && state.conf.mode)) === 'normal';
  const aiLabel = s.ai_name || 'AI';
  let speaker = '';
  let acc = '';
  let current = renderStreaming(turnBox, '', aiLabel, 0, plain);
  const startedAt = Date.now();
  const paint = () => {
    current = renderStreaming(turnBox, acc, speaker || aiLabel,
      Math.floor((Date.now() - startedAt) / 1000), plain) || current;
  };
  tellOpeningBusy(true);
  scrollToBottom(true);
  setAiStatus('正在生成开场白…', 'warn');
  const ticker = setInterval(paint, 500);
  try {
    await streamSSE('/api/sessions/' + sid + '/opening', {}, (ev) => {
      if (ev.type === 'speaker') {
        speaker = ev.name || '';
        paint();
      } else if (ev.type === 'delta') {
        acc += ev.content || '';
        paint();
        scrollToBottom(true);
      } else if (ev.type === 'retry') {
        acc = '';
        paint();
        setAiStatus('第 ' + ev.attempt + '/' + ev.max + ' 次重试：' + (ev.reason || ''), 'warn');
      } else if (ev.type === 'error') {
        throw new StreamEventError(ev.message || '生成失败');
      }
    }, { idleTimeout: 240000 });
    await refreshCurrentSession();
    if (state.session && state.session.id === sid) renderMessages();
  } catch (e) {
    toast('生成开场白失败：' + e.message, 'error');
    if (state.session && state.session.id === sid) renderMessages();
  } finally {
    clearInterval(ticker);
    tellOpeningBusy(false);
    if (state.session && state.session.id === sid) focusComposer({ force: true });
  }
}

/** 开场白生成期间的忙碌锁与状态栏，和普通发送共用一套。 */
function tellOpeningBusy(on) {
  state.busy = on;
  state.stopped = false;
  if (!on) setAiStatus('', '');
  syncAll();
}

async function startRun(storyId, opts = {}) {
  try {
    const autoOpening = !!opts.autoOpening && !!storyId;
    const created = await newRun(storyId || '', undefined, {
      autoOpening,
      persona: personaNamed(opts.personaName),
    });
    state.session = created;
    state.aiStatus = { text: '', kind: '' };
    closePickStory();
    switchSideView('sessions');
    renderMessages();
    syncAll();
    await loadSessions();
    await loadStories();
    if (autoOpening) {
      await streamOpening(created.id);
      await loadSessions();
    }
    setTimeout(() => focusComposer({ force: true }), 0);
  } catch (e) {
    toast('开新对话失败：' + e.message, 'error');
  }
}

/** 故事列表里的「＋」：新建一份空设定，随后直接进设定弹窗填。 */
export async function createStory() {
  const story = await api('/api/stories', { method: 'POST', body: {} });
  await loadStories();
  return story;
}

async function removeStory(story) {
  const runs = runsOf(story.id).length;
  const hint = runs
    ? '它已经开过 ' + runs + ' 局对话，删掉只影响设定，对话本身会留着。'
    : '这份设定会被删掉。';
  if (!confirm('确定删除故事《' + (story.title || '未命名') + '》？' + hint)) return;
  try {
    await api('/api/stories/' + story.id, { method: 'DELETE' });
    await loadStories();
    if (state.selectedStory === story.id) {
      // 删掉的正是右侧正在编辑的那份，面板得退回空态，不能继续显示已删内容
      state.selectedStory = '';
      const empty = $('#pane-empty');
      if (empty) empty.classList.remove('hidden');
      const form = $('#settings-form');
      if (form && form.parentElement && form.parentElement.id === 'story-pane') {
        form.classList.add('hidden');
      }
    }
    renderStoryList();
    toast('故事已删除', 'ok');
  } catch (e) {
    toast('删除失败：' + e.message, 'error');
  }
}


/** 列表里的小图。没封面的话调用方不会调它。 */
function miniCover(src) {
  const img = document.createElement('img');
  img.className = 'si-cover';
  img.alt = '';
  img.loading = 'lazy';
  // 传进来的是小图地址；万一没生成就回退到原图
  img.src = src || '';
  img.onerror = () => {
    if (src && src.indexOf('/thumbs/') !== -1) {
      img.onerror = null;
      img.src = src.replace('/thumbs/', '/');
    }
  };
  return img;
}

/** 一局对话没自己的封面，用它所属故事的。 */
function coverOfStory(storyId) {
  if (!storyId) return '';
  const story = (state.stories || []).find((x) => x.id === storyId);
  return (story && story.cover) || '';
}

/** 老会话没有 story_id，退一步按标题认。 */
function storyOf(sess) {
  if (!sess) return null;
  const all = state.stories || [];
  if (sess.story_id) {
    const hit = all.find((x) => x.id === sess.story_id);
    if (hit) return hit;
  }
  if (sess.title) return all.find((x) => x.title === sess.title) || null;
  return null;
}

function thumbOf(sess) {
  const story = storyOf(sess);
  if (!story) return '';
  if (story.thumb) return story.thumb;
  return story.cover ? '/covers/' + encodeURIComponent(story.cover) : '';
}

export function renderStoryList() {
  const box = $('#story-list');
  if (!box) return;
  box.innerHTML = '';

  const stories = state.stories || [];
  if (!stories.length) {
    const empty = document.createElement('div');
    empty.className = 'session-empty';
    empty.textContent = '还没有故事设定，点上面新建一份。';
    box.appendChild(empty);
    renderPager('#story-pager', 0, 0, () => {});
    return;
  }

  const size = pageSize(box);
  const pages = Math.max(1, Math.ceil(stories.length / size));
  if (state.storyPage >= pages) state.storyPage = pages - 1;
  renderPager('#story-pager', stories.length, state.storyPage, (page) => {
    state.storyPage = page;
    renderStoryList();
  });
  const visible = stories.slice(state.storyPage * size, (state.storyPage + 1) * size);

  for (const story of visible) {
    const runs = runsOf(story.id);
    const item = document.createElement('div');
    item.className = 'story-item'
      + (state.selectedStory === story.id ? ' active' : '');

    const head = document.createElement('div');
    head.className = 'si-body';
    // 有封面就在标题前面放张小图；没有就不占位，行高不会参差
    if (story.cover) head.appendChild(miniCover(story.thumb || ('/covers/' + encodeURIComponent(story.cover))));
    const title = document.createElement('div');
    title.className = 'si-title';
    title.textContent = story.title || '未命名故事';
    const meta = document.createElement('div');
    meta.className = 'si-meta';
    meta.textContent = runs.length + ' 局 · ' + story.character_count + ' 个角色';
    const text = document.createElement('div');
    text.className = 'si-text';
    text.append(title, meta);
    head.append(text);

    item.onclick = () => selectStory(story.id);

    const del = document.createElement('button');
    del.className = 'si-del';
    del.type = 'button';
    del.textContent = '×';
    del.title = '删除这份故事设定';
    del.onclick = (e) => {
      e.stopPropagation();
      removeStory(story);
    };

    item.append(head, del);
    box.appendChild(item);
  }
}

const VIEW_KEY = 'lt.view';
const STORY_KEY = 'lt.story';
const SESSION_KEY = 'lt.session';

function remember(key, value) {
  try { localStorage.setItem(key, value || ''); } catch (e) { /* 隐私模式下忽略 */ }
}

function recall(key) {
  try { return localStorage.getItem(key) || ''; } catch (e) { return ''; }
}

/** 刷新后要回到原来那一页：视图、选中的故事、打开的对话都记着。 */
export function savedView() {
  return recall(VIEW_KEY) === 'sessions' ? 'sessions' : 'stories';
}

export function savedStory() {
  return recall(STORY_KEY);
}

export function savedSession() {
  return recall(SESSION_KEY);
}

export function switchSideView(view) {
  state.sideView = view === 'stories' ? 'stories' : 'sessions';
  remember(VIEW_KEY, state.sideView);
  const storyView = state.sideView === 'stories';
  const storyBlock = $('#story-block');
  const sessionBlock = $('#session-block');
  if (storyBlock) storyBlock.classList.toggle('hidden', !storyView);
  if (sessionBlock) sessionBlock.classList.toggle('hidden', storyView);
  const seg = $('#side-seg');
  if (seg) {
    for (const btn of seg.querySelectorAll('button')) {
      btn.classList.toggle('active', btn.dataset.view === state.sideView);
    }
  }
  const pane = $('#story-pane');
  if (pane) pane.classList.toggle('hidden', !storyView);
  document.body.classList.toggle('story-view', storyView);
  // 设定按钮只在对话视图出现。切视图不经 syncAll，这里自己算。
  const setBtn = $('#btn-settings');
  if (setBtn) {
    setBtn.classList.toggle('hidden', storyView);
    setBtn.disabled = storyView || !state.session || state.busy;
  }
  if (storyView) {
    loadStories();
    // 表单可能还挂在弹窗里（上一轮在对话视图打开过设定），切回来要搬进面板
    if (state.selectedStory) openSettings({ storyId: state.selectedStory });
  }
  syncHeader();
}

/** 点故事 = 在右侧打开它的设定。 */
export async function selectStory(storyId) {
  state.selectedStory = storyId;
  remember(STORY_KEY, storyId);
  renderStoryList();
  switchSideView('stories');
  closeNav();
  const empty = $('#pane-empty');
  if (empty) empty.classList.add('hidden');
  // switchSideView 已经按新的 selectedStory 打开过一次设定。
  // 这里再调一次就是两个并发请求，后回的覆盖先回的，
     // 表现就是快速点两个故事时看到上一个。
  syncCoverThumb();
}

// 连点两个会话时，先发出去的那个可能后回来，把 state.session 覆盖成上一个
// 会话——标题、消息、侧栏高亮、记住的那一局全指向别人。序号对不上就丢弃。
let openEpoch = 0;

export async function openSession(id) {
  if (state.busy) { toast('正在生成回复，稍后再切换故事', 'error'); return; }
  const mine = ++openEpoch;
  // 换一局就先把上一局的尾巴收掉：朗读是模块级单例，不停会接着念上一个
  // 会话的内容，而那个"暂停"按钮已经随 DOM 重建消失了，用户没法叫停；
  // 轮询也一样，留着会每 2.5 秒去问一个你已经不看的会话写完没有
  stopSpeaking();
  stopBusyWatch();
  try {
    const sess = await api('/api/sessions/' + id);
    if (mine !== openEpoch) return;
    state.session = sess;
    state.aiStatus = { text: '', kind: '' };
    remember(SESSION_KEY, state.session.id);
    $('#settings-modal').classList.add('hidden');
    closeNav();
    renderSessionList();
    if (state.sideView === 'stories') renderStoryList();
    $('#input').value = loadDraft(state.session.id);
    renderMessages();
    syncAll();
    focusComposer({ force: true });
  } catch (e) {
    if (mine !== openEpoch) return;      // 已经被更晚的一次点击取代了
    toast('打开失败：' + e.message, 'error');
  }
}

export async function createSession() {
  return api('/api/sessions', { method: 'POST', body: {} });
}

/** 用同一个故事的设定再开一局：设定照抄，对话从零开始。
 * opts.autoOpening = 先不放设定里那句开场白，等 /opening 现写；
 * opts.persona = 这次不改故事设定，直接用身份库里的这一组「我扮演」。 */
export async function newRun(storyId, mode, opts = {}) {
  const body = { story_id: storyId };
  if (mode) body.mode = mode;
  if (opts.autoOpening) body.auto_opening = true;
  if (opts.persona) {
    const p = opts.persona;
    body.user_name = p.name || '';
    body.user_role = p.role || '';
    body.user_state = p.state || '';
    body.user_voice = p.voice || '';
    body.user_style = p.style || '';
  }
  const created = await api('/api/sessions', { method: 'POST', body });
  remember(SESSION_KEY, created.id);   // 刷新后要回到这一局
  return created;
}

async function removeSession(s) {
  if (state.busy) { toast('正在生成回复，稍后再删除', 'error'); return; }
  if (!confirm('确定删除《' + (s.title || '未命名故事') + '》？不可恢复。')) return;
  try {
    await api('/api/sessions/' + s.id, { method: 'DELETE' });
    if (state.session && state.session.id === s.id) {
      state.session = null;
      remember(SESSION_KEY, '');
      renderMessages();
    }
    syncAll();
    await loadSessions();
    focusComposer();
  } catch (e) {
    toast('删除失败：' + e.message, 'error');
  }
}

export async function clearSession() {
  if (!state.session) return;
  if (state.busy) { toast('正在生成回复，稍候再清空', 'error'); return; }
  if (!confirm('清空当前对话？剧情记录会被删除（设定保留）。')) return;
  try {
    await api('/api/sessions/' + state.session.id + '/clear', { method: 'POST' });
    await refreshCurrentSession();
    renderMessages();
    syncAll();
    toast('已清空', 'ok');
    focusComposer();
  } catch (e) {
    toast('清空失败：' + e.message, 'error');
  }
}

export async function compressSession(btn) {
  if (!state.session) return;
  if (state.busy) return;
  // 压缩是单向的：原文还在文件里，但不再进上下文，后面几轮都是照摘要接着写。
  // 压缩前会自动存一个「压缩前」的存档点，不过先问一句更省事
  if (!confirm('压缩会把更早的剧情折叠成一段摘要：原文还在，但不再进上下文，之后的回复都照摘要接着写。继续？')) return;
  if (btn) btn.disabled = true;
  toast('正在压缩上下文…');
  try {
    const r = await api('/api/sessions/' + state.session.id + '/compress', { method: 'POST' });
    await refreshCurrentSession();
    renderMessages();
    syncAll();
    toast(r.ok ? '已压缩，早期剧情折叠为前情提要' : '消息还不多，暂时不用压缩', 'ok');
  } catch (e) {
    toast('压缩失败：' + e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** 静默拉取当前故事最新状态（标题、上下文、消息、前情提要）。 */
export async function refreshCurrentSession() {
  if (!state.session) return null;
  try {
    const sid = state.session.id;
    const fresh = await api('/api/sessions/' + sid);
    // 等的这几百毫秒里可能已经切到另一局，旧响应不能把它改回去
    if (!state.session || state.session.id !== sid) return null;
    state.session = fresh;
    return fresh;
  } catch (e) {
    return null;
  }
}
