# -*- coding: utf-8 -*-
"""HTTP 路由。"""
import json
import os
import queue
import re
import shutil
import threading
import time
import uuid
import zipfile

import requests
from flask import (Response, abort, jsonify, redirect, render_template, request,
                   send_file, send_from_directory)
from urllib.parse import quote as url_quote, urlsplit

from .characters import (
    advance_turn, apply_change, ensure_characters,
    merge_facts, merge_status, next_speaker, parse_turn, role_labels,
    looks_like_name, parse_cast, parse_lore_batch, split_cast_line,
    upsert_character, add_lore, parse_add_cast, refresh_states,
    talkativeness_of, CHARACTER_HISTORY_KEEP, _trim_book,
)
from . import backup
from . import metrics
from .llm import reasoning_supported
from . import speech
from .config import (
    DEFAULT_PROVIDER, MAX_CHAT_ATTEMPTS, MAX_ENHANCE_ATTEMPTS,
    MAX_OPENING_ATTEMPTS, MIN_CHAT_CHARS, MODES,
    PRICES, RATINGS, REASONING_LEVELS, STYLE_PRESETS, TIERS, TIER_LABELS, app,
    backup_conf, current_target,
    clear_persist_error, persist_error,
    CURRENCY_SIGN,
    image_conf, prices, prices_text, save_image_conf, save_prices, save_speech_conf,
    memory_conf, save_memory,
    SPEECH_VOICES,
    speech_conf,
    list_local_models, load_settings, mode_for, mode_of, provider_public,
    personas, save_persona, delete_persona,
    provider_usable, reasoning_effort, save_backup_conf, save_mode,
    save_provider, save_reasoning, save_tier, save_writing, set_current_model,
    CREATIVITY_LABELS, CREATIVITY_LEVELS, CREATIVITY_TEMP,
    creativity, creativity_temp, delete_provider, provider_ids,
    reset_settings, save_creativity,
    tier, tier_context, tier_keep, tier_limits, writing, VERSION,
)
from .context import (
    COMPRESS_AT, background_compress, compress_session,
    context_info, context_tokens, total_tokens,
)
from .llm import completion_events, sse, strip_thinking

# 这些词出现在正文里，说明模型把分析过程当结果交上来了。一个不算——
# 设定里本来就可能写「他需要」；两个以上基本就是在自言自语。
# strip_thinking 能剥掉带「故事背景：」标题的那种，剥不掉的在这里退回重试。
# 一类是「只可能出现在分析里」的词，正文绝不会写，命中一个就够——
# 模型复述任务时会写「任务说」「本次任务」「用户说」，写设定时不会。
_THINK_HARD = ("用户说", "任务说", "本次任务", "用户要求", "用户想让我",
               "用户想要", "用户希望", "让我想想", "让我构思", "重新读一下",
               "再读一遍", "不要复述", "只输出正文", "不要加戏", "别加戏",
               "检查事实", "字数要控制", "这似乎是", "别的部分", "需要注意的是")
# 另一类在正文里偶尔也可能出现（「他需要」和「我需要」只差一个字），
# 得凑够两个才判，不然会误杀正常输出
_THINK_SOFT = ("我需要", "等等，", "让我再想", "从上下文来看", "好吧，我",
               "内容：", "可以。", "不行，", "要求说", "注意格式")

from .prompts import (
    FIELD_TASKS, WORLD_MAX_CHARS, build_context_debug, build_field_prompt,
    build_messages, build_system_prompt, clean_generated, clip,
    ensure_original_kept, input_density, message_segments,
)
from . import covers as cover_store
from . import memory as memory_store
from . import cards
from .stories import (
    apply_to, delete_story, list_stories, load_story, new_story, save_story,
    update_from, fill_names, STORY_FIELDS,
    set_cover, undo_cover, cover_prompt_from,
    cover_list, pick_cover, forget_cover,
)
from .snapshots import (
    SNAP_DIR, list_snapshots, load_snapshot, reason_of, snapshot,
)

# 回滚"设定"快照时保持原样的键：这些是聊出来的进度，不是设定。
# 其余键（人设、世界、规则、开局、cast、lore……）照快照还原。
RUNTIME_KEYS = (
    "messages", "turn", "summary", "context", "status",
    "facts", "updated_at",
)

# 角色卡是混的：名字、身份、音色、语气是用户在设定面板里填的，state 和
# history 是模型一路写下来的。整个键排掉等于回滚对角色卡完全失效，整个键
# 照搬又会把聊出来的进展抹回去，所以按名字合并这两类字段。
CHAR_RUNTIME = ("state", "history")
CHAR_EMPTY = {"state": "", "history": []}


def _merge_characters(saved_chars, current_chars):
    """设定快照还原人设，不碰聊出来的 state/history。

    先按名字找对应项；名字对不上（用户改了名、或者表被整个换过）就按位置
    认——设定快照会把角色表恢复成拍快照那一版，同一位置就是同一个角色。
    只按名字找的话，改个名就把一路聊出来的进展丢了。
    """
    cur = [c for c in (current_chars or []) if isinstance(c, dict)]
    by_name = {c.get("name"): c for c in cur if c.get("name")}
    out = []
    for i, c in enumerate(saved_chars or []):
        if not isinstance(c, dict):
            continue
        old = by_name.get(c.get("name"))
        if old is None and i < len(cur):
            old = cur[i]
        old = old or {}
        merged = dict(c)
        for k in CHAR_RUNTIME:
            merged[k] = old[k] if k in old else c.get(k, CHAR_EMPTY[k])
        out.append(merged)
    return out
from .storage import (
    DEFAULT_TITLE, TEXT_FIELDS, StaleSession, get_session_lock, list_sessions,
    load_session, new_session, release_busy, save_session, session_path,
    try_acquire_busy, is_busy, request_stop, stop_requested, clear_stop,
)

load_settings()

def _str(data, key, limit=0):
    """取一个去空白的字符串入参。

    直接 (data.get(k) or "").strip() 遇到数字会抛 AttributeError，
    而 Flask 没有错误处理器时会返回 HTML 错误页，前端读不到 error 字段。
    类型不对当空处理，由各路由自己的必填判断去报 400。
    """
    val = data.get(key) if isinstance(data, dict) else None
    text = val.strip() if isinstance(val, str) else ""
    return text[:limit] if limit else text

def _clean_lore(entries, keep_turn=True):
    """面板 / 导入 / 接口来的世界书条目统一成一种形状。

    order（优先级，大的先拿预算，-99～99）和 depth（注入位置，0 = 最前，
    N = 倒数第 N 条消息前，0～20）是后加的；老数据没有这两个字段时按 0 处理。
    数字写成乱码就退回默认值，不让一条坏输入把整份设定打成 500。
    """
    if not isinstance(entries, list):
        return []
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        content = str(e.get("content") or "").strip()
        if not content:
            continue

        def num(name, lo, hi):
            try:
                n = int(e.get(name, 0) or 0)
            except (TypeError, ValueError):
                n = 0
            return max(lo, min(hi, n))

        item = {"keys": str(e.get("keys") or "").replace("，", ",").strip()[:120],
                "content": content[:2000],
                "order": num("order", -99, 99),
                "depth": num("depth", 0, 20)}
        if keep_turn and "turn" in e:
            try:
                item["turn"] = int(e.get("turn") or 0)
            except (TypeError, ValueError):
                pass
        out.append(item)
        if len(out) >= 40:
            break
    return out

# 外部导入的设定文本上限。正常一整套设定远小于这些数；再长就是角色卡里
# 上百万字的 system_prompt 折进 world 那种，会把上下文窗口整个吞掉。
ROLE_IMPORT_MAX = 8000
OPENING_IMPORT_MAX = 8000

def _cap_text(text, limit, label=""):
    """导入时按上限截断，末尾留标记：静默丢掉整段设定比报错更难发现。"""
    return clip(str(text or ""), limit, "…（%s超出上限，已截断）" % (label or "内容"))

def _cap_import_texts(draft):
    """导入草稿里的长文本按上限截断，免得一份设定把提示词撑爆。"""
    if isinstance(draft, dict):
        if isinstance(draft.get("world"), str):
            draft["world"] = _cap_text(draft["world"], WORLD_MAX_CHARS, "世界背景")
        if isinstance(draft.get("opening"), str):
            draft["opening"] = _cap_text(draft["opening"], OPENING_IMPORT_MAX, "开场白")
    return draft

def _clean_characters(items, cap=0, role_limit=0):
    """角色表统一成字符串字段：外部导入的数组/数字不能让打开会话永久 500。

    导入入口额外传 role_limit 限长；用户自己在面板 / 会话里写的人设不截，
    注入时仍由档位 role_chars 管。空名字先剔掉，归一化时本来也会丢。
    """
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:24]
        if not name:
            continue
        role = str(item.get("role") or "").strip()
        history = item.get("history")
        out.append({
            "name": name,
            "role": (clip(role, role_limit, "…（角色设定超出上限，已截断）")
                     if role_limit else role),
            "state": str(item.get("state") or "").strip()[:2000],
            "voice": str(item.get("voice") or "").strip()[:40],
            "style": str(item.get("style") or "").strip()[:60],
            "talkativeness": talkativeness_of(item.get("talkativeness")),
            "history": ([h for h in history if isinstance(h, str)]
                        if isinstance(history, list) else [])[-CHARACTER_HISTORY_KEEP:],
        })
    return out[:cap] if cap else out

# ============================== 入口守卫 ==============================
# 本机应用没有登录，一个跨站 <form method=post> 就能替用户改写设置、
# 反复建备份把历史包挤出保留份数。写请求只接受本机来源。
_SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))
_LOCAL_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))

def _same_origin(origin):
    """来源和这次请求的目标是同一个地址，就算同源。

    只认回环地址是不够的：手机从 192.168.x.x 打开页面，浏览器发 POST 时
    Origin 就是那个局域网地址本身，那是自己，不是跨站。真正要拦的是
    别的站点伪造的请求——它们的 Origin 永远是别人的域名。
    """
    try:
        src = (urlsplit(origin).hostname or "").lower()
        dst = (urlsplit("//" + (request.host or "")).hostname or "").lower()
    except ValueError:
        return False
    if not src:
        return False
    return src == dst or src in _LOCAL_HOSTS

@app.before_request
def _reject_cross_site():
    if request.method in _SAFE_METHODS:
        return None
    # 靠 Content-Type 判，不靠 Origin/Referer。跨站 <form> 本来就不发 Origin，
    # 再加一行 <meta name="referrer" content="no-referrer"> 就两个头都没了。
    # 而表单只能发 safelisted 的三种类型，发不出 application/json；
    # 真要发 JSON 就得过预检，而预检过不了。
    ctype = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    # 封面和角色卡上传走 multipart。跨站表单也能发 multipart，所以要求一个
    # 自定义头：自定义头会触发预检，而预检过不了。
    if ctype == "multipart/form-data" and (request.headers.get("X-Cover-Upload")
                                            or request.headers.get("X-Card-Upload")):
        ctype = "application/json"
    if ctype != "application/json":
        return jsonify({"error": "拒绝非 JSON 写请求"}), 403
    # 有来源头的话再校一层，作为纵深
    origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if origin and not _same_origin(origin):
        return jsonify({"error": "拒绝跨站请求"}), 403
    return None

@app.after_request
def _settings_persist_guard(resp):
    """设置没写进磁盘，就别让界面绿着。

    以前 persist_settings 失败只在日志里留一句，前端照样弹「已保存」，
    下次打开还是旧值。这里把那次失败的响应改成 500，让现有的错误提示接手。
    标记读一次就清掉，不会连累别的请求。
    """
    # 先确认这是能承载错误的响应，再碰标记。原来是先读先清、后判断，
    # 前端冷启动并发发的 GET 会在判断前把标记读走，那次失败的写请求照样 200。
    if request.method not in ("POST", "PUT", "PATCH") or not resp.is_json:
        return resp
    err = persist_error()
    if not err:
        return resp
    clear_persist_error()
    if 200 <= resp.status_code < 300:
        # after_request 必须回一个 Response，不能回元组——回元组 Flask
        # 会把整个响应处理砸成 TypeError，比原来那个静默失败还糟
        out = jsonify({"error": "设置没能写到磁盘：%s" % err})
        out.status_code = 500
        return out
    return resp

@app.after_request
def _security_headers(resp):
    # 不放 CSP：现有页面用了内联 style 和内联事件，上 CSP 会直接白屏。
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp

# ============================== 路由 ==============================
@app.get("/")
def index():
    return render_template("index.html")

@app.get("/favicon.ico")
def favicon():
    # 模板已声明 SVG 图标；这里接住浏览器/旧缓存对默认路径的请求，别让它 404。
    return redirect("/static/favicon.svg")

