/** 发送消息、流式接收、发送状态与失败处理。 */
import { streamSSE, StreamEventError } from './api.js';
import { state } from './state.js';
import {
  $, toast, buildMessage, buildTurn, renderTurn, renderStreaming,
  setAiStatus, appendRetryHint, renderMessages, askCharacterPick,
  scrollToBottom, syncAll, syncComposer, focusComposer, mdToHtml, escapeHtml, updateSub,
  clearDraft, feedStream, flushStream, setStreamSpeech,
} from './ui.js';
import { loadSessions, refreshCurrentSession } from './sessions.js';
import { api } from './api.js';

/** 状态更新挪到后台算了：正文先显示，算完再补状态栏。

    后端在会话里记 states_done=轮次，拉到它变了才算真的算完；
    没变就再来一次，最多四趟。还是拿不到就算了——下一轮开头会重新算，
    为这个弹错反而打扰人。 */
async function waitStates(s, turnNo) {
  for (let i = 0; i < 4; i++) {
    await new Promise((r) => setTimeout(r, 2500));
    if (state.session !== s) return;
    try {
      const r = await api('/api/sessions/' + s.id);
      if (r.states_done === turnNo) {
        s.status = r.status || s.status;
        s.characters = r.characters || s.characters;
        if (state.session === s) { syncAll(); renderMessages(); }
        return;
      }
    } catch (e) { /* 网络抖一下，下一趟再试 */ }
  }
}

/** 续写拼接：模型常把上一句末尾重复一遍，能对上就切掉。跟后端 _join_text 同一套规则。 */
function joinText(prev, extra) {
  if (!extra) return prev || '';
  if (!prev) return extra;
  for (const n of [6, 4, 2, 1]) {
    const head = extra.slice(0, n);
    if (head && prev.endsWith(head)) return prev + extra.slice(n);
  }
  return prev + extra;
}

const TICK_MS = 1000;          // 状态栏按整秒走
const WAIT_MS = 240000;        // 单次等待上限 240 秒
const STATUS_KEEP_MS = 4000;   // 「完成」状态保留时长

const secondsSince = (start) => Math.floor((Date.now() - start) / 1000);

function clearStatusSoon() {
  setTimeout(() => {
    if (state.busy) return;
    state.aiStatus = { text: '', kind: '' };
    syncComposer();
  }, STATUS_KEEP_MS);
}

/**
 * 发之前先跟物品账本对一下：输入里提到的东西如果记在别人名下，先问一句。
 * 事中拦一下，比事后让模型把剧情圆回来便宜得多。
 */
function itemConflict(text) {
  const sess = state.session;
  if (!sess) return null;
  const items = (sess.status && sess.status.items) || {};
  // 旧数据里 items 可能是一串文字（没写名字的公共物品），那种分不出归属，不拦
  if (!items || typeof items !== 'object' || Array.isArray(items)) return null;
  const me = sess.user_name || '我';
  const split = (bag) => (Array.isArray(bag) ? bag : String(bag || '').split(/[、,，;；]/))
    .map((n) => String(n).trim())
    .filter(Boolean);
  // 用户说的「我」就是主角，所以先看主角自己名下有没有。
  // 主角也有一份的东西不算冲突，否则拿着自己的东西还要被拦一下。
  const mine = new Set(split(items[me]));
  const found = new Map();
  for (const owner of Object.keys(items)) {
    if (owner === me) continue;
    for (const name of split(items[owner])) {
      // 单字（伞、刀）太容易撞上普通用词，只认两个字符以上的
      if (name.length < 2 || !text.includes(name)) continue;
      if (mine.has(name)) continue;
      if (!found.has(name)) found.set(name, []);
      if (!found.get(name).includes(owner)) found.get(name).push(owner);
    }
  }
  if (!found.size) return null;
  const [item, owners] = found.entries().next().value;
  return { item, owners };
}

let conflictPassed = '';

function hideConflict() {
  const tip = $('#conflict-tip');
  if (tip) { tip.classList.add('hidden'); tip.innerHTML = ''; }
}

