/** 消息级操作：重写、就地编辑、从这里分叉。 */
import { api } from './api.js';
import { state } from './state.js';
import { continueLast } from './chat.js';
import { $, toast, renderMessages, syncAll, autoGrow, segmentsOf, speakSegments } from './ui.js';
import { loadSessions, refreshCurrentSession } from './sessions.js';
import { retryLast } from './chat.js';

function messagesOf() {
  return (state.session && state.session.messages) || [];
}

/** 找一个位置之前最近的那条用户发言。 */
function userTextBefore(index) {
  const msgs = messagesOf();
  for (let i = index - 1; i >= 0; i -= 1) {
    if (msgs[i].role === 'user') return msgs[i].content || '';
  }
  return '';
}

async function rewrite(index, confirmed) {
  if (!state.session) { toast('还没选中对话', 'error'); return; }
  if (state.busy) { toast('正在生成，稍后再重写', 'error'); return; }
  const msg = messagesOf()[index];
  // 拿不到消息说明 DOM 上的序号和记录对不上了，得说清楚，别让人以为按钮坏了
  if (!msg) { toast('这条对不上消息记录，刷新一下页面再试', 'error'); return; }
  const text = msg.role === 'user' ? (msg.content || '') : userTextBefore(index);
  if (!text) { toast('这条前面没有可以重发的用户消息', 'error'); return; }
  // 后面还有回复的话，重发会把它们删掉重写，先问一句。
  // 编辑后走 askRegenerate 那条路已经问过了，别问两遍
  if (!confirmed && hasAfter(index)
      && !confirm('重发这一句会删掉后面的 '
        + (messagesOf().length - index - 1) + ' 条，重新生成。继续？')) {
    return;
  }
  try {
    await api('/api/sessions/' + state.session.id + '/rewind', {
      method: 'POST', body: { index },
    });
    await refreshCurrentSession();
    renderMessages();
    await retryLast(text);
  } catch (e) {
    toast('重写失败：' + e.message, 'error');
  }
}

async function branch(index) {
  if (!state.session) return;
  if (state.busy) { toast('正在生成，稍后再分叉', 'error'); return; }
  try {
    const created = await api('/api/sessions/' + state.session.id + '/branch', {
      method: 'POST', body: { index },
    });
    state.session = created;
    renderMessages();
    syncAll();
    await loadSessions();
    toast('已从这里分出一条新的故事线', 'ok');
  } catch (e) {
    toast('分叉失败：' + e.message, 'error');
  }
}

/** 给最新一条 AI 回复再写一个候选：旧版收进 swipes，再走一次重发。 */
async function newSwipe(index) {
  if (!state.session) { toast('还没选中对话', 'error'); return; }
  if (state.busy) { toast('正在生成，稍后再换候选', 'error'); return; }
  const msgs = messagesOf();
  const msg = msgs[index];
  if (!msg || index !== msgs.length - 1 || msg.role !== 'assistant') {
    toast('只能给最新一条 AI 回复换候选', 'error');
    return;
  }
  const s = state.session;
  if (!s.ai_role && !s.world) {
    toast('先点右上角「设定」，把角色和背景写一下', 'error');
    return;
  }
  const text = userTextBefore(index);
  if (!text) { toast('这条回复前面没有可以重发的用户消息', 'error'); return; }
  try {
    // 不删旧回复：后端在影子会话里生成，成功后把新旧并进同一条消息；
    // 生成失败时旧回复原样留着，待发送的界面上也不会少东西。
    await retryLast(text, true);
  } catch (e) {
    toast('换候选失败：' + e.message, 'error');
  }
}

/** 在同一条回复的候选之间切换；只换正文，状态不回滚。 */
async function switchSwipe(index, delta) {
  if (!state.session) return;
  if (state.busy) { toast('正在生成，稍后再切候选', 'error'); return; }
  const msg = messagesOf()[index];
  const list = (msg && msg.swipes) || [];
  if (!list.length) return;
  const cur = Math.max(0, Math.min(list.length - 1, Number(msg.swipe) || 0));
  const to = cur + delta;
  if (to < 0 || to >= list.length) return;
  const sid = state.session.id;
  try {
    const updated = await api('/api/sessions/' + sid + '/swipe', {
      method: 'POST', body: { index, to },
    });
    // 切换请求在路上时可能已经换了会话，别把旧局的会话按到新局头上
    if (!state.session || state.session.id !== sid) return;
    state.session = updated;
    renderMessages();
    syncAll();
  } catch (e) {
    toast('切换候选失败：' + e.message, 'error');
  }
}

/** 这条后面还有别人的话吗？没有就不用问，重生成也无从谈起。 */
function hasAfter(index) {
  return messagesOf().length > index + 1;
}

/** 改了内容之后问一句：后面的回复是照着旧话写的，要不要重来。 */
function askRegenerate(index) {
  const host = document.querySelector('#messages [data-index="' + index + '"]');
  if (!host || host.querySelector('.edit-ask')) return;
  const bar = document.createElement('div');
  bar.className = 'edit-ask';
  const tip = document.createElement('span');
  tip.textContent = '已保存。后面的回复还是按原话写的。';
  const yes = document.createElement('button');
  yes.type = 'button';
  yes.className = 'ask-yes';
  yes.textContent = '重新生成';
  const no = document.createElement('button');
  no.type = 'button';
  no.textContent = '就这样';
  yes.onclick = () => {
    bar.remove();
    rewrite(index, true);
  };
  no.onclick = () => bar.remove();
  bar.append(tip, yes, no);
  host.appendChild(bar);
}