@app.get("/api/config")
def api_config():
    provider, model = current_target()
    conf = writing()
    return jsonify({
        "provider": provider,
        "version": VERSION,
        "model": model,
        "mode": mode_of(),
        "writing": conf,
        "max_context_tokens": conf["context_limit"],
        "keep_recent": conf["keep_recent"],
        "max_chat_attempts": MAX_CHAT_ATTEMPTS,
        "max_enhance_attempts": MAX_ENHANCE_ATTEMPTS,
        "reasoning_effort": reasoning_effort(),
        "reasoning_supported": reasoning_supported(),
        "reasoning_levels": REASONING_LEVELS,
        "tier": tier(),
        "tiers": TIERS,
        "tier_labels": TIER_LABELS,
        "tier_context": tier_context(),
        "tier_limits": tier_limits(),
        "tier_keep": tier_keep(),
        "creativity": creativity(),
        # 只给名字，描述留在后端：界面要的是下拉候选，不是提示词
        "style_presets": list(STYLE_PRESETS),
        "ratings": list(RATINGS),
        "creativities": CREATIVITY_LEVELS,
        "creativity_labels": CREATIVITY_LABELS,
        "creativity_temps": CREATIVITY_TEMP,
        # 币种符号由后端给：前端硬编码 'USD' ? '$' : '¥' 的话，加第三种币
        # 后端认得出、界面一律显示人民币符号
        "currency_sign": CURRENCY_SIGN,
        # 单价表拍成文本给设置界面的输入框；解析在 config.save_prices
        "prices": prices_text(),
        "prices_default": PRICES,
        "image": image_conf(),
        "memory": memory_conf(),
        "speech": speech_conf(),
        # 角色卡上的音色/风格下拉直接用这份，别让前端自己解析那张表
        "speech_voices": list(SPEECH_VOICES),
        "speech_styles": list(speech.styles_of(speech_conf()).keys()),
        # 我的身份库：设定面板和新建对话的「我扮演」下拉要用
        "personas": personas(),
    })

def _reclaim_context():
    """抬高上限之后，把装得下的会话从摘要里放回来。

    压缩不可逆，但原文消息一条没删，只是 compressed_upto 跳过了它们。
    从 basic(8000) 换到 advanced(32000) 时，当时按 6400 的线压掉的二十几条
    不会自己回来，用户看到的就是「换了模型数据不见了」。
    装不下的不动——那种还得靠摘要顶着。
    """
    limit = writing()["context_limit"]
    freed = 0
    for item in list_sessions():
        sid = item.get("id")
        if not sid:
            continue
        sess = load_session(sid)
        if not sess or not int(sess.get("compressed_upto") or 0):
            continue
        # 按「游标归零且没有摘要」的全量来量，装得下才放
        probe = dict(sess)
        probe["compressed_upto"] = 0
        probe["summary"] = ""
        # 量不出来就别动：宁可留着摘要，也不能因为一个异常把游标清了
        try:
            tk = total_tokens(probe)
        except Exception as exc:
            app.logger.warning("回收量算失败 %s：%s", sid, exc)
            continue
        if tk > limit * COMPRESS_AT:
            continue
        with get_session_lock(sid):
            cur = load_session(sid)
            if not cur or not int(cur.get("compressed_upto") or 0):
                continue
            cur["compressed_upto"] = 0
            cur["summary"] = ""
            save_session(cur)
            memory_store.forget(sid)
        metrics.note("context.reclaim", sid=sid, limit=limit)
        freed += 1
    return freed


@app.post("/api/writing")
def api_writing():
    data = request.get_json(silent=True) or {}
    conf = save_writing(data)
    if data.get("mode"):
        save_mode(data["mode"])
    if data.get("reasoning_effort"):
        save_reasoning(data["reasoning_effort"])
    if data.get("tier"):
        save_tier(data["tier"])
        _reclaim_context()
        # 换档会重写 context_limit / keep_recent / summary_chars。同一次请求里
        # 用户明确给过的值要压回去，不然「保存写作参数」里手调的字数白调。
        explicit = {k: data[k] for k in ("context_limit", "keep_recent", "summary_chars")
                    if k in data}
        if explicit:
            conf = save_writing(explicit)
    if data.get("creativity"):
        save_creativity(data["creativity"])
    if isinstance(data.get("prices"), str):
        # 界面整表提交，没出现在表里的模型算用户删掉了
        save_prices(data["prices"], replace=True)
    return jsonify({"writing": conf, "mode": mode_of(),
                    "reasoning_effort": reasoning_effort(), "tier": tier(),
                    "creativity": creativity(), "prices": prices_text()})

@app.post("/api/writing/reset")
def api_writing_reset():
    return jsonify({"writing": reset_settings(), "mode": mode_of(),
                    "reasoning_effort": reasoning_effort(), "tier": tier(),
                    "creativity": creativity()})


@app.post("/api/memory")
def api_memory():
    data = request.get_json(silent=True) or {}
    conf = save_memory(data)
    memory_store.reset_failure()
    return jsonify({"memory": conf})

@app.get("/api/personas")
def api_personas():
    """我的身份库列表。"""
    return jsonify({"personas": personas()})

@app.post("/api/personas")
def api_save_persona():
    """存一条身份（同名覆盖）。名字是主键，所以没有单独的改接口。"""
    data = request.get_json(silent=True) or {}
    try:
        saved = save_persona(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"personas": saved})

@app.delete("/api/personas/<path:name>")
def api_delete_persona(name):
    delete_persona(name)
    return jsonify({"personas": personas()})