function showConflict(hit, text) {
  const tip = $('#conflict-tip');
  if (!tip) return;
  tip.innerHTML = '';
  const msg = document.createElement('span');
  msg.textContent = '⚠ 「' + hit.item + '」账本上记在' + hit.owners.join('、')
    + '名下，你自己这边没有。这条消息说你手上有它。';
  const fix = document.createElement('button');
  fix.type = 'button';
  fix.textContent = '仍然发送';
  fix.onclick = () => {
    conflictPassed = text;
    hideConflict();
    sendFromInput();
  };
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.className = 'ghost';
  cancel.textContent = '改一下';
  cancel.onclick = () => { hideConflict(); focusComposer({ force: true }); };
  tip.append(msg, fix, cancel);
  tip.classList.remove('hidden');
}

/** 输入框 → 校验 → 发送。 */
export async function sendFromInput() {
  const input = $('#input');
  if (!state.session) {
    toast('先新建或选择一个故事', 'error');
    focusComposer();
    return;
  }
  if (state.busy) {
    toast('正在生成回复，稍候再发下一句', 'error');
    focusComposer();
    return;
  }
  const text = (input.value || '').trim();
  if (!text) {
    toast('先说点什么吧');
    focusComposer({ force: true });
    return;
  }
  if (conflictPassed !== text) {
    const hit = itemConflict(text);
    if (hit) { showConflict(hit, text); return; }
  }
  conflictPassed = '';
  hideConflict();
  input.value = '';
  clearDraft(state.session.id);
  syncComposer();
  await sendMessage(text, { isRetry: false });
}

export async function retryLast(text, swipe = false) {
  // 这三条以前都是静默 return，点了重发什么都不发生，看着像按钮坏了
  if (!state.session) { toast('还没选中对话', 'error'); return; }
  if (state.busy) { toast('上一轮还在生成，等它写完再重发', 'error'); return; }
  if (!text) { toast('这条前面没有可以重发的用户消息', 'error'); return; }
  if (swipe) {
    await sendMessage(text, { isRetry: true, isSwipe: true });
    return;
  }
  // 只有「上一条就是这条没答上的用户消息」才算重试；
  // 否则后端会真的新增一条，界面也必须把它渲染出来
  const msgs = state.session.messages || [];
  const last = msgs[msgs.length - 1];
  const pending = !!last && last.role === 'user'
    && (last.content || '').trim() === text.trim();
  await sendMessage(text, { isRetry: pending });
}

/** 生成中把发送按钮换成「停止」：写歪了不该等它吐完 600 字。 */
function showStopButton(onStop) {
  const send = $('#btn-send');
  const stop = $('#btn-stop');
  if (send) send.classList.add('hidden');
  if (!stop) return;
  stop.classList.remove('hidden');
  stop.onclick = () => {
    stop.disabled = true;
    stop.textContent = '停止中…';
    onStop();
  };
  stop.disabled = false;
  stop.textContent = '■ 停止';
}

function hideStopButton() {
  const send = $('#btn-send');
  const stop = $('#btn-stop');
  if (stop) {
    stop.classList.add('hidden');
    stop.disabled = false;
    stop.textContent = '■ 停止';
  }
  if (send) send.classList.remove('hidden');
}