function startEdit(index, host) {
  const msg = messagesOf()[index];
  if (!msg) return;
  const bubble = host.querySelector('.bubble') || host.querySelector('.narr-body');
  if (!bubble || host.querySelector('.edit-area')) return;
  const original = msg.content || msg.narrator || '';

  const area = document.createElement('textarea');
  area.className = 'edit-area';
  // 记住这是哪一局的编辑：renderMessages 的守卫只该拦同一局的重绘，
  // 否则切到别的会话时会被拦下，标题换了、消息区还是上一局的。
  area.dataset.sid = (state.session && state.session.id) || '';
  area.value = original;

  const bar = document.createElement('div');
  bar.className = 'edit-bar';
  const save = document.createElement('button');
  save.type = 'button';
  save.textContent = '保存';
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.textContent = '取消';

  bar.append(save, cancel);
  bubble.innerHTML = '';
  bubble.append(area, bar);
  // 气泡本身只有 78% 宽，在那个框里改整段太难受：编辑时让这一条占满
  host.classList.add('editing');

  // 至少能看到 200 字：按当前宽度算一行放得下几个字，再按行高撑出底座；
  // 内容更多就继续长，长到 60vh 打住（CSS 有 max-height，超出在里面滚）。
  // 宽度按全角算，混进英文只会偏高——宁可多留白，也别让字压在滚动条下面。
  const grow = () => {
    const fs = parseFloat(getComputedStyle(area).fontSize) || 16;
    const perLine = Math.max(10, Math.floor(Math.max(200, area.clientWidth - 20) / fs));
    const floor = Math.ceil(200 / perLine) * fs * 1.7 + 18;
    autoGrow(area, floor);
  };
  area.addEventListener('input', grow);
  window.addEventListener('resize', grow);

  // 编辑态只能从这里退出：renderMessages 见到 .edit-area 会跳过重绘，
  // 不先把它摘掉，保存完和取消都停在输入框上不动。
  const closeEdit = () => {
    window.removeEventListener('resize', grow);
    host.classList.remove('editing');
    host.querySelectorAll('.edit-area, .edit-bar').forEach((el) => el.remove());
  };
  const restore = () => { closeEdit(); renderMessages(); };
  cancel.onclick = restore;
  save.onclick = async () => {
    const text = (area.value || '').trim();
    if (!text) { toast('不能存成空内容', 'error'); return; }
    save.disabled = true;
    try {
      await api('/api/sessions/' + state.session.id + '/message', {
        method: 'PUT', body: { index, content: text },
      });
      await refreshCurrentSession();
      closeEdit();
      renderMessages();
      if (text !== original && hasAfter(index)) askRegenerate(index);
      else toast('已保存这条消息', 'ok');
    } catch (e) {
      save.disabled = false;
      toast('保存失败：' + e.message, 'error');
    }
  };

  grow();
  area.focus();
  area.setSelectionRange(area.value.length, area.value.length);
}

// 同一个按钮上一次没跑完就不接第二次。
// state.busy 是异步置位的，连点两下会都在它变 true 之前进来，所以靠不住。
// speak 不用这个：它自己要把第二下当暂停。
const BUSY_ACTS = new Set(['rewrite', 'branch', 'continue', 'swipe-new',
  'swipe-prev', 'swipe-next']);
const _inFlight = new WeakSet();

export function bindMessageActions() {
  const box = $('#messages');
  if (!box) return;
  box.addEventListener('click', async (e) => {
    const btn = e.target.closest('.msg-tools button[data-act]');
    if (!btn) return;
    const host = btn.closest('[data-index]');
    if (!host) return;
    const index = Number(host.dataset.index);
    if (Number.isNaN(index)) return;
    const act = btn.dataset.act;
    if (BUSY_ACTS.has(act)) {
      if (_inFlight.has(btn)) return;
      _inFlight.add(btn);
      btn.disabled = true;
      try {
        if (act === 'rewrite') await rewrite(index);
        else if (act === 'branch') await branch(index);
        else if (act === 'swipe-new') await newSwipe(index);
        else if (act === 'swipe-prev') await switchSwipe(index, -1);
        else if (act === 'swipe-next') await switchSwipe(index, 1);
        else await continueLast();
      } finally {
        _inFlight.delete(btn);
        btn.disabled = false;
      }
      return;
    }
    if (act === 'speak') {
      // 一轮里可能是旁白（.narrator）、也可能是一个或好几个角色气泡，
      // 只取 .bubble 的话纯旁白那种回复就拿不到字。整轮取。
      // 操作条里那几个图标要先排掉，不然会读出 emoji 的名字
      const msg = messagesOf()[index];
      const segs = segmentsOf(msg, state.session && state.session.user_name);
      if (segs.length) speakSegments(segs, btn);
      else {
        // 拿不到结构化数据（比如刚流到一半）就整轮 DOM 兜底
        const clone = host.cloneNode(true);
        for (const junk of clone.querySelectorAll('.msg-tools, .edited-tag, .narr-tag')) junk.remove();
        speakSegments([{ role: '旁白', text: clone.textContent || '' }], btn);
      }
    }
    else if (act === 'edit') startEdit(index, host);
  });
}