@app.get("/api/search")
def api_search():
    """全文搜索：几千条消息直接扫 json 就够快，不需要索引。

    session_id 传了只搜那一局；对话页的搜索框就带着当前会话，
    跨会话找东西走 /api/search 不带 session_id。
    """
    query = (request.args.get("q") or "").strip()
    want = (request.args.get("session_id") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit") or 80), 200))
    except (TypeError, ValueError):
        limit = 80
    if len(query) < 2:
        return jsonify({"hits": [], "query": query})
    needle = query.lower()
    hits = []
    only = None
    if want:
        only = load_session(want)
        if not only:
            return jsonify({"hits": [], "query": query, "session_id": want})
        scope = [{"id": only.get("id") or want, "title": only.get("title") or "未命名对话"}]
    else:
        scope = list_sessions()
    for item in scope:
        sess = only or load_session(item["id"])
        if not sess:
            continue
        for index, msg in enumerate(sess.get("messages") or []):
            bits = [msg.get("content") or "", msg.get("narrator") or ""]
            for line in msg.get("lines") or []:
                bits.append((line.get("text") or ""))
            for text in bits:
                if not text or needle not in text.lower():
                    continue
                at = text.lower().index(needle)
                start = max(0, at - 40)
                snippet = text[start:start + 160].replace(chr(10), " ")
                hits.append({
                    "session_id": item["id"],
                    "title": item["title"],
                    "index": index,
                    "role": msg.get("role") or "",
                    "speaker": msg.get("speaker") or "",
                    "snippet": ("…" if start else "") + snippet,
                    "total": len(sess.get("messages") or []),
                })
                break
            if len(hits) >= limit:
                break
        if len(hits) >= limit:
            break
    return jsonify({"hits": hits, "query": query, "truncated": len(hits) >= limit})

@app.get("/api/models")
def api_models():
    """各提供方及其模型；Ollama 掉线不影响云端模型的选择。"""
    provider, model = current_target()
    providers = []
    error = ""
    for pid in provider_ids():
        info = provider_public(pid)
        if info["kind"] != "ollama" and not provider_usable(pid):
            continue      # 还没配置的云端不进入选择列表
        if info["kind"] == "ollama":
            try:
                # 只报 Ollama 真有的模型。以前会把当前选中的模型名硬插进来，
                # 于是一个根本不存在的名字也能显示在本地列表里，选中就 404。
                info["models"] = list_local_models()
            except (requests.exceptions.RequestException, ValueError) as exc:
                error = "无法从 Ollama 获取本地模型：%s" % exc
        providers.append(info)
    return jsonify({
        "current": {"provider": provider, "model": model},
        "providers": providers,
        "error": error,
    })

@app.post("/api/model")
def api_set_model():
    data = request.get_json(silent=True) or {}
    provider = data.get("provider") or DEFAULT_PROVIDER
    if not provider_usable(provider):
        return jsonify({"error": "先在「云端模型」里配好 %s 的接口地址和 API Key"
                                 % provider_public(provider)["label"]}), 400
    try:
        provider, model = set_current_model(provider, data.get("model"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"provider": provider, "model": model})

@app.get("/api/providers")
def api_providers():
    return jsonify([provider_public(pid) for pid in provider_ids()])

@app.post("/api/providers/<pid>")
def api_save_provider(pid):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(save_provider(pid, data))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

@app.delete("/api/providers/<pid>")
def api_delete_provider(pid):
    try:
        return jsonify({"providers": delete_provider(pid), "items": provider_ids()})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

@app.get("/api/sessions")
def api_list_sessions():
    return jsonify(list_sessions())

def seed_opening(sess):
    """把设定里的开场白变成第一条消息；已经聊过就不动。"""
    chars = ensure_characters(sess)
    # 开场白里的 {主角} 换成真名；存的还是占位符，改名不用重写
    # 主角是用户扮演的角色，不是角色表第一位
    text = fill_names((sess.get("opening") or "").strip(),
                      (sess.get("user_name") or "").strip())
    if sess.get("messages") or not text:
        return
    use_rp = mode_for(sess) == "rp"
    turn = parse_turn(text, (chars[0]["name"] if chars else "") if use_rp else "",
                      [c["name"] for c in chars] if use_rp else None)
    if not (turn["line"] or turn["narrator"]):
        return
    if use_rp:
        msg = {"role": "assistant", "content": turn["line"], "speaker": turn["speaker"]}
        if turn["narrator"]:
            msg["narrator"] = turn["narrator"]
    else:
        msg = {"role": "assistant", "content": "", "narrator": turn["narrator"]}
    sess["messages"] = [msg]

def _rename_all(sess, mapping, removed=()):
    """改了角色名 / 删了角色，状态块里记着旧名的地方一起换掉或清掉。

    只改名字不动别的：不换的话模型看到“在场：甲”而角色表写着“顾辞”，
    当成两个人。删掉的人必须从名单里去掉；改名后两边撞名时以在场为准。
    """
    gone = {str(n or "").strip() for n in (removed or ())} - set(mapping)
    if not mapping and not gone:
        return
    st = sess.get("status") or {}
    for key in ("present", "away"):
        names = st.get(key)
        if not isinstance(names, list):
            continue
        out = []
        for n in names:
            raw = str(n or "").strip()
            nm = str(mapping.get(raw, raw) or "").strip()
            if nm and nm not in gone and nm not in out:
                out.append(nm)
        st[key] = out
    # 改名可能让两栏撞到同一个名字：同一个人不能同时在两栏里
    if isinstance(st.get("present"), list) and isinstance(st.get("away"), list):
        on = {str(n).strip() for n in st["present"]}
        st["away"] = [n for n in st["away"] if str(n).strip() not in on]
    for key in ("location", "time", "relations", "goal"):
        v = st.get(key)
        if isinstance(v, str) and v:
            for old, new in mapping.items():
                v = v.replace(old, new)
            st[key] = v
    items = st.get("items")
    if isinstance(items, dict):
        if gone:
            items = {k: v for k, v in items.items()
                     if str(k).strip() not in gone}
        for old, new in mapping.items():
            if old in items and new not in items:
                items[new] = items.pop(old)
        st["items"] = items
    sess["status"] = st
    # 标题里写了旧名也跟着换，但只换自动生成的那种
    title = sess.get("title") or ""
    if title:
        for old, new in mapping.items():
            title = title.replace(old, new)
        sess["title"] = title

def _renames(old_chars, new_chars):
    """按位置对比新旧角色表，找出被改掉的名字。

    只有两边角色数相同才按位置认改名；长度变了说明是增删——把删掉的人
    的名字替换成下一个人，会把他人的状态、关系和标题写成别人的。
    """
    old = [c for c in (old_chars or []) if isinstance(c, dict)]
    new = [c for c in (new_chars or []) if isinstance(c, dict)]
    if len(old) != len(new):
        return {}
    m = {}
    for a, b in zip(old, new, strict=True):
        an = str(a.get("name") or "").strip()
        bn = str(b.get("name") or "").strip()
        if an and bn and an != bn:
            m[an] = bn
    return m

def _bind_story(sess, story):
    """让会话记住自己从哪份设定来。有现成设定就只记 id，不回写内容。

    在对话里改设定改的是这一局，故事模板只有「故事」视图里那条 PUT 才能改。
    以前这里每次都 update_from + save_story，于是改对话等于改模板，
    下一局开出来也带着被污染的设定。只有一局全新的空对话才顺手建一份模板。
    """
    if story:
        sess["story_id"] = story["id"]
        return story
    story = new_story(sess.get("title") or DEFAULT_TITLE)
    update_from(story, sess)
    save_story(story)
    sess["story_id"] = story["id"]
    return story

@app.post("/api/sessions")
def api_create_session():
    data = request.get_json(silent=True) or {}
    auto_opening = bool(data.get("auto_opening"))
    story = load_story(data.get("story_id") or "")
    sess = new_session((data.get("title") or DEFAULT_TITLE).strip() or DEFAULT_TITLE,
                       mode_for({"mode": data.get("mode")}))
    if story:
        apply_to(sess, story)
        sess["mode"] = mode_for({"mode": data.get("mode")})
    for key in TEXT_FIELDS:
        if isinstance(data.get(key), str):
            sess[key] = data[key]
    if isinstance(data.get("lore"), list):
        sess["lore"] = _clean_lore(data["lore"])
    if isinstance(data.get("characters"), list):
        sess["characters"] = _clean_characters(
            data["characters"], cap=writing()["max_characters"])
    # 角色表可以是空的（用户没配就是没配），不能当它一定有人
    chars = ensure_characters(sess)
    sess["ai_name"] = chars[0]["name"] if chars else ""
    sess["ai_role"] = chars[0]["role"] if chars else ""
    _bind_story(sess, story)
    if auto_opening:
        # 这一局的开场白等前端调 /api/sessions/<sid>/opening 现写。
        # 先把故事里那句清掉：不清的话，之后一次 PUT 会再 seed_opening 把它塞回来。
        sess["opening"] = ""
    else:
        seed_opening(sess)
    save_session(sess)
    sess["context_tokens"] = context_tokens(sess)
    sess["context"] = context_info(sess)
    return jsonify(sess)

@app.get("/api/stories")
def api_stories():
    """故事列表；顺带带上每个故事开过几个对话。"""
    items = list_stories()
    counts = {}
    for s in list_sessions():
        key = s.get("story_id") or ""
        if key:
            counts[key] = counts.get(key, 0) + 1
    for item in items:
        item["runs"] = counts.get(item["id"], 0)
    return jsonify(items)

@app.get("/api/stories/<story_sid>")
def api_get_story(story_sid):
    """故事的完整设定，用来在设定弹窗里单独编辑它（不牵扯任何一局对话）。"""
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    return jsonify(story)

STORY_EXPORT_KIND = "daimian-story"

def _safe_download_name(title, default="story"):
    """导出文件名：去掉 Windows 上不允许的字符，空了就用默认名。"""
    name = "".join(ch for ch in str(title or "")
                   if ch.strip() and ch not in '\\/:*?"<>|')
    return name.strip()[:80] or default

def _json_attachment(payload, filename):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    resp = app.response_class(text, mimetype="application/json")
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''%s" % url_quote(filename))
    return resp

@app.post("/api/stories/import")
def api_import_story():
    """把导出的故事 JSON 装成一份新故事，不动现有故事。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("kind") != STORY_EXPORT_KIND:
        return jsonify({"error": "这不是导出的故事文件"}), 400
    if data.get("version") not in (None, 1):
        return jsonify({"error": "故事文件版本不支持"}), 400
    if "characters" in data and not isinstance(data.get("characters"), list):
        return jsonify({"error": "故事文件里的角色表格式不对"}), 400
    if "lore" in data and not isinstance(data.get("lore"), list):
        return jsonify({"error": "故事文件里的世界书格式不对"}), 400
    draft = {key: data[key] for key in STORY_FIELDS
             if isinstance(data.get(key), str)}
    _cap_import_texts(draft)
    draft["characters"] = _clean_characters(data.get("characters"),
                                            role_limit=ROLE_IMPORT_MAX)
    draft["lore"] = _clean_lore(data.get("lore"), keep_turn=False)
    story = new_story("导入的故事")
    update_from(story, draft)
    save_story(story)
    return jsonify(story), 201

@app.post("/api/stories/import-card")
def api_import_card():
    """导入 SillyTavern 角色卡（PNG / JSON），建成一份故事设定。"""
    file = request.files.get("file")
    if file is None:
        return jsonify({"error": "没收到角色卡文件"}), 400
    raw = file.read()
    if not raw:
        return jsonify({"error": "角色卡文件是空的"}), 400
    try:
        card = cards.parse_card(raw, file.filename or "")
        draft = cards.card_to_story(card)
    except cards.CardError as exc:
        return jsonify({"error": str(exc)}), 400
    draft["lore"] = _clean_lore(draft.get("lore"), keep_turn=False)
    _cap_import_texts(draft)
    draft["characters"] = _clean_characters(draft.get("characters"),
                                            role_limit=ROLE_IMPORT_MAX)
    story = new_story(draft.get("title") or DEFAULT_TITLE)
    update_from(story, draft)
    save_story(story)
    return jsonify(story), 201

@app.get("/api/stories/<story_sid>/export.json")
def api_export_story(story_sid):
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    payload = {"kind": STORY_EXPORT_KIND, "version": 1}
    for key in STORY_FIELDS:
        payload[key] = story.get(key) or ""
    payload["characters"] = story.get("characters") or []
    payload["lore"] = story.get("lore") or []
    # 同一份文件也是 SillyTavern V2 角色卡：本应用按 kind 读完整故事，
    # SillyTavern 按 spec/data 读第一个角色。
    payload.update(cards.story_to_card(story))
    name = _safe_download_name(story.get("title"), "story") + ".json"
    return _json_attachment(payload, name)

@app.post("/api/stories")
def api_create_story():
    data = request.get_json(silent=True) or {}
    story = new_story(_str(data, "title") or DEFAULT_TITLE)
    save_story(story)
    return jsonify(story), 201

@app.put("/api/stories/<story_sid>")
def api_update_story(story_sid):
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    data = request.get_json(silent=True) or {}
    if isinstance(data.get("lore"), list):
        data["lore"] = _clean_lore(data["lore"], keep_turn=False)
    if "characters" in data:
        data["characters"] = _clean_characters(data.get("characters"))
    update_from(story, data)
    save_story(story)
    return jsonify(story)

@app.delete("/api/stories/<story_sid>")
def api_delete_story(story_sid):
    return jsonify({"ok": delete_story(story_sid)})

# ============================== 备份 ==============================
def _markdown_meta(sess, chars):
    meta = []
    if sess.get("user_name"):
        meta.append("我 = %s" % sess["user_name"])
    if chars:
        meta.append("角色 = %s" % "、".join(c.get("name") or "?" for c in chars))
    if sess.get("turn"):
        meta.append("%s 轮" % sess["turn"])
    if meta:
        return ["*%s*" % " · ".join(meta), ""]
    return []


def _markdown_characters(chars):
    lines = ["## 角色", ""]
    for c in chars:
        head = "- **%s**" % (c.get("name") or "?")
        if c.get("scene"):
            head += "（%s）" % c["scene"]
        lines.append(head)
        if c.get("role"):
            lines.append("  %s" % c["role"].replace("\n", " ").strip())
        if c.get("state"):
            lines.append("  状态：%s" % c["state"])
    lines.append("")
    return lines


def _markdown_messages(sess):
    lines = []
    for m in sess.get("messages") or []:
        content = (m.get("content") or "").strip()
        narrator = (m.get("narrator") or "").strip()
        if m.get("role") == "user":
            who = sess.get("user_name") or "我"
            lines += ["> **%s**" % who, ">", "> " + content.replace("\n", "\n> "), ""]
            continue
        if narrator:
            lines += ["*%s*" % narrator, ""]
        segs = message_segments(m)
        if segs:
            # 一轮多角色：content 只有第一段，导出要把每个人的话都写出来
            for who, text in segs:
                lines += (["**%s**：%s" % (who, text), ""] if who
                          else [text, ""])
        elif content:
            who = (m.get("speaker") or "").strip()
            if who:
                lines += ["**%s**：%s" % (who, content), ""]
            else:
                lines += [content, ""]
        if m.get("partial"):
            lines += ["> （这条是停止后保留的草稿）", ""]
    return lines


def _markdown_status(status):
    lines = ["## 结尾时的状态", ""]
    for key, label in (("location", "场景"), ("time", "时间"),
                       ("present", "在场"), ("away", "离场"),
                       ("goal", "目标"), ("items", "物品"), ("relations", "关系")):
        value = status.get(key)
        if not value:
            continue
        if isinstance(value, list):
            value = "、".join(str(v) for v in value)
        lines.append("- %s：%s" % (label, value))
    lines.append("")
    return lines


def _markdown_facts(facts):
    lines = ["## 事实账本", ""]
    for f in facts:
        text = f.get("fact") if isinstance(f, dict) else str(f)
        if text:
            lines.append("- %s" % text)
    lines.append("")
    return lines


def session_to_markdown(sess):
    """把一局对话排成可读的 Markdown：状态块当引用，账本当附录。

    这是给人的版本，不是给程序还原用的——备份 zip 那份才是。
    """
    lines = ["# %s" % (sess.get("title") or "未命名故事"), ""]
    chars = sess.get("characters") or []
    meta = _markdown_meta(sess, chars)
    if meta:
        lines += meta

    if chars:
        lines += _markdown_characters(chars)

    if sess.get("world"):
        lines += ["## 背景", "", sess["world"].strip(), ""]

    lines += ["## 正文", ""]
    lines += _markdown_messages(sess)

    status = sess.get("status") or {}
    if status:
        lines += _markdown_status(status)

    facts = sess.get("facts") or []
    if facts:
        lines += _markdown_facts(facts)

    if sess.get("summary"):
        lines += ["## 前情提要", "", sess["summary"].strip(), ""]
    return "\n".join(lines).rstrip() + "\n"

@app.get("/api/sessions/<sid>/export.md")
def api_export_markdown(sid):
    sess = load_session(sid)
    if not sess:
        return jsonify({"error": "会话不存在"}), 404
    ensure_characters(sess)   # 老存档里的坏角色字段先归一化，别让导出 500
    text = session_to_markdown(sess)
    name = _safe_download_name(sess.get("title"), "story")
    # mimetype 只给类型：charset 由 Flask 自己补，写在这里会变成两个
    resp = app.response_class(text, mimetype="text/markdown")
    resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''%s.md" % url_quote(name)
    return resp

@app.get("/api/backups")
def api_backups():
    return jsonify({"items": backup.listing(), "conf": backup_conf(),
                    "dir": backup.BACKUP_DIR})

@app.post("/api/backups")
def api_backup_create():
    try:
        result = backup.create("manual")
    except OSError as exc:
        return jsonify({"error": "备份失败：%s" % exc}), 500
    return jsonify({"item": result, "items": backup.listing()})

@app.get("/api/backups/<name>")
def api_backup_download(name):
    full = backup.path_of(name)
    if not full:
        return jsonify({"error": "备份不存在"}), 404
    return send_file(full, as_attachment=True, download_name=name)

@app.post("/api/backups/<name>/restore")
def api_backup_restore(name):
    # 还原是把整个数据目录覆写一遍。要是这时候有会话正在生成，它结束时会在
    # 收尾里把自己那份写回去，刚还原的内容就被盖掉一半（反过来也一样）。
    # 其它写接口都拦了 is_busy，唯独这个全库覆写的没拦。
    _busy = [s.get("title") or s.get("id") for s in list_sessions()
             if is_busy(s.get("id"))]
    if _busy:
        return jsonify({"error": "有会话正在生成，等它跑完再还原：%s"
                                 % "、".join(_busy[:3])}), 409
    # 包里某一项读到一半坏掉时，restore 里那层只挡住了开包阶段。不接住的话
    # 500 走 Flask 默认 HTML 错误页，前端读不到 error 字段，界面上就是"没反应"。
    try:
        result = backup.restore(name)
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        return jsonify({"error": "这份备份有一个文件读不出来：%s" % exc}), 500
    if not result:
        return jsonify({"error": "备份不存在或已损坏"}), 404
    # 配置在启动时读进内存的，还原了 settings.json 得重新读一次才生效
    load_settings()
    return jsonify({"result": result, "items": backup.listing()})

@app.delete("/api/backups/<name>")
def api_backup_delete(name):
    if not backup.delete(name):
        return jsonify({"error": "备份不存在"}), 404
    return jsonify({"items": backup.listing()})

@app.put("/api/backup-config")
def api_backup_config():
    data = request.get_json(silent=True) or {}
    return jsonify(save_backup_conf(data))

@app.get("/api/image-config")
def api_image_config():
    """生图用的 ComfyUI 地址。url 留空时 covers 那边会回退到环境变量。"""
    return jsonify({"conf": image_conf(), "version": VERSION})


@app.put("/api/image-config")
def api_image_config_save():
    return jsonify(save_image_conf(request.get_json(silent=True) or {}))


@app.get("/api/image-workflow")
def api_image_workflow():
    """导出当前的 ComfyUI 工作流，下载成 json。"""
    try:
        wf = cover_store.workflow_text()
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return Response(
        json.dumps(wf, ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": 'attachment; filename="workflow.json"'})


@app.get("/api/prefs/<block>")
def api_prefs_export(block):
    """设置里那几张文本表也能导成 json 带走。"""
    if block == "prices":
        data = {name: {"in": n[0], "out": n[1], "cache": n[2], "currency": n[3]}
                for name, n in prices().items()}
    elif block in ("voices", "styles"):
        # 两张表都是「名字=文本」的格式，存法一样
        data = speech.parse_options(speech_conf().get(block))
    else:
        return jsonify({"error": "没有这块配置"}), 404
    return Response(
        json.dumps(data, ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": 'attachment; filename="%s.json"' % block})


@app.post("/api/prefs/<block>")
def api_prefs_import(block):
    """导入同上面的 json。形式对不上就直接说哪一条。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "要一个非空的 json 对象"}), 400

    if block == "prices":
        rows = {}
        for name, val in data.items():
            key = str(name).strip().lower()
            if not key:
                continue
            if isinstance(val, dict):
                row = [val.get("in"), val.get("out")]
                if val.get("cache") is not None:
                    row.append(val.get("cache"))
                if val.get("currency"):
                    row.append(val.get("currency"))
            elif isinstance(val, (list, tuple)):
                row = list(val)
            else:
                return jsonify({"error": "%s 的价目要写成对象或数组" % name}), 400
            rows[key] = row
        kept = save_prices(rows)
        if not kept:
            return jsonify({"error": "一条都没认出来，检查模型名和数字"}), 400
        return jsonify({"ok": True, "count": len(kept)})

    if block in ("voices", "styles"):
        lines = []
        for key, val in data.items():
            key = str(key).strip()
            val = str(val).strip()
            if not key or not val:
                return jsonify({"error": "名字和值都不能空"}), 400
            if block == "voices":
                if val.lower() not in SPEECH_VOICES:
                    return jsonify({"error": "%s 的音色 %s 不在内置列表里" % (key, val)}), 400
                val = val.lower()
            lines.append("%s=%s" % (key, val))
        save_speech_conf({block: "\n".join(lines)})
        speech.reset()
        return jsonify({"ok": True, "count": len(lines)})

    return jsonify({"error": "没有这块配置"}), 404