async function sendMessage(text, { isRetry, isContinue, isSwipe }) {
  const s = state.session;
  if (!s.ai_role && !s.world) {
    toast('先点右上角「设定」，把角色和背景写一下', 'error');
    return;
  }

  const box = $('#messages');
  if (isContinue && box) {
    const turns = box.querySelectorAll('.turn');
    const tailTurn = turns[turns.length - 1];
    if (tailTurn) tailTurn.remove();
  }
  const empty = box && box.querySelector('.empty');
  if (empty) empty.remove();
  const oldHint = box && box.querySelector('.retry-hint');
  if (oldHint) oldHint.remove();

  const userLabel = s.user_name || '我';
  const aiLabel = s.ai_name || 'AI';
  if (!isRetry && !isContinue && box) {
    box.appendChild(buildMessage('user', text, userLabel).el);
    // 本地数组也要有这条：renderMessages 读的是 s.messages，
    // 只贴在 DOM 上的消息下一次重绘就没了。
    // 后端在流开始前就已经存下这条，这里只是跟着镜像一份。
    if (!Array.isArray(s.messages)) s.messages = [];
    s.messages.push({ role: 'user', content: text });
  }

  // 生成中不露角色名：只有旁白块 + 一个带省略号和秒数的气泡
  const turnBox = document.createElement('div');
  turnBox.className = 'turn';
  if (box) box.appendChild(turnBox);
  let speaker = '';
  let current = renderStreaming(turnBox, '', aiLabel, 0);
  scrollToBottom(true);

  state.busy = true;
  state.stopped = false;
  syncAll();
  focusComposer({ force: true });

  const startedAt = Date.now();
  let acc = '';
  let longestAcc = '';
  let gotDone = false;
  let success = false;
  let draftShown = false;

  // 一般模式整段都是叙述，直接进气泡，不再拆旁白块
  const isPlain = !!(state.conf && state.conf.mode === 'normal');
  // 秒数只出现在气泡里，底部状态栏不重复读秒
  const repaint = () => {
    if (gotDone) return;
    // 状态行是给程序解析的，生成过程中先遮掉，否则正文里会闪出一行 [[在场：…]]。
    // 收尾时 done.turn 是清洗过的，这里只管生成中这一屏
    const shown = acc.replace(/\[\[[^\[\]]*\]\]/g, '');
    current = renderStreaming(
      turnBox, shown, speaker || aiLabel, secondsSince(startedAt), isPlain,
    ) || current;
  };
  const ticker = setInterval(repaint, TICK_MS);
  setAiStatus('正在生成…', 'warn');
  const stopper = new AbortController();
  state.abortStream = stopper;
  showStopButton(async () => {
    state.stopped = true;
    // 先告诉后端"不要了"，再断流。只断流的话后端分不清是刷新还是喊停，
    // 半截内容也就没人替我们收着了
    try {
      await api('/api/chat/stop', { method: 'POST', body: { session_id: s.id } });
    } catch (e) { /* 后端没收到也只是慢一步，断流仍然生效 */ }
    stopper.abort(new DOMException('用户停止', 'AbortError'));
  });

  try {
    // 这一轮要不要边生成边读，看设置里「边生成边读」开关
    setStreamSpeech(!!(state.conf && state.conf.speech
      && state.conf.speech.mode === 'stream'));

    await streamSSE(
      '/api/chat',
      {
        session_id: s.id, message: text || '', retry: !!isRetry,
        continue: !!isContinue, swipe: !!isSwipe,
      },
      (ev) => {
        if (ev.type === 'speaker') {
          speaker = ev.name || '';
          repaint();

        } else if (ev.type === 'delta') {
          acc += ev.content || '';
          feedStream(ev.content || '');
          repaint();
          scrollToBottom(true);

        } else if (ev.type === 'retry') {
          if (acc.length > longestAcc.length) longestAcc = acc;
          acc = '';
          repaint();
          const reason = ev.reason || '';
          if (current) current.bubble.innerHTML = '<span class="pending">第 ' + ev.attempt + '/' + ev.max
            + ' 次重试：' + escapeHtml(reason) + '…</span>'
            + '<span class="tick">' + secondsSince(startedAt) + 's</span>';
          setAiStatus('第 ' + ev.attempt + '/' + ev.max + ' 次重试：' + reason, 'warn');

        } else if (ev.type === 'error') {
          throw new StreamEventError(ev.message || '生成失败');

        } else if (ev.type === 'done') {
          gotDone = true;
          if (ev.title) s.title = ev.title;
          const turn = ev.turn || (acc ? (isPlain
            ? { narrator: acc, speaker: '', line: '' }
            : { narrator: '', speaker: speaker || aiLabel, line: longestAcc || acc }) : null);
          if (turn && (turn.line || turn.narrator || (turn.lines || []).length)) {
            if (isContinue) {
              // 续写：本地也拼到上一条上，然后整块重绘。
              // 只把增量渲染进 turnBox 的话，s.messages 里还是拼接前的旧内容，
              // 一重绘就凭空多出一条只含增量的气泡。
              const tail = (s.messages && s.messages.length)
                ? s.messages[s.messages.length - 1] : null;
              if (tail && tail.role === 'assistant') {
                tail.narrator = joinText(tail.narrator || '', turn.narrator || '');
                tail.content = joinText(tail.content || '', turn.line || '');
                if ((turn.lines || []).length) {
                  tail.lines = (tail.lines || []).concat(turn.lines);
                }
              }
              if (turnBox.parentNode) turnBox.remove();
            } else if (isSwipe) {
              // 新候选已经由后端并进原消息了。本地 s.messages 里还是旧版本，
              // 先保留这轮临时渲染，等会话拉回来再整表重绘，避免闪一下旧候选。
              current = renderTurn(turnBox, turn) || current;
            } else {
              // 完成后重排：先画外音，再按发言顺序排角色气泡
              current = renderTurn(turnBox, turn) || current;
              if (!s.messages) s.messages = [];
              const msg = { role: 'assistant', content: turn.line || '' };
              if (turn.narrator) msg.narrator = turn.narrator;
              if (turn.speaker) msg.speaker = turn.speaker;
              if ((turn.lines || []).length) msg.lines = turn.lines;
              s.messages.push(msg);
            }
          }
          if (ev.characters) s.characters = ev.characters;
          if (ev.pending_character && ev.pending_character.name) {
            const pending = ev.pending_character;
            askCharacterPick(pending, s.characters || []).then(async (drop) => {
              try {
                const r = await api('/api/sessions/' + s.id + '/character-pick', {
                  method: 'POST', body: { drop },
                });
                s.characters = r.characters;
                renderMessages();
                syncAll();
                toast(drop ? ('换掉了 ' + drop + '，' + r.added + ' 进来了') : '这次没登记新角色', 'ok');
              } catch (e) {
                toast('调整角色失败：' + e.message, 'error');
              }
            });
          }
          if (ev.status) s.status = ev.status;
          if (ev.states_pending && ev.turn_no) waitStates(s, ev.turn_no);
          s.context_tokens = ev.context_tokens;
          if (ev.context) s.context = ev.context;
          updateSub();
          setAiStatus('已完成', 'ok');
          clearStatusSoon();
          if (ev.attempts && ev.attempts > 1) {
            toast('已在自动重试 ' + (ev.attempts - 1) + ' 次后成功', 'ok');
          }
          // 数据已经齐了，立即重绘。流式期间那个 turnBox 是临时容器，
          // 没有消息下方那条工具栏；只有重绘过才有。
          //
          // 只在还停在这一局时才画：renderMessages 读的是 state.session，
          // 中途切走了的话画出来的是你正看着的那一局，不是刚写完的这一局。
          if (isSwipe) {
            if (state.session && state.session.id === s.id) {
              // 完成时后端已把新回复并入原消息；拉回带 swipes 的那份再重绘。
              // 这期间保留刚画好的临时 turn，用户不会看到内容闪回旧候选。
              refreshCurrentSession().then((fresh) => {
                if (fresh && state.session && state.session.id === s.id) {
                  renderMessages();
                  syncAll();
                }
              }).catch(() => { /* 最后 finally 还会再拉一次 */ });
            }
          } else if (state.session === s) renderMessages();
          // 剩下的尾巴不管有没有句号都念完
          flushStream();
        }
      },
      { idleTimeout: WAIT_MS, signal: stopper.signal }
    );

    if (!gotDone) throw new Error('连接提前中断，未收到完整回复');
    success = true;

  } catch (e) {
    // 没收到 done 也把已生成的那几句念完，否则听到一半戛然而止
    flushStream();
    const stopped = state.stopped;
    const shown = longestAcc || acc;
    current = renderStreaming(turnBox, shown, speaker || aiLabel, 0, isPlain) || current;
    if (stopped) {
      // 半截内容后端已经替我们存下了（_save_partial），这里只管把说法写清楚。
      // 以前是画一个 DOM 草稿，可 finally 里 refresh 会 renderMessages 整表重画，
      // 草稿不在 s.messages 里，连按钮一起被抹掉——想重发都找不到地方点
      setAiStatus('已停止', 'warn');
      if (shown.trim()) draftShown = true;
    } else {
      const msg = (e && e.message) ? e.message : String(e);
      if (current) {
        current.bubble.innerHTML = (shown ? mdToHtml(shown) + '<br>' : '')
          + '<span class="err">⚠ ' + escapeHtml(msg) + '</span>';
      }
      setAiStatus('生成失败：' + msg, 'error');
      toast('生成失败：' + msg, 'error');
    }

  } finally {
    state.abortStream = null;
    hideStopButton();
    clearInterval(ticker);
    if (current && current.bubble) current.bubble.classList.remove('typing');
    state.busy = false;
    syncAll();

    // 光标回输入框：按钮在发送时被禁用过，浏览器会把它变成 body 焦点
    focusComposer({ force: document.activeElement === document.body });
    requestAnimationFrame(() => focusComposer());
    setTimeout(() => focusComposer(), 60);

    // 停止也算没答上，只是把话说清楚，别让人以为是模型挂了
    // 换候选失败时旧回复还在，不需要再挂一个「重试上一条」
    if (!success && !(draftShown) && !isSwipe) appendRetryHint(text, state.stopped);

    // 首次渲染已经在 done 里做完了，这里只校准差异。
    // 任何抛出都不能把已经画好的界面拖垮，所以各自包住。
    (async () => {
      // 喊停之后后端还要把半截存下来，抢在它前面拉只会拉到"还没有回复"。
      // 等到它不忙了再拉，那半截才会带着操作按钮出现
      if (state.stopped) await waitNotBusy(s.id);
      try {
        const fresh = await refreshCurrentSession();
        if (fresh) {
          updateSub();
          syncAll();
          // 本地先画的那一份可能和落盘的差一点（标题、角色、状态都会被后端再洗一遍），
          // 拿到真相后再对齐一次。正在编辑就不动，renderMessages 自己会跳过。
          // 这里不能再比 state.session === s：refresh 已经把 state.session 换成了
          // 新对象，比下去永远是假，重绘这条线就白死了——停止之后没有按钮就是这么来的。
          // refresh 内部校验过 id 没变，能返回 fresh 就是同一局。
          renderMessages();
        }
      } catch (e) { /* 校准失败不影响已经显示的内容 */ }
      try { await loadSessions(); } catch (e) { /* 列表没刷新就等下一次 */ }
    })();
  }
}

/** 等后端把这一轮收尾（存半截、放锁）。最多等 15 秒，超时就当它已经结束。 */
async function waitNotBusy(sid, timeoutMs = 15000) {
  const until = Date.now() + timeoutMs;
  while (Date.now() < until) {
    try {
      const sess = await api('/api/sessions/' + sid);
      if (!sess.busy) return true;
    } catch (e) {
      return false;
    }
    await new Promise((r) => setTimeout(r, 400));
  }
  return false;
}

/** 顶部「重试上一条」卡片与重试事件。 */
/** 上一条没写完时往下接：不重摸一轮，不新增消息。 */
export async function continueLast() {
  if (!state.session || state.busy) {
    toast('正在生成，稍等一下', 'error');
    return;
  }
  await sendMessage('', { isContinue: true });
  // 后端把新内容拼到原来那条上，拉一次才是真相
  try {
    await refreshCurrentSession();
    renderMessages();
    syncAll();
  } catch (e) { /* 拉不到就保持现状 */ }
}

export function bindRetryEvents() {
  document.addEventListener('rp:retry-last', (e) => {
    const text = e.detail && e.detail.text;
    retryLast(text);
  });
}