@app.post("/api/image-workflow")
def api_image_workflow_save():
    """导入工作流。先校验再落盘，旧的会留一份 .bak。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请传一个 ComfyUI 的 API 格式 json"}), 400
    try:
        wf = cover_store.save_workflow(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": "写不进去：%s" % exc}), 500
    return jsonify({"ok": True, "nodes": len(wf)})


@app.get("/api/speech-config")
def api_speech_config():
    conf = speech_conf()
    # 先把结论告诉前端：解释器有没有、模型在不在，省得点朗读才看到报错
    why = ""
    try:
        python = speech._find_python(conf)
    except speech.SpeechError as exc:
        python, why = "", str(exc)
    if not why:
        model = speech.model_path(conf)
        if not os.path.isfile(model):
            why = "模型文件不存在：%s" % model
    return jsonify({"conf": conf, "ready": not why, "why": why, "python": python})


@app.put("/api/speech-config")
def api_speech_config_save():
    conf = save_speech_conf(request.get_json(silent=True) or {})
    # 模型或解释器换过就要重起服务，否则还是拿旧的那个念
    speech.reset()
    return jsonify(conf)


@app.post("/api/speech")
def api_speech():
    """把一段文字念成 wav 直接吐回去，不落盘。"""
    data = request.get_json(silent=True) or {}
    # 每次请求独立：role 按音色表换成 voice，其余字段直接盖到这一次调用上
    overrides = {k: data.get(k) for k in ("voice", "style", "temperature", "seed") if data.get(k)}
    try:
        audio = speech.speak(data.get("text") or "", role=data.get("role") or "", **overrides)
    except speech.SpeechError as exc:
        return jsonify({"error": str(exc)}), 400
    return Response(audio, mimetype="audio/wav")

@app.get("/api/sessions/<sid>/snapshots")
def api_snapshots(sid):
    if not load_session(sid):
        return jsonify({"error": "会话不存在"}), 404
    return jsonify(list_snapshots(sid))

@app.post("/api/sessions/<sid>/snapshots/<name>/restore")
def api_restore_snapshot(sid, name):
    current = load_session(sid)
    if not current:
        return jsonify({"error": "会话不存在"}), 404
    # 原来读的是 current.get("busy")，而这个键从来没有人写进去，
    # 这个防护一直是空的。真实状态在存储层的内存集合里。
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再回滚"}), 409
    saved = load_snapshot(sid, name)
    if not saved:
        return jsonify({"error": "快照不存在"}), 404
    snapshot(current, "restore")     # 回滚前先留一份，回滚本身也能再回滚
    # 改设定前拍的那张，只该把设定还原回去。整份覆盖等于把拍快照之后
    # 聊的每一轮都吃掉，界面上还只说"已回滚"，事后根本发现不了。
    if reason_of(name) == "settings":
        for key in RUNTIME_KEYS:
            if key in current:
                saved[key] = current[key]
            else:
                saved.pop(key, None)
        # 角色卡单独合并：设定照快照，运行态留现在的
        saved["characters"] = _merge_characters(saved.get("characters"),
                                               current.get("characters"))
    saved["id"] = sid
    try:
        save_session(saved, expect=current.get("updated_at"))
    except StaleSession:
        return jsonify({"error": "这个对话在别处更新过，已重新读取",
                        "conflict": True}), 409
    # 快照可能把 compressed_upto 退回去了：记忆索引里还有被删消息的明文
    memory_store.forget(sid)
    return jsonify(load_session(sid))

@app.get("/api/sessions/<sid>")
def api_get_session(sid):
    sess = load_session(sid)
    if not sess:
        return jsonify({"error": "会话不存在"}), 404
    # 老存档 / 坏导入可能留着数组类型的角色字段，先归一化再统计 token，
    # 否则一打开就永久 500
    ensure_characters(sess)
    sess["context_tokens"] = context_tokens(sess)
    sess["context"] = context_info(sess)
    if sess.get("story_id"):
        sess["story"] = load_story(sess["story_id"])
    sess["status"] = sess.get("status") or {}
    # 不落盘，现取内存。界面刷新后看到最后一条是用户消息时，
    # 靠这个字段分辨是"后端还在写"还是"真没答上"。
    sess["busy"] = is_busy(sid)
    return jsonify(sess)

@app.get("/covers/thumbs/<name>")
def api_cover_thumb(name):
    """列表里那张 48px 小图。不存在就 404，前端回退到原图。"""
    if not cover_store.is_thumb(name):
        abort(404)
    return send_from_directory(cover_store.THUMBS_DIR, name, max_age=86400)

@app.get("/covers/<name>")
def api_cover_file(name):
    """封面图本体。只读、只认 covers 目录里的文件名。"""
    if not cover_store.exists(name):
        return jsonify({"error": "没有这张图"}), 404
    return send_from_directory(cover_store.COVERS_DIR, name, max_age=86400)

@app.post("/api/stories/<story_sid>/cover")
def api_story_cover_upload(story_sid):
    """手动上传一张封面。"""
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    f = request.files.get("file")
    if not f or not getattr(f, "filename", ""):
        return jsonify({"error": "没选图"}), 400
    try:
        name = cover_store.save_upload(f)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError:
        return jsonify({"error": "存不下这张图"}), 500
    cover_store.make_thumb(name)
    set_cover(story, name)
    save_story(story)
    return jsonify({"cover": name, "url": cover_store.url_of(name),
                    "thumb": cover_store.url_thumb(name),
                    "cover_prompt": story.get("cover_prompt") or ""})

@app.post("/api/stories/<story_sid>/cover/gen")
def api_story_cover_gen(story_sid):
    """用 ComfyUI 生一张封面。提示词要么用传进来的，要么用故事自己的设定拼。"""
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    data = request.get_json(silent=True) or {}
    prompt = _str(data, "prompt", 2000)
    if not prompt:
        prompt = cover_prompt_from(story)
    if not prompt:
        return jsonify({"error": "这份设定还不够写提示词，先填一下世界观或手写一句"}), 400
    negative = _str(data, "negative", 600)
    # 不在这里等。一张图四十多秒，请求卡着不放、超时又不好定，
    # 改成交给后台线程，这里只回一个任务状态。
    job = cover_store.start_job(story_sid, prompt, negative=negative)
    if job and job.get("state") == "running" and job.get("started", 0) < time.time() - 1:
        # 已经有一个在跑：不重复发，直接把它报回去
        pass
    return jsonify({"job": job, "cover_prompt": prompt}), 202

@app.get("/api/stories/<story_sid>/cover/job")
def api_story_cover_job(story_sid):
    """查一次生图进度。前端每两秒问一下。"""
    job = cover_store.job_of(story_sid)
    if not job:
        return jsonify({"job": None})
    return jsonify({
        "job": job,
        "timeout": cover_store.gen_timeout(),
        "elapsed": round(time.time() - float(job.get("started") or time.time()), 1),
    })

@app.get("/api/stories/<story_sid>/cover/list")
def api_story_cover_list(story_sid):
    """封面管理列表：当前这张在最前，后面是历史。"""
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    return jsonify({"items": cover_list(story)})

@app.post("/api/stories/<story_sid>/cover/pick")
def api_story_cover_pick(story_sid):
    """把历史里的某张拿回来当封面。"""
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    data = request.get_json(silent=True) or {}
    name = _str(data, "name", 200)
    if not name:
        return jsonify({"error": "没指定哪张"}), 400
    if not pick_cover(story, name):
        return jsonify({"error": "这张图不在了"}), 404
    save_story(story)
    return jsonify({"cover": story.get("cover") or "",
                    "url": cover_store.url_of(story.get("cover") or ""),
                    "thumb": cover_store.url_thumb(story.get("cover") or ""),
                    "cover_prompt": story.get("cover_prompt") or "",
                    "items": cover_list(story),
                    "left": len(story.get("cover_history") or [])})

@app.post("/api/stories/<story_sid>/cover/drop")
def api_story_cover_drop(story_sid):
    """彻底删掉一张（连图带记录）。"""
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    data = request.get_json(silent=True) or {}
    name = _str(data, "name", 200)
    if not name:
        return jsonify({"error": "没指定哪张"}), 400
    forget_cover(story, name)
    save_story(story)
    return jsonify({"cover": story.get("cover") or "",
                    "thumb": cover_store.url_thumb(story.get("cover") or ""),
                    "items": cover_list(story),
                    "left": len(story.get("cover_history") or [])})

@app.post("/api/stories/<story_sid>/cover/undo")
def api_story_cover_undo(story_sid):
    story = load_story(story_sid)
    if not story:
        return jsonify({"error": "故事不存在"}), 404
    undo_cover(story)
    save_story(story)
    name = story.get("cover") or ""
    return jsonify({"cover": name, "url": cover_store.url_of(name),
                    "cover_prompt": story.get("cover_prompt") or "",
                    "left": len(story.get("cover_history") or [])})

@app.post("/api/sessions/import")
def api_import_session():
    """把导出出去的会话 JSON 装回来。既与导出对称，也是换机器时的底。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "不是一份会话文件"}), 400
    msgs = data.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return jsonify({"error": "这份文件里没有对话记录"}), 400
    if len(msgs) > 20000:
        return jsonify({"error": "对话太长，导入不了"}), 400

    clean = []
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        item = {"role": m["role"]}
        for key in ("content", "narrator", "speaker"):
            if isinstance(m.get(key), str):
                item[key] = m[key]
        if isinstance(m.get("lines"), list):
            item["lines"] = [{"speaker": str(x.get("speaker") or ""),
                              "text": str(x.get("text") or "")}
                             for x in m["lines"] if isinstance(x, dict)]
        if isinstance(m.get("turn"), int):
            item["turn"] = m["turn"]
        clean.append(item)
    if not clean:
        return jsonify({"error": "这份文件里没有可用的消息"}), 400

    sess = new_session(title=(str(data.get("title") or "导入的对话"))[:40] + "（导入）")
    for key in TEXT_FIELDS:
        if isinstance(data.get(key), str):
            sess[key] = data[key]
    _cap_import_texts(sess)
    if data.get("mode") in MODES:
        sess["mode"] = data["mode"]
    if isinstance(data.get("characters"), list):
        sess["characters"] = _clean_characters(data["characters"],
                                               role_limit=ROLE_IMPORT_MAX)
    if isinstance(data.get("status"), dict):
        sess["status"] = data["status"]
    if isinstance(data.get("facts"), list):
        sess["facts"] = [f for f in data["facts"] if isinstance(f, dict)][:200]
    if isinstance(data.get("lore"), list):
        sess["lore"] = _clean_lore(data["lore"])
    if isinstance(data.get("summary"), str):
        sess["summary"] = data["summary"]
    # 上面这些字段都会进 system prompt，快照跟着重算，否则面板显示的还是旧的
    _refresh_context_debug(sess)
    sess["messages"] = clean
    sess["turn"] = len([m for m in clean if m["role"] == "assistant"])
    save_session(sess)
    return jsonify({"id": sess["id"], "title": sess["title"],
                    "messages": len(clean), "characters": len(sess.get("characters") or [])})

@app.put("/api/sessions/<sid>")
def api_update_session(sid):
    data = request.get_json(silent=True) or {}
    expect = data.get("updated_at")
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        # 别的标签页已经写过了就不能整份覆盖，否则对面刚聊的内容无声消失
        if expect is not None and sess.get("updated_at") is not None:
            try:
                if abs(float(sess["updated_at"]) - float(expect)) > 1e-6:
                    metrics.note("session.stale", sid=sid, expected=expect,
                                 actual=sess["updated_at"], path="update_session")
                    return jsonify({"error": "这个对话在别处更新过，请重新打开再改",
                                    "conflict": True}), 409
            except (TypeError, ValueError):
                pass
        snapshot(sess, "settings")     # 改设定前留底，改坏了能退回来
        for key in TEXT_FIELDS:
            if isinstance(data.get(key), str):
                sess[key] = data[key]
        if sess.get("title") in ("", DEFAULT_TITLE, "新对话") and sess.get("ai_name"):
            sess["title"] = "与%s的故事" % sess["ai_name"]
        if data.get("mode") in MODES:
            sess["mode"] = data["mode"]
        if isinstance(data.get("lore"), list):
            sess["lore"] = _clean_lore(data["lore"])
        wanted = data.get("status")
        if isinstance(wanted, dict):
            # 模型判断不准时，用户手动纠正在场名单：只认这几个字段
            patch = {}
            for key in ("present", "away"):
                names = wanted.get(key)
                if isinstance(names, list):
                    patch[key] = [str(n).strip()[:24] for n in names if str(n).strip()]
            for key in ("location", "time", "relations", "items", "goal"):
                if isinstance(wanted.get(key), str) and wanted[key].strip():
                    patch[key] = wanted[key].strip()[:160]
            if patch:
                sess["status"] = merge_status(sess.get("status"), patch)
        custom_chars = isinstance(data.get("characters"), list)
        _old_chars = [dict(c) for c in (sess.get("characters") or []) if isinstance(c, dict)]
        if custom_chars:
            # 用户手工编辑/删除/新增的角色表优先，随后由 ensure_characters 归一化
            # 音色、语气和话痨值是用户在这张卡上选的，模型不碰
            sess["characters"] = _clean_characters(
                data["characters"], cap=writing()["max_characters"])
        chars = ensure_characters(sess)
        if custom_chars:
            # 角色表是唯一来源：第一个角色就是「AI 角色」，兼容旧字段。
            # 空表也要能存：用户把人全删了就是不想有人
            sess["ai_name"] = chars[0]["name"] if chars else ""
            sess["ai_role"] = chars[0]["role"] if chars else ""
            old_names = {str(c.get("name") or "").strip() for c in _old_chars}
            new_names = {str(c.get("name") or "").strip() for c in chars}
            _rename_all(sess, _renames(_old_chars, chars), old_names - new_names)
            if chars and sess.get("title") in ("", DEFAULT_TITLE, "新对话"):
                sess["title"] = "与%s的故事" % chars[0]["name"]
        elif len(chars) <= 1:
            # 设定面板里填的名字/人设就是那个角色的。
            # 一个都没有但填了名字：那是用户自己写的，建一个。
            # 名字也没填：就是不想有人，不要凭空造
            name = (sess.get("ai_name") or "").strip()
            role = (sess.get("ai_role") or "").strip()
            if not chars:
                if name:
                    chars = [{"name": name[:24], "role": role,
                              "state": "", "history": []}]
                    sess["characters"] = chars
            else:
                if name:
                    chars[0]["name"] = name[:24]
                if role:
                    chars[0]["role"] = role
        seed_opening(sess)
        save_session(sess)
        sess["context_tokens"] = context_tokens(sess)
        sess["context"] = context_info(sess)
        return jsonify(sess)

def _state_snapshot(sess):
    """当下这一眼看得到的现场：场景格 + 每个人的状态一句。

    存得很小（几百字节），但没它就无法回滚：场景和状态都是在旧值上叠加的，
    只删消息的话它们会停在被撤销那一轮的样子，模型就以为那件事还发生着。
    """
    states = {}
    names = []
    for c in sess.get("characters") or []:
        if isinstance(c, dict) and (c.get("name") or "").strip():
            states[c["name"]] = c.get("state") or ""
            names.append(c["name"])
    st = sess.get("status")
    # 名单也要存：这一轮自动建的新角色，重发时得跟着退回去。
    # 只存状态文字的话，人不满意重发，那张卡会赖在角色表里。
    return {"status": dict(st) if isinstance(st, dict) else {},
            "states": states, "names": names}

def _restore_snapshot(sess, snap):
    """把现场恢复成快照里的样子；没快照就清空，宁可空着也不能留错的。"""
    snap = snap if isinstance(snap, dict) else {}
    st = snap.get("status")
    sess["status"] = dict(st) if isinstance(st, dict) else {}
    # 那一轮新加的角色退掉。老快照没存 names，就不动名单——
    # 没有名单时宁可留着，也不能把人物全删了
    names = snap.get("names")
    if isinstance(names, list):
        keep = {str(n) for n in names}
        sess["characters"] = [c for c in sess.get("characters") or []
                              if isinstance(c, dict) and (c.get("name") or "") in keep]
    states = snap.get("states") if isinstance(snap.get("states"), dict) else {}
    for c in sess.get("characters") or []:
        if isinstance(c, dict):
            c["state"] = states.get(c.get("name") or "", "")

def _rewind_to(sess, index):
    """把会话退回到 index 之前，轮次和账本一起退。

    只删消息不退轮次是个隐蔽的污染源：重写几次之后 turn 会飘到几十，
    而上下文里只剩几轮内容。模型看到的账本写着「第 28 轮：xxx」，
    实际它手上的历史只有八轮，时间感就散了；锚定和快照的频率也跟着错。
    """
    msgs = sess.get("messages") or []
    mark = 0
    for m in reversed(msgs[:index]):
        if isinstance(m.get("turn"), int):
            mark = m["turn"]
            break
    sess["messages"] = msgs[:index]
    sess["turn"] = mark
    # 游标把剩下的消息也盖住了就退回去，保证重写点前面还留着一截原文：
    # 只剩摘要的话，模型接不上刚才的语气和细节
    _cur = int(sess.get("compressed_upto") or 0)
    _buff = writing()["keep_recent"]
    if _cur > index - _buff:
        sess["compressed_upto"] = max(0, index - _buff)
    # 摘要是被删那批消息压出来的：游标退回去之后，它们会重新进上下文，
    # 而旧摘要里还记着已经撤销的情节。原文都在 messages 里，
    # 直接清掉让后台按剩下的内容重算——不清的话模型会接着一段作废剧情往下写。
    if sess.get("summary"):
        sess["summary"] = ""
        sess["compressed_upto"] = 0
    facts = sess.get("facts")
    if isinstance(facts, list):
        # 账本的 turn 记在 advance_turn 之前，比消息的 turn 小 1，所以用严格小于。
        # 不能给 mark 保底成 1：退到开头时 mark=0，那保底会把第一轮
        # （已经被撤销）的事实全留下来，模型就以为那件事还在。
        sess["facts"] = [f for f in facts
                         if isinstance(f, dict) and int(f.get("turn") or 0) < mark]
    lore = sess.get("lore")
    if isinstance(lore, list):
        # 老存档里的词条没有 turn，不能当成 0 一起删掉
        sess["lore"] = [e for e in lore
                        if not isinstance(e, dict) or "turn" not in e
                        or int(e.get("turn") or 0) < mark]
    # 场景和角色状态回到剩下那一轮的现场。
    # 被删掉的第一条如果是回复，它身上就带着「这条产生之前」的现场——
    # 那正是要退回的地方。重发最后一条时剩下的全是用户消息，没有 snap，
    # 只往剩下的里面找就永远找不到，角色表也跟着退不回去。
    snap = None
    if index < len(msgs) and isinstance(msgs[index].get("snap"), dict):
        snap = msgs[index]["snap"]
    if snap is None:
        for m in reversed(sess.get("messages") or []):
            if isinstance(m.get("snap"), dict):
                snap = m["snap"]
                break
    _restore_snapshot(sess, snap)
    return sess

def _prev_snapshot(msgs, index):
    """index 之前的最近一份现场快照；没有就返回 None。"""
    for old in reversed(msgs[:index]):
        if isinstance(old, dict) and isinstance(old.get("snap"), dict):
            return old["snap"]
    return None

SWIPE_FIELDS = ("content", "narrator", "speaker", "lines", "reasoning")

def _swipe_variant(msg):
    """一条候选只保存正文相关的字段；状态、轮次、账本不属于候选。"""
    out = {}
    for key in SWIPE_FIELDS:
        if key not in msg:
            continue
        val = msg.get(key)
        if key == "lines" and isinstance(val, list):
            out[key] = [dict(x) for x in val if isinstance(x, dict)]
        else:
            out[key] = val
    return out

def _swipe_variants(msg):
    """把当前可见正文和已有 swipes 整理成完整的候选列表。"""
    existing = msg.get("swipes")
    if isinstance(existing, list) and existing:
        cur = int(msg.get("swipe") or 0)
        out = []
        for i, variant in enumerate(existing):
            if not isinstance(variant, dict):
                continue
            out.append(_swipe_variant(msg) if i == cur else _swipe_variant(variant))
        if out:
            return out
    return [_swipe_variant(msg)]

def _apply_swipe(msg, variant):
    for key in SWIPE_FIELDS:
        msg.pop(key, None)
    for key in SWIPE_FIELDS:
        if key in variant:
            val = variant[key]
            msg[key] = [dict(x) for x in val if isinstance(x, dict)] if (
                key == "lines" and isinstance(val, list)) else val

def _refresh_context_debug(sess):
    """重算「上下文」面板里那份 system prompt 快照。

    改了会进提示词的数据（事实账本、角色、状态、设定）之后必须调：
    那份快照是上一轮生成时算的，不重算的话面板会一直显示旧内容，
    看着像删不掉。真正发给模型的是每次现算的，不受这份快照影响。
    """
    try:
        debug = build_context_debug(sess)
    except Exception:
        return
    ctx = sess.get("context")
    if not isinstance(ctx, dict):
        ctx = sess["context"] = {}
    ctx["debug"] = debug


@app.post("/api/sessions/<sid>/facts")
def api_edit_facts(sid):
    """手动增删事实账本。

    模型自己记的和手填的落在同一本账里，只是手填的挂 manual 标记。
    删除按「轮次 + 原文」定位而不是下标：模型随时会往里记新条目，
    下标在两次渲染之间会漂。
    """
    data = request.get_json(silent=True) or {}
    action = _str(data, "action")
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        book = sess.get("facts")
        if not isinstance(book, list):
            book = sess["facts"] = []
        if action == "add":
            text = _str(data, "fact").strip()[:120]
            if not text:
                return jsonify({"error": "写一句要记住的事"}), 400
            book.append({"turn": int(sess.get("turn") or 0), "fact": text,
                         "subject": _str(data, "subject").strip()[:12] or "手动",
                         "state": "active", "manual": True})
            # 上限规则只有一份，在 characters._trim_book 里：
            # 自动记账 40 条滚动，手填留到 200 条
            _trim_book(book)
        elif action == "delete":
            turn = data.get("turn")
            text = _str(data, "fact")
            for i, f in enumerate(book):
                if (isinstance(f, dict) and f.get("turn") == turn
                        and (f.get("fact") or "") == text):
                    del book[i]
                    break
        else:
            return jsonify({"error": "动作不对"}), 400
        _refresh_context_debug(sess)
        save_session(sess)
        return jsonify({"facts": book})

@app.post("/api/sessions/<sid>/lore/promote")
def api_promote_lore(sid):
    """把这一局攒的词条存进故事模板。

    只在你点的时候发生，不会自动回写。只增不改：模板里已有同名 keys 的跳过。
    """
    data = request.get_json(silent=True) or {}
    keys = _str(data, "keys")
    everything = bool(data.get("all"))
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        story = load_story(sess.get("story_id") or "")
        if not story:
            return jsonify({"error": "这一局没有关联的故事模板"}), 404
        pool = [e for e in (sess.get("lore") or []) if isinstance(e, dict)]
        raw = data.get("entries")
        if isinstance(raw, list):
            # 面板传过来的草稿优先：用户可能改了还没点保存
            picked = [e for e in raw
                      if isinstance(e, dict) and str(e.get("keys") or "").strip()]
        elif everything:
            picked = pool
        else:
            picked = [e for e in pool if (e.get("keys") or "").strip() == keys]
        if not picked:
            return jsonify({"error": "没找到要存的词条"}), 404
        cards = story.get("lore")
        if not isinstance(cards, list):
            cards = story["lore"] = []
        known = {(c.get("keys") or "").strip().lower()
                 for c in cards if isinstance(c, dict)}
        added = 0
        for e in _clean_lore(picked, keep_turn=False):
            k = (e.get("keys") or "").strip()
            if not k or k.lower() in known:
                continue
            cards.append(e)
            known.add(k.lower())
            added += 1
        if added:
            save_story(story)
        return jsonify({"ok": True, "added": added, "story_lore": cards})

@app.post("/api/sessions/<sid>/rewind")
def api_rewind(sid):
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再重写"}), 409

    """删掉 index 起的消息，用来重写。ponytail: 前情提要不动，压缩是单向的。"""
    data = request.get_json(silent=True) or {}
    try:
        index = int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "索引不合法"}), 400
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        msgs = sess.get("messages") or []
        if index < 0 or index > len(msgs):
            return jsonify({"error": "索引超出范围"}), 400
        _rewind_to(sess, index)
        save_session(sess)
        memory_store.forget(sid)
        sess["context_tokens"] = context_tokens(sess)
        sess["context"] = context_info(sess)
        return jsonify(sess)

@app.post("/api/sessions/<sid>/branch")
def api_branch(sid):
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再分叉"}), 409

    """把会话在 index 处截断后复制成新的一局，原对话不受影响。"""
    data = request.get_json(silent=True) or {}
    try:
        index = int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "索引不合法"}), 400
    src = load_session(sid)
    if not src:
        return jsonify({"error": "会话不存在"}), 404
    msgs = src.get("messages") or []
    if index < 0 or index > len(msgs):
        return jsonify({"error": "索引超出范围"}), 400

    now = time.time()
    cloned = json.loads(json.dumps(src))
    cloned["id"] = uuid.uuid4().hex[:12]
    cloned["title"] = ((src.get("title") or DEFAULT_TITLE) + "（分支）")[:40]
    # 深拷贝会把「此刻」的状态和账本一起带过去，分叉点之后的事就成了剧透。
    # 和「从这里重写」共用同一套回滚，免得两处规则漂移
    _rewind_to(cloned, index + 1)
    cloned["created_at"] = now
    cloned["updated_at"] = now
    save_session(cloned)
    memory_store.forget(cloned["id"])
    cloned["context_tokens"] = context_tokens(cloned)
    cloned["context"] = context_info(cloned)
    return jsonify(cloned)

@app.post("/api/sessions/<sid>/swipe")
def api_swipe_select(sid):
    """切换一条 AI 回复的候选正文。状态栏和账本不跟着换，换一段文字而已。"""
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再切候选"}), 409
    data = request.get_json(silent=True) or {}
    try:
        index = int(data.get("index"))
        to = int(data.get("to"))
    except (TypeError, ValueError):
        return jsonify({"error": "索引不合法"}), 400
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        msgs = sess.get("messages") or []
        if index < 0 or index >= len(msgs):
            return jsonify({"error": "索引超出范围"}), 400
        msg = msgs[index]
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            return jsonify({"error": "只有 AI 回复才有候选"}), 400
        variants = msg.get("swipes")
        if not isinstance(variants, list) or len(variants) < 2:
            return jsonify({"error": "这条回复还没有候选"}), 400
        if to < 0 or to >= len(variants) or not isinstance(variants[to], dict):
            return jsonify({"error": "候选序号不合法"}), 400
        _apply_swipe(msg, variants[to])
        msg["swipe"] = to
        save_session(sess)
        if index < int(sess.get("compressed_upto") or 0):
            # 这条回复在已压缩那段里：旧候选的明文还留在记忆索引里
            memory_store.forget(sid)
        sess["context_tokens"] = context_tokens(sess)
        sess["context"] = context_info(sess)
        return jsonify(sess)

@app.post("/api/sessions/<sid>/commit_partial")
def api_commit_partial(sid):
    """把用户中途停下来的半段内容当正式回复存下。

    停止时后端那一轮已经被掐断，不会自己写盘，所以这里补一条；
    之后用户接着写，上下文里就有这段。
    """
    data = request.get_json(silent=True) or {}
    content = _str(data, "content")
    if not content:
        return jsonify({"error": "没有内容可存"}), 400
    speaker = _str(data, "speaker")
    # 整段进锁：读-改-写分开做的话，这里添的草稿会和
    # /api/chat 提交的完整回复互相覆盖。
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        # 赛跑：用户点停止的同时后端也可能把完整回复写进去了。
        # 已经有一条 assistant 把这段包含进去了就不再重复存，否则一轮会变成两条。
        msgs = sess.setdefault("messages", [])
        last = msgs[-1] if msgs else None
        if last and last.get("role") == "assistant":
            existing = (last.get("content") or "").strip()
            if existing and (existing.startswith(content) or content.startswith(existing)):
                out = dict(sess)
                out["context_tokens"] = context_tokens(sess)
                out["context"] = context_info(sess)
                return jsonify(out)
        msg = {"role": "assistant", "content": content, "partial": True}
        if speaker:
            msg["speaker"] = speaker
        msg["turn"] = sess.get("turn") or 0
        msgs.append(msg)
        try:
            save_session(sess, expect=data.get("updated_at"))
        except StaleSession as exc:
            metrics.note("session.stale", sid=sid, expected=exc.expected, actual=exc.actual, path="commit_partial")
            return jsonify({"error": "这个对话在别处更新过，已重新读取",
                            "conflict": True}), 409
        out = dict(sess)
        out["context_tokens"] = context_tokens(sess)
        out["context"] = context_info(sess)
        return jsonify(out)

@app.put("/api/sessions/<sid>/message")
def api_edit_message(sid):
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再改"}), 409

    """就地改一条消息的文本。"""
    data = request.get_json(silent=True) or {}
    text = _str(data, "content")
    try:
        index = int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "索引不合法"}), 400
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        msgs = sess.get("messages") or []
        if index < 0 or index >= len(msgs):
            return jsonify({"error": "索引超出范围"}), 400
        msg = msgs[index]
        if msg.get("role") != "user":
            # 只让用户改自己说过的话；改 AI 的台词既不自然，也会让状态对不上
            return jsonify({"error": "只能修改自己发的消息"}), 400
        changed = text != (msg.get("content") or "")
        if changed:
            msg["content"] = text
            msg["edited"] = True    # 界面上留个记号：后面的回复是对着旧话写的
        save_session(sess)
        if changed and index < int(sess.get("compressed_upto") or 0):
            # 改的是已压缩那段里的话：旧文本还在记忆索引里，清掉重建
            memory_store.forget(sid)
        sess["context_tokens"] = context_tokens(sess)
        sess["context"] = context_info(sess)
        return jsonify(sess)

@app.delete("/api/sessions/<sid>")
def api_delete_session(sid):
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再删"}), 409

    path = session_path(sid)
    if path and os.path.isfile(path):
        with get_session_lock(sid):
            try:
                os.remove(path)
            except OSError:
                pass
    # 快照跟着会话走，不然这些孤儿目录会一直留在盘上，
    # 还会进每一个备份包里。
    shutil.rmtree(os.path.join(SNAP_DIR, sid), ignore_errors=True)
    memory_store.forget(sid)
    return jsonify({"ok": True})

@app.post("/api/sessions/<sid>/clear")
def api_clear_session(sid):
    if is_busy(sid):
        return jsonify({"error": "这一轮还在生成，等它写完再清空"}), 409

    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        sess["messages"] = []
        sess["summary"] = ""
        sess.pop("compress", None)  # 清空对话后压缩统计也归零
        # 游标必须一起归零：它还指着旧消息的下标，之后拼上下文会从那个位置
        # 开始算，清空后的头 N 条新消息静默不进上下文，压缩也永远返回"不用压"
        sess["compressed_upto"] = 0
        save_session(sess)
    memory_store.forget(sid)
    return jsonify({"ok": True, "context_tokens": context_tokens(sess),
                    "context": context_info(sess)})

@app.post("/api/sessions/<sid>/character-pick")
def api_character_pick(sid):
    """角色满了以后用户的选择：drop 传名字就踢掉那个人换新的，传空就不要新角色。"""
    data = request.get_json(silent=True) or {}
    drop = _str(data, "drop")
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return jsonify({"error": "会话不存在"}), 404
        pending = sess.get("pending_character") or {}
        name = (pending.get("name") or "").strip()
        if not name:
            return jsonify({"error": "没有待定角色"}), 400
        if drop:
            sess["characters"] = [c for c in (sess.get("characters") or [])
                                  if (c.get("name") or "") != drop]
            sess.pop("pending_character", None)
            upsert_character(sess, pending)
        else:
            sess.pop("pending_character", None)
        save_session(sess)
        chars = ensure_characters(sess)
    return jsonify({"ok": True, "characters": chars,
                    "dropped": drop or "", "added": name if drop else ""})

@app.post("/api/sessions/<sid>/compress")
def api_compress_session(sid):
    if not try_acquire_busy(sid):
        return jsonify({"error": "该会话正在生成或压缩中，请稍候"}), 409
    try:
        ok = compress_session(sid, force=True)
        sess = load_session(sid)
    finally:
        release_busy(sid)
    if ok:
        memory_store.warm_async(sid)
    return jsonify({
        "ok": ok,
        "summary": (sess or {}).get("summary", ""),
        "message_count": len((sess or {}).get("messages") or []),
        "context_tokens": context_tokens(sess) if sess else 0,
        "context": context_info(sess),
    })

def _enhance_state(characters, name):
    ai_state = ""
    for c in characters:
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name") or "").strip()
        if name and cname != name:
            continue
        ai_state = str(c.get("state") or "").strip()
        if ai_state:
            break
    return ai_state


def _enhance_validate(is_name, min_len, parsed):
    def validate(text):
        body = strip_thinking(text or "").strip()
        if is_name:
            body = body.strip('"“”「」『』').splitlines()[0].strip() if body else ""
            # 模型常写成「名字：林晚」，前缀不是名字本身
            body = re.sub(r"^(?:名字|姓名|角色名|名字是|姓名是)\s*[：:]\s*", "", body)
            body = body.strip('"“”「」『』').strip()[:8]
        if len(body) < min_len:
            return "内容太短（%d 字）" % len(body)
        if not is_name and (any(m in body for m in _THINK_HARD)
                            or sum(1 for m in _THINK_SOFT if m in body) >= 2):
            return "写了分析过程，只要正文"
        parsed["text"] = body
        return None
    return validate


def _enhance_payload(field, name, text, parsed, user_role, world, characters):
    is_name = field in ("user_name", "ai_name")
    if not is_name:
        text = clean_generated(text)
    if not text:
        return None
    if not is_name:
        # 原文硬保护：用户写的那句必须还在
        keep = user_role if field == "user_role" else world if field == "world" else ""
        if field == "character" and name:
            keep = next((str(c.get("role") or "") for c in characters
                         if str(c.get("name") or "").strip() == name), "")
        if keep:
            text = ensure_original_kept(keep, text)
    cast_names = []
    if field in ("world", "opening"):
        # 名单行是给代码看的，剥掉再存正文
        text, cast_names = split_cast_line(text)
    payload = {"field": field, "name": name, "text": text,
               "attempts": parsed.get("attempts", 1)}
    if field == "cast":
        # 名单直接解析成结构，前端拿去并入角色表
        payload["cast"] = parse_cast(text)
    elif cast_names:
        payload["cast"] = [{"name": n, "role": ""} for n in cast_names]
    if field == "lore_batch":
        payload["lore"] = parse_lore_batch(text)
    return payload


def _enhance_generate(prompt, parsed, validate, field, name, user_role,
                      world, characters):
    for ev in completion_events(
        [{"role": "user", "content": prompt}],
        # 设定整理要贴着用户原话走，温度压住发散
        base_temp=0.45,
        max_attempts=MAX_ENHANCE_ATTEMPTS,
        # 800 装不下「思考 + 正文」：推理模型的思考先花掉预算，正文就空了。
        # 最长一类是世界观 866 字，正文约 1000 token，留够思考的余量
        extra={"max_tokens": 8000},
        validate=validate,
        with_reasoning=True,
        # deepseek 不认 none，传了等于没传，推理关不掉，只能压低档位：
        # 思考短一点，剩下的预算才够写正文
        reasoning="low",
    ):
        if ev["type"] == "final":
            parsed["attempts"] = ev["attempts"]
            break
        if ev["type"] == "error":
            yield sse({
                "type": "error",
                "message": ev["message"] + "。这一项可以单独重试。",
                "raw": ev.get("raw") or "",
            })
            return
        yield sse(ev)

    text = parsed.get("text") or ""
    payload = _enhance_payload(field, name, text, parsed, user_role, world, characters)
    if payload is None:
        yield sse({"type": "error", "message": "这一项没生成出内容，请重试。"})
        return
    yield sse({
        "type": "result",
        "field": field,
        "name": name,
        "attempts": parsed.get("attempts", 1),
        "data": payload,
    })


@app.post("/api/enhance")
def api_enhance():
    """一次只生成一个字段：输出短、失败只重试这一项。"""
    data = request.get_json(silent=True) or {}
    field = _str(data, "field")
    name = _str(data, "name")

    user_role = _str(data, "user_role")
    ai_role = _str(data, "ai_role")
    world = _str(data, "world")
    rules = _str(data, "rules")
    user_name = _str(data, "user_name")
    ai_name = _str(data, "ai_name")
    characters = data.get("characters")
    if not isinstance(characters, list):
        characters = []
    opening = _str(data, "opening")
    lore = data.get("lore")
    if not isinstance(lore, list):
        lore = []
    mode = _str(data, "mode")

    if field == "ai_role":      # 老前端调用的名字，统一成 character
        field = "character"
        name = name or ai_name
    if field not in FIELD_TASKS and field != "character":
        return jsonify({"error": "未知的生成项"}), 400
    if field in ("user_role", "world", "opening", "lore") and not (
            user_role or ai_role or world or characters or lore or rules):
        return jsonify({"error": "先写一点初始想法，比如身份或场景"}), 400

    # 当前这个角色已经推进到的状态也要一并给模型看
    ai_state = _enhance_state(characters, name)

    prompt = build_field_prompt(
        field, name=name, user_name=user_name, ai_name=ai_name, user_role=user_role,
        ai_role=ai_role, world=world, rules=rules, characters=characters,
        opening=opening, lore=lore, mode=mode, ai_state=ai_state,
    )

    is_name = field in ("user_name", "ai_name")
    min_len = 1 if is_name else (3 if field in ("cast", "lore_batch") else 40)
    parsed = {}
    validate = _enhance_validate(is_name, min_len, parsed)
    return Response(
        _enhance_generate(prompt, parsed, validate, field, name, user_role,
                          world, characters),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@app.post("/api/sessions/<sid>/opening")
def api_opening(sid):
    if not try_acquire_busy(sid):
        return jsonify({"error": "该会话正在生成中，请稍候"}), 409

    sess = load_session(sid)
    if not sess:
        release_busy(sid)
        return jsonify({"error": "会话不存在"}), 404
    if sess.get("messages"):
        release_busy(sid)
        return jsonify({"error": "当前对话已有内容，请先「清空」再重新生成开场"}), 400

    use_rp = mode_for(sess) == "rp"
    chars = ensure_characters(sess)
    first_speaker = next_speaker(sess)
    ask = ("请写出这场角色扮演的开场：先来一小段旁白，再让在场角色各自说一句。"
           ) if use_rp else (
           "请写出这段故事的开场：用旁白口吻交代场景与气氛，"
           "让在场角色自然出现并做出反应，200~300 字。")
    messages = [
        {"role": "system", "content": build_system_prompt(sess, first_speaker)},
        {"role": "user", "content": ask},
    ]

    def generate():
        try:
            yield sse({"type": "speaker", "name": first_speaker})
            reasoning = []
            text, attempts_used = yield from _stream_model(
                messages, first_speaker, 0.9, MAX_OPENING_ATTEMPTS, use_rp,
                sid=sid, reasoning_sink=reasoning)
            if not text:
                return

            turn = parse_turn(text, first_speaker, [c["name"] for c in chars] if use_rp else None)
            body = turn["line"] if use_rp else turn["narrator"]
            if not body:
                yield sse({"type": "error", "message": "开场没有可用内容，请重试。"})
                return

            with get_session_lock(sid):
                s2 = load_session(sid)
                if s2 and not s2.get("messages"):
                    s2["messages"] = []       # 先清空，_commit_turn 往里塞第一条
                    _commit_turn(s2, turn, use_rp, reasoning="".join(reasoning))
                    s2["opening"] = body
                    save_session(s2)
                    sess["messages"] = s2["messages"]
                    sess["opening"] = turn["line"]
                    sess["characters"] = s2.get("characters")
                    sess["turn"] = s2.get("turn")

            yield sse({
                "type": "done",
                "attempts": attempts_used,
                "context_tokens": context_tokens(sess),
                "context": context_info(sess),
                "message_count": len(sess.get("messages") or []),
                "turn": turn,
                "characters": ensure_characters(sess),
            })
        finally:
            release_busy(sid)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

# 思考过程只在界面上折叠显示，不进上下文。太长的存下来只会让会话文件膨胀。
REASONING_MAX_CHARS = 6000

def _stream_model(messages, speaker, temperature, max_attempts, use_rp,
                  min_chars=None, sid=None, sink=None, reasoning_sink=None):
    """把 completion_events 包成 SSE 事件流；成功时返回 (正文, 尝试次数)。

    用 yield from 的返回值传结果，调用方不用再写一遍同样的循环。
    sink 给了就把增量顺手收进去：用户中途点停止时，那半截得留着，
    不能因为没走到 final 就整段丢掉。
    reasoning_sink 同理，用来把最后一次成功尝试的思考文本交回调用方。
    """
    def _stopped():
        return bool(sid) and stop_requested(sid)

    for ev in completion_events(
        messages, base_temp=temperature, max_attempts=max_attempts,
        min_chars=min_chars or MIN_CHAT_CHARS,
        validate=lambda t: None if (not use_rp or "【" in t)
        else "缺少【旁白】/【角色名】格式",
        should_stop=_stopped,
    ):
        if ev["type"] == "stopped":
            # 用户喊停：不是错误，也不是完成。把 None 交回去，调用方按
            # "还有半截"处理——sink 里留着已经吐出来的那部分
            return None, 0
        if ev["type"] == "retry":
            # 上一次尝试吐出来的半截得扔掉：那是同一个位置的重写，
            # 和这一次接起来就是一大段重复。sink 只该装最后一次尝试，
            # 不然用户喊停时 store 下来的"半截"能有两三遍同样的话
            if sink is not None:
                del sink[:]
        if ev["type"] == "delta":
            metrics.first_token(sid)   # 用户感知的等待到此结束；带上 sid，并发时别记错人
            if sink is not None and ev.get("content"):
                sink.append(ev["content"])
        if ev["type"] == "final":
            # 服务端报多少就记多少；报不出来就是空字典，面板显示—
            metrics.record(ev.get("usage") or {}, current_target()[1], sid=sid)
            if reasoning_sink is not None:
                reasoning_sink[:] = [ev.get("reasoning") or ""]
            return ev["text"], ev["attempts"]
        if ev["type"] == "error":
            yield sse({"type": "error", "message": ev["message"] + "。请稍后手动重试。"})
            return None, 0
        yield sse(ev)
    yield sse({"type": "error", "message": "生成失败，请稍后手动重试。"})
    return None, 0

def _join_text(prev, extra):
    """续写的拼接：模型常把上一句的末尾重复一遍再往下写，能对上就切掉。"""
    if not extra:
        return prev
    if not prev:
        return extra
    for n in (6, 4, 2, 1):
        head = extra[:n]
        if head and prev.endswith(head):
            extra = extra[n:]
            break
    return prev + extra

def _save_partial(sid, content, speaker="", use_rp=False, cast=None):
    """把用户喊停时已经吐出来的半截当成正式消息存下。

    和 /commit_partial 走同一套规则：已经有一条把它包含进去了就不再添，
    否则同一轮会变成两条。存下来的这条带 partial 标记，界面上可以接着写。

    半截也要过一遍 parse_turn：不然整段（连旁白带台词）会被当成同一个人
    说的话渲染出来，看着像角色在念旁白。
    """
    text = (content or "").strip()
    if not text:
        return None
    with get_session_lock(sid):
        sess = load_session(sid)
        if not sess:
            return None
        msgs = sess.setdefault("messages", [])
        if not isinstance(msgs, list):
            msgs = sess["messages"] = []
        last = msgs[-1] if msgs else None
        if last and last.get("role") == "assistant":
            existing = (last.get("content") or "").strip()
            if existing and (existing.startswith(text) or text.startswith(existing)):
                return sess
        msg = {"role": "assistant", "content": text, "partial": True,
               "turn": sess.get("turn") or 0}
        turn = parse_turn(text, speaker, cast if use_rp else None) if text else None
        # 解析得出结构就用解析结果，和 _commit_turn 存成一样的形状：
        # 原文里带着 【旁白】 这种标记，续写时会被当成上文喂回模型
        if turn and (turn.get("line") or turn.get("narrator") or (turn.get("lines") or [])):
            msg["content"] = turn.get("line") or ""
            if turn.get("narrator"):
                msg["narrator"] = turn["narrator"]
            if turn.get("lines"):
                msg["lines"] = turn["lines"]
            if turn.get("speaker"):
                msg["speaker"] = turn["speaker"]
        if speaker and not msg.get("speaker"):
            msg["speaker"] = speaker
        msgs.append(msg)
        try:
            save_session(sess)
        except Exception as exc:
            app.logger.exception("存半截内容失败：%s", exc)
            return None
        return sess


def _adopt_listed_characters(sess):
    """把在场 / 离场名单里没建过卡的名字补成空卡，同步和后台路径共用。

    模型常把新人物只写进名单、不给【新角色】标签，光等标签永远等不到。
    必须排在 refresh_states 后面：present 就是它写的；放前面读到的还是旧名单。
    """
    me, _ai = role_labels(sess)
    st = sess.get("status") or {}
    known = {(c.get("name") or "").strip() for c in ensure_characters(sess)}
    for raw in list(st.get("present") or []) + list(st.get("away") or []):
        nm = str(raw or "").strip()
        if nm == me or nm in known or not looks_like_name(nm):
            continue
        known.add(nm)
        upsert_character(sess, {"name": nm})

def _commit_turn(s2, turn, use_rp, resume=False, defer_states=False, reasoning=""):
    """一轮生成之后要落盘的所有副作用：消息、状态、账本、角色、轮次、存档。

    resume=True 表示这是上一条回复的延续：内容拼到尾上，不新增消息，
    也不推进轮次——那还是同一轮。
    reasoning 是这轮模型交出的思考过程，只给界面折叠看，不进上下文。
    """
    reasoning = (reasoning or "").strip()[:REASONING_MAX_CHARS]
    msgs = s2.setdefault("messages", [])
    if resume and msgs and msgs[-1].get("role") == "assistant":
        return _resume_turn(s2, msgs[-1], turn, use_rp, reasoning)
    if use_rp:
        msg = {"role": "assistant", "content": turn["line"], "speaker": turn["speaker"]}
        if turn["narrator"]:
            msg["narrator"] = turn["narrator"]
        if turn.get("lines"):
            msg["lines"] = turn["lines"]      # 一轮里每人一段，前端按这个排
    else:
        # 系统叙述：正文放 narrator，前端渲染成旁白块
        msg = {"role": "assistant", "content": "", "narrator": turn["narrator"]}
    if reasoning:
        msg["reasoning"] = reasoning
    s2.setdefault("messages", []).append(msg)
    _apply_turn_results(s2, turn)
    # 状态和角色当前情形都是增量更新的，光删消息它们还停在被撤销
    # 那一轮；每条回复存一份现场，重发时退到哪就恢复到哪。
    msg["snap"] = _state_snapshot(s2)
    # 一轮里模型可能一次加好几个人（【新角色】后面连写几行 JSON）
    fresh = turn.get("new_characters") or ([turn["new_character"]] if turn["new_character"] else [])
    for item in fresh:
        upsert_character(s2, item)
    for upd in turn["updates"]:
        apply_change(s2, upd)
    advance_turn(s2)                  # 一般模式也要数轮次，锚定和存档都靠它
    turn_no = int(s2.get("turn") or 0)
    msg["turn"] = turn_no             # 分叉要靠它把账本和轮次退回去
    pending = s2.pop("pending_swipes", None)
    if isinstance(pending, list) and pending:
        variants = [v for v in pending if isinstance(v, dict)]
        if variants:
            # 旧候选在前，新回复在最后并设为当前项
            msg["swipes"] = variants + [_swipe_variant(msg)]
            msg["swipe"] = len(variants)
    if turn_no > 0 and turn_no % 15 == 0:
        snapshot(s2, "turn")
    # 正文写完了，再单独过一次角色状态。
    # 指望模型在正文里自己补【变化】靠不住：29 个角色里只有 7 个有 state。
    # 续写跳过：那只是一截增量，拿它判状态会误判。失败就当没发生。
    # defer_states：正文已经能发了，这次调用挪到后台，别让人对着转圈等
    if not resume and not defer_states:
        refresh_states(s2, (turn.get("narrator") or "") + chr(10) + (turn.get("line") or ""))
    _adopt_listed_characters(s2)
    save_session(s2)
    return msg


def _apply_turn_results(s2, turn):
    if turn.get("status"):
        s2["status"] = merge_status(s2.get("status"), turn["status"])
    merge_facts(s2, turn.get("facts"), s2.get("turn"))
    # 对话里新长出来的词条只进这一局的世界书，不碰故事模板
    for entry in turn.get("lore") or []:
        add_lore(s2, entry, s2.get("turn"))


def _resume_turn(s2, tail, turn, use_rp, reasoning):
    """把续写拼回上一条回复，并按这一截增量刷新现场。"""
    if use_rp:
        tail["content"] = _join_text(tail.get("content") or "", turn["line"])
        if turn["narrator"]:
            tail["narrator"] = _join_text(tail.get("narrator") or "", turn["narrator"])
        if turn.get("lines"):
            merged = list(tail.get("lines") or [])
            for line in turn["lines"]:
                if merged and merged[-1].get("speaker") == line.get("speaker"):
                    merged[-1] = {"speaker": line["speaker"],
                                  "text": _join_text(merged[-1].get("text") or "", line.get("text") or "")}
                else:
                    merged.append(dict(line))
            tail["lines"] = merged
    else:
        tail["narrator"] = _join_text(tail.get("narrator") or "", turn["narrator"])
    tail.pop("partial", None)
    if reasoning:
        tail["reasoning"] = _join_text(tail.get("reasoning") or "", reasoning)
    _apply_turn_results(s2, turn)
    tail["snap"] = _state_snapshot(s2)      # 续写也得把现场刷新
    save_session(s2)
    return tail

def _start_states_refresh(sid, body, turn_no):
    """正文已经推给前端了，状态更新放到后台算，算完记一笔让前端来取。

    会话锁要自己拿：用户可能已经在发下一句，两个线程写同一个文件。
    拿到锁之后必须重新 load——锁外手里那份早被新一轮改过了。
    """
    def work():
        try:
            # 算的时候**不持锁**：refresh_states 里是一次模型请求，几秒起步，
            # 持着会话锁算会把同一局的 GET 全部堵在那里。
            sess = load_session(sid)
            if not sess:
                return
            # 用户已经又聊了一轮：这份正文过期了。硬写会拿旧正文
            # 把新一轮的状态重算一遍，比不更新更糟。
            if int(sess.get("turn") or 0) != int(turn_no):
                return
            refresh_states(sess, body)
            # 名单里出现的新人物也要补卡，和同步路径用同一套规则
            _adopt_listed_characters(sess)
            # 落盘前再确认一次轮次：算的这几秒里用户可能又发了一句
            with get_session_lock(sid):
                cur = load_session(sid)
                if not cur or int(cur.get("turn") or 0) != int(turn_no):
                    return
                cur["characters"] = sess.get("characters") or []
                cur["status"] = sess.get("status") or {}
                # 不管算没算出东西都要留记号：前端靠它判断「后台跑过了」。
                # 只在有更新时才写的话，这一轮状态没变化，界面会一直等下去。
                cur["states_done"] = int(turn_no)
                try:
                    # 算的这几秒里用户可能改了设定（role 等）：expect 用开始算
                    # 时那份时间戳，磁盘变了就整份放弃，不能拿旧快照盖回去
                    save_session(cur, expect=sess.get("updated_at"))
                except StaleSession:
                    return
        except Exception as exc:
            # 状态是锦上添花，后台崩了不能牵连已经发出去的正文；
            # 但得留一条，不然以后只能靠猜
            app.logger.warning("后台状态更新失败：%s", str(exc)[:200])
    threading.Thread(target=work, daemon=True).start()


@app.post("/api/chat/stop")
def api_chat_stop():
    """喊停正在生成的那一轮。

    以前"停止"只是前端把 fetch 断掉，后端只能从断连里猜，猜不出
    "用户不看了"和"用户不要了"。现在分开：断连不算停，这个端点才算。
    """
    data = request.get_json(silent=True) or {}
    sid = _str(data, "session_id")
    if not sid:
        return jsonify({"error": "缺少 session_id"}), 400
    request_stop(sid)
    return jsonify({"ok": True, "busy": is_busy(sid)})


def _chat_prepare(sess, text, is_retry, is_continue, is_swipe):
    """会话锁内准备这一轮：换候选走影子会话，其余直接写用户消息。

    返回 (run_sess, resume_from, error)；error 非空表示请求不合法，调用方回 400。
    """
    # 不能用 sess.get("messages") or []：空列表是 falsy，
    # 会返回临时列表，append 进去的第一条消息永远落不了盘
    msgs = sess.setdefault("messages", [])
    if not isinstance(msgs, list):
        msgs = sess["messages"] = []
    # 续写：不新增 user 消息，把已经写出的半截当成待接的上文
    resume_from = ""
    if is_continue and msgs and msgs[-1].get("role") == "assistant":
        resume_from = (msgs[-1].get("content") or msgs[-1].get("narrator") or "").strip()
    last_is_same_user = (
        bool(msgs)
        and msgs[-1].get("role") == "user"
        and msgs[-1].get("content") == text
    )
    run_sess = sess
    if is_swipe:
        if is_continue:
            return run_sess, resume_from, "换候选不能和续写一起用"
        if (len(msgs) < 2
                or not isinstance(msgs[-1], dict)
                or msgs[-1].get("role") != "assistant"
                or not any(isinstance(m, dict) and m.get("role") == "user"
                           for m in msgs[:-1])):
            return run_sess, resume_from, "只有最新一条 AI 回复才能换候选"
        # 真实会话先不动：在影子会话上退掉旧回复和它写的状态。
        # 生成期间旧回复仍留在界面上；失败了也不用把旧版找回来。
        run_sess = json.loads(json.dumps(sess))
        shadow_msgs = run_sess.get("messages") or []
        prev_snap = _prev_snapshot(shadow_msgs, len(shadow_msgs) - 1)
        _rewind_to(run_sess, len(shadow_msgs) - 1)
        if prev_snap is not None:
            _restore_snapshot(run_sess, prev_snap)
    else:
        if is_continue:
            if not resume_from:
                return run_sess, resume_from, "上一条不是没写完的回复，无从接起"
        elif not (is_retry and last_is_same_user):
            msgs.append({"role": "user", "content": text})
        # 用户在这句里点了名要加人：直接建卡，不等模型写【新角色】
        for _nm in parse_add_cast(text):
            upsert_character(sess, {"name": _nm})
        if sess.get("title") in ("", DEFAULT_TITLE, "新对话"):
            sess["title"] = text[:16]
        save_session(sess)
    return run_sess, resume_from, ""


def _chat_build_messages(run_sess, resume_from):
    speaker = next_speaker(run_sess)      # 现在恒为空：一轮里在场角色各自发言
    cast = [c["name"] for c in ensure_characters(run_sess)]
    messages = build_messages(run_sess, speaker)
    if resume_from:
        messages.append({"role": "assistant", "content": resume_from})
        messages.append({"role": "user", "content": (
            "上一条回复被截断了。从它停下的那个字接着写，"
            "不要重复已经写过的内容，不要重新开头，不要加任何说明。"),
        })
    return speaker, cast, messages


def _chat_commit_stream(job, turn, attempts_used, reasoning):
    """提交这一轮并推 done；卡在提交前的校验都在这里，锁范围保持不变。"""
    sid = job["sid"]
    use_rp = job["use_rp"]
    is_swipe = job["is_swipe"]
    resume_from = job["resume_from"]
    with get_session_lock(sid):
        s2 = load_session(sid)
        if s2 is None:
            # 这一局在生成途中被删了（清空、导入覆盖、手动删文件）。
            # 以前这里退回空值继续报 done，正文就这么没了，界面上
            # 还像写成功了一样。现在明确告诉用户：写完了，但没处存。
            metrics.note("stream.lost", sid=sid, stage="session_gone")
            metrics.end(sid, ok=False)
            yield sse({"type": "error",
                       "message": "这一局在生成过程中被删掉了，刚写的内容没能存下。"})
            return
        swipe_upto = None
        if is_swipe:
            # 真实会话到提交这一步才动：旧回复收成候选，再按它产生之前的
            # 现场落下新回复。生成中途失败的话，旧回复一直留在会话里。
            smsgs = s2.get("messages") or []
            old = smsgs[-1] if smsgs else None
            if not (isinstance(old, dict) and old.get("role") == "assistant"):
                metrics.note("stream.lost", sid=sid, stage="swipe_gone")
                metrics.end(sid, ok=False)
                yield sse({"type": "error",
                           "message": "要换候选的那条回复已经变了，这次没有存下。"})
                return
            prev_snap2 = _prev_snapshot(smsgs, len(smsgs) - 1)
            variants = _swipe_variants(old)
            swipe_upto = int(s2.get("compressed_upto") or 0)
            _rewind_to(s2, len(smsgs) - 1)
            if prev_snap2 is not None:
                _restore_snapshot(s2, prev_snap2)
            s2["pending_swipes"] = variants
        _commit_turn(s2, turn, use_rp, resume=bool(resume_from), defer_states=True,
                     reasoning=reasoning)
        if swipe_upto is not None and int(s2.get("compressed_upto") or 0) != swipe_upto:
            # 换候选把压缩游标退回去了：旧索引里还留着上一版正文的明文
            memory_store.forget(sid)
        # 状态更新要用这一轮的正文；不续写才有意义
        states_body = "" if resume_from else (
            (turn.get("narrator") or "") + chr(10) + (turn.get("line") or ""))
        turn_no_done = int(s2.get("turn") or 0)
        context = context_tokens(s2)
        count = len(s2.get("messages") or [])
        characters = ensure_characters(s2)

    yield sse({
        "type": "done",
        "title": (s2 or {}).get("title", ""),
        "context_tokens": context,
        "context": context_info(s2),
        "message_count": count,
        "attempts": attempts_used,
        "turn": turn,
        "turn_no": turn_no_done,
        "states_pending": bool(states_body),
        "status": (s2 or {}).get("status") or {},
        "characters": characters,
        "pending_character": (s2 or {}).get("pending_character"),
    })
    metrics.end(sid, ok=True, attempts=attempts_used)
    if states_body:
        # 锁已经放开了（上面 with 结束），后台线程现在拿得到
        _start_states_refresh(sid, states_body, turn_no_done)


def _chat_turn_events(job):
    """一轮聊天的事件流：模型流、停止/解析校验、提交和收尾。"""
    sid = job["sid"]
    use_rp = job["use_rp"]
    is_swipe = job["is_swipe"]
    parts = []
    reasoning = []
    # 先告诉前端这轮由谁发言，流式渲染才能丢掉别人抢话的段落
    yield sse({"type": "speaker", "name": job["speaker"]})
    # 硬下限会跟密度打架：thin 只要求写二十来字，却被五十字的门槛，
    # 打回重试，重试只会往多里写
    _floor = max(10, min(MIN_CHAT_CHARS, input_density(job["run_sess"])[1][0]))
    answer, attempts_used = yield from _stream_model(
        job["messages"], job["speaker"], job["temperature"],
        tier_limits()["attempts"], use_rp, _floor, sid=sid, sink=parts,
        reasoning_sink=reasoning)

    # 被叫停时 answer 是 None，但已经吐出来的字还留着：存成半截，
    # 否则点了停止屏幕上什么都没有，想重发都找不到地方点
    if answer is None:
        if stop_requested(sid):
            # 换候选时旧回复仍好好的，半截别追加到它后面
            if not is_swipe:
                _save_partial(sid, "".join(parts), job["speaker"], use_rp, job["cast"])
            metrics.note("stream.stop", sid=sid, stage="partial")
            metrics.end(sid, ok=False, cancelled=True)
        return

    turn = parse_turn(answer, job["speaker"], job["cast"] if use_rp else None)
    # StatusBlock 写坏了也是解析失败，不能只盯单行写法
    if not turn.get("status") and ("[[" in answer or "【地点" in answer
                                         or "statusblock" in answer.lower()):
        # 只记长度和指纹：原文是私人剧情，落进日志就是长期可 grep
        metrics.note("status.parse_fail", sid=sid, mode="rp" if use_rp else "normal",
                     raw_len=len(answer))
    if use_rp and not (turn["lines"] or turn["narrator"]):
        yield sse({"type": "error",
                   "message": "模型这一轮没写出内容（旁白和角色发言都空），请重试。"})
        return
    if not use_rp and not turn["narrator"]:
        yield sse({"type": "error", "message": "模型没有给出内容，请重试。"})
        return

    if stop_requested(sid):
        if not is_swipe:
            _save_partial(sid, answer, job["speaker"], use_rp, job["cast"])
        metrics.note("stream.stop", sid=sid, stage="before_commit")
        metrics.end(sid, ok=False, cancelled=True)
        return                # 用户已经点了停止，这一轮不算完成

    yield from _chat_commit_stream(job, turn, attempts_used, "".join(reasoning))
    background_compress(sid)


def _chat_response(job):
    sid = job["sid"]
    q = queue.Queue()

    def runner():
        # 真正跑生成的是这个线程。浏览器那头断掉只影响下面的转发，
        # 跑完照样落盘，刷新回来就看得见。
        try:
            for chunk in _chat_turn_events(job):
                q.put(chunk)
        except Exception as exc:
            app.logger.exception("生成线程异常：%s", exc)
            q.put(sse({"type": "error", "message": "生成中断：%s" % str(exc)[:200]}))
        finally:
            clear_stop(sid)
            release_busy(sid)
            q.put(None)

    threading.Thread(target=runner, daemon=True, name="chat-" + sid).start()

    def generate():
        """只负责把线程的事件转给浏览器。断了就少一个读者，不影响生成。"""
        while True:
            chunk = q.get()
            if chunk is None:
                return
            yield chunk

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/chat")
def api_chat():
    data = request.get_json(silent=True) or {}
    sid = data.get("session_id")
    text = _str(data, "message")
    is_retry = bool(data.get("retry"))
    is_continue = bool(data.get("continue"))
    is_swipe = bool(data.get("swipe"))

    if not text and not is_continue:
        return jsonify({"error": "消息不能为空"}), 400
    if not session_path(sid):
        return jsonify({"error": "非法的会话 ID"}), 400

    if not try_acquire_busy(sid):
        return jsonify({"error": "上一条消息还在生成中，请稍候再试"}), 409

    sess_mode = mode_of()
    try:
        with get_session_lock(sid):
            sess = load_session(sid)
            if not sess:
                raise LookupError("会话不存在")
            sess_mode = mode_for(sess)
            run_sess, resume_from, error = _chat_prepare(
                sess, text, is_retry, is_continue, is_swipe)
            if error:
                release_busy(sid)
                return jsonify({"error": error}), 400
            speaker, cast, messages = _chat_build_messages(run_sess, resume_from)
    except LookupError as exc:
        release_busy(sid)
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:
        release_busy(sid)
        app.logger.exception("追加用户消息失败：%s", exc)
        # 异常串里带着路径和 JSON 结构，只进日志不进响应
        metrics.note("session.save_fail", sid=sid, error=str(exc)[:300])
        return jsonify({"error": "保存消息失败，详情见后端日志"}), 500

    # 前端不再传温度，改成创意档位；显式传的 temperature 仍然优先（兼容旧页面）
    try:
        temperature = float(data.get("temperature", creativity_temp()))
    except (TypeError, ValueError):
        temperature = creativity_temp()
    temperature = max(0.0, min(1.5, temperature))

    _prompt_chars = sum(len(m.get("content") or "") for m in messages)
    _system_chars = sum(len(m.get("content") or "") for m in messages
                        if m.get("role") == "system")
    metrics.begin(sid, _prompt_chars, _system_chars, len(messages))

    # 生成和浏览器连接解绑：刷新页面只是不看了，不该把正在写的一轮掐掉。
    # 真正叫停只有一个入口——/api/chat/stop 置位，写盘前必看一眼。
    clear_stop(sid)

    return _chat_response({
        "sid": sid, "run_sess": run_sess, "messages": messages,
        "speaker": speaker, "cast": cast, "temperature": temperature,
        "use_rp": sess_mode == "rp", "resume_from": resume_from,
        "is_swipe": is_swipe,
    })
