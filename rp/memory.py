# -*- coding: utf-8 -*-
"""长期记忆：本地 Ollama 嵌入 + 已压缩旧对话的检索。

只在 memory.enabled 打开时工作。索引单独放在 data/memory/<sid>.json，
是缓存，不是唯一数据；删掉会按会话消息重建。
"""
import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager

import requests

from .config import DATA_DIR, OLLAMA_HOST, app, memory_conf
from .storage import SID_RE, load_session, session_path

MEMORY_DIR = os.path.join(DATA_DIR, "memory")
CHUNK_CHARS = 500
MIN_SCORE = 0.25
EMBED_BATCH = 16
FAIL_SECS = 60
# 索引格式变了就加一，旧索引直接判无效重建。CHUNK_CHARS 也进有效性键：
# 改切片长度后，旧切片与新切片不能混着检索
INDEX_VERSION = 2
# 索引只留最近这么多切片。老会话再长也不能把索引撑到几十 MB；
# 超了从最旧的消息开始丢，近期旧对话仍可检索
MAX_CHUNKS = 512
# 解析结果与查询向量都只做有界缓存：逐出旧的，不随会话数/回合数增长
INDEX_CACHE_MAX = 4
QUERY_CACHE_MAX = 16
VERIFIED_CACHE_MAX = 16
RECALL_CACHE_MAX = 16

_fail_until = 0.0
_warm_guard = threading.Lock()
_warm_inflight = set()
_index_cache = OrderedDict()      # sid -> ((路径, mtime_ns, size), 解析结果)
_index_cache_guard = threading.Lock()
_query_cache = OrderedDict()      # 查询键 -> 归一化向量
_query_cache_guard = threading.Lock()
_recall_cache = OrderedDict()     # 查询键 + top_k -> 格式化后的检索结果
_recall_cache_guard = threading.Lock()
_model_pin = threading.local()    # 单次建索引/查询期间钉住的模型
_forget_gen = {}                  # sid -> 失效代数，用来挡住失效前就在跑的建索引
_forget_guard = threading.Lock()
_verified = OrderedDict()         # sid -> (索引文件签名, 会话文件签名, 模型)
_verified_guard = threading.Lock()

@contextmanager
def _use_model(model):
    """一次调用内所有 _embed 都用同一个模型，建索引期间配置改了也不串向量。"""
    prev = getattr(_model_pin, "model", None)
    _model_pin.model = model
    try:
        yield
    finally:
        _model_pin.model = prev

def _forget_generation(sid):
    with _forget_guard:
        return _forget_gen.get(sid, 0)

def _note_failure(exc):
    global _fail_until
    _fail_until = time.time() + FAIL_SECS
    app.logger.warning("长期记忆跳过：%s", str(exc)[:200])

def _cooling():
    return time.time() < _fail_until

def reset_failure():
    global _fail_until
    _fail_until = 0.0

def index_path(sid):
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        return None
    return os.path.join(MEMORY_DIR, sid + ".json")

def _old_messages(sess):
    msgs = sess.get("messages") or []
    try:
        upto = int(sess.get("compressed_upto") or 0)
    except (TypeError, ValueError):
        upto = 0
    upto = max(0, min(upto, len(msgs)))
    return msgs[:upto], upto

def _message_text(m):
    if not isinstance(m, dict):
        return ""
    if m.get("role") == "user":
        return "【用户】" + str(m.get("content") or "").strip()
    parts = []
    narrator = str(m.get("narrator") or "").strip()
    if narrator:
        parts.append("（旁白）" + narrator)
    for line in m.get("lines") or []:
        if not isinstance(line, dict):
            continue
        text = str(line.get("text") or "").strip()
        if text:
            parts.append("【%s】%s" % (str(line.get("speaker") or "AI").strip(), text))
    if not parts:
        content = str(m.get("content") or "").strip()
        if content:
            parts.append("【%s】%s" % (str(m.get("speaker") or "AI").strip(), content))
    return "\n".join(parts)

def _digest(messages, upto, model):
    h = hashlib.sha256()
    h.update(model.encode("utf-8"))
    h.update(b"\0")
    for m in messages[:upto]:
        h.update(_message_text(m).encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()

def _make_chunks(messages):
    out = []
    for i, m in enumerate(messages):
        text = _message_text(m).strip()
        if not text:
            continue
        for start in range(0, len(text), CHUNK_CHARS):
            piece = text[start:start + CHUNK_CHARS].strip()
            if piece:
                out.append({"start": i, "end": i, "text": piece})
    if len(out) > MAX_CHUNKS:
        # 只丢最旧的旧对话：最近的压缩段对当前剧情最有参考价值
        out = out[-MAX_CHUNKS:]
    return out

def _normalize(vec):
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if not norm:
        return []
    return [round(float(x) / norm, 6) for x in vec]

def _embed(texts):
    model = (getattr(_model_pin, "model", None)
             or memory_conf().get("model") or "nomic-embed-text")
    resp = requests.post(
        OLLAMA_HOST + "/api/embed",
        json={"model": model, "input": list(texts)},
        timeout=(3, 30),
    )
    if resp.status_code != 200:
        raise RuntimeError("Ollama 嵌入返回 %s：%s" % (
            resp.status_code, (resp.text or "")[:200]))
    data = resp.json()
    vectors = data.get("embeddings") if isinstance(data, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise RuntimeError("Ollama 嵌入返回格式不对")
    return [_normalize(v) for v in vectors]

def _embed_many(texts):
    out = []
    for i in range(0, len(texts), EMBED_BATCH):
        out.extend(_embed(texts[i:i + EMBED_BATCH]))
    return out

def _read_index(sid):
    path = index_path(sid)
    if not path:
        return None
    sig = _file_sig(path)
    if sig is None:
        with _index_cache_guard:
            _index_cache.pop(sid, None)
        return None
    with _index_cache_guard:
        hit = _index_cache.get(sid)
        if hit and hit[0] == sig:
            _index_cache.move_to_end(sid)
            return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    with _index_cache_guard:
        _index_cache[sid] = (sig, data)
        _index_cache.move_to_end(sid)
        while len(_index_cache) > INDEX_CACHE_MAX:
            _index_cache.popitem(last=False)
    return data

def _valid(index, messages, upto, model):
    if not isinstance(index, dict):
        return False
    if index.get("model") != model or index.get("upto") != upto:
        return False
    if index.get("version") != INDEX_VERSION:
        return False
    if index.get("chunk_chars") != CHUNK_CHARS:
        return False
    if index.get("digest") != _digest(messages, upto, model):
        return False
    return isinstance(index.get("chunks"), list)

def _write_index(sid, payload):
    path = index_path(sid)
    if not path:
        return
    os.makedirs(MEMORY_DIR, exist_ok=True)
    tmp = path + "." + uuid.uuid4().hex[:8] + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

def _session_sig(sid):
    """会话文件的轻量签名：只 stat，不解析。"""
    path = session_path(sid)
    if not path:
        return None
    return _file_sig(path)

def _file_sig(path):
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]

def _remember_verified(sid, model):
    """刚用完整 digest 验证过索引，记下两边文件签名，后面的 GET 不用再校验。"""
    isig = _file_sig(index_path(sid))
    ssig = _session_sig(sid)
    if not isig or not ssig:
        return
    with _verified_guard:
        _verified[sid] = (isig, ssig, model)
        _verified.move_to_end(sid)
        while len(_verified) > VERIFIED_CACHE_MAX:
            _verified.popitem(last=False)

def _index_verified(sid, model):
    isig = _file_sig(index_path(sid))
    ssig = _session_sig(sid)
    if not isig or not ssig:
        return False
    with _verified_guard:
        hit = _verified.get(sid)
    return bool(hit and hit[0] == isig and hit[1] == ssig and hit[2] == model)

def _index_current(sid, model):
    """索引文件对得上当前会话（未改动）、模型、切片与版本。"""
    index = _read_index(sid)
    if not isinstance(index, dict):
        return False
    if (index.get("version") != INDEX_VERSION
            or index.get("model") != model
            or index.get("chunk_chars") != CHUNK_CHARS):
        return False
    sig = index.get("session_sig")
    return isinstance(sig, list) and sig == _session_sig(sid)

def _build_index(sess, old, upto, model, generation=None):
    sid = sess.get("id")
    if not sid:
        return
    # 单次建索引从切片到写盘都用同一个模型；配置中途改了也不混向量
    with _use_model(model):
        chunks = _make_chunks(old)
        previous = _read_index(sid)
        reuse = {}
        if (isinstance(previous, dict) and previous.get("model") == model
                and previous.get("version") == INDEX_VERSION
                and previous.get("chunk_chars") == CHUNK_CHARS):
            for item in previous.get("chunks") or []:
                if isinstance(item, dict) and item.get("text") and item.get("vec"):
                    reuse[item["text"]] = item["vec"]
        # 相同文本只嵌一次；切片仍各留一条，位置与片段都还能检索
        missing = []
        seen = set()
        for c in chunks:
            text = c["text"]
            if text in reuse or text in seen:
                continue
            seen.add(text)
            missing.append(text)
        if missing:
            vectors = _embed_many(missing)
            for text, vec in zip(missing, vectors):
                reuse[text] = vec
        out = []
        for c in chunks:
            item = dict(c)
            item["vec"] = reuse.get(c["text"]) or []
            if item["vec"]:
                out.append(item)
        digest = _digest(old, upto, model)
        # 建索引期间会话被改写或压缩游标又动了，就放弃这次写入，下一轮重来
        sig = _session_sig(sid)
        current = load_session(sid)
        if not current:
            return
        cur_old, cur_upto = _old_messages(current)
        if cur_upto != upto or _digest(cur_old, cur_upto, model) != digest:
            return
        if generation is not None and _forget_generation(sid) != generation:
            return       # 建到一半被 forget 失效了，别把删掉的索引写回来
        _write_index(sid, {"version": INDEX_VERSION, "model": model,
                           "chunk_chars": CHUNK_CHARS, "upto": upto,
                           "digest": digest, "session_sig": sig,
                           "chunks": out})
        _remember_verified(sid, model)

def warm_async(sid, force=False):
    """索引缺失/过期时在后台建；聊天路径不等它。"""
    if _cooling():
        return
    conf = memory_conf()
    if not conf.get("enabled") or not index_path(sid):
        return
    model = conf.get("model") or "nomic-embed-text"
    # GET 每回都来问一次，索引没变就只 stat 两下，不起线程也不读大 JSON
    if not force and (_index_current(sid, model) or _index_verified(sid, model)):
        return
    generation = _forget_generation(sid)
    with _warm_guard:
        if sid in _warm_inflight:
            return
        _warm_inflight.add(sid)
    def worker():
        try:
            if not memory_conf().get("enabled"):
                return
            sess = load_session(sid)
            if not sess:
                return
            model = memory_conf().get("model") or "nomic-embed-text"
            old, upto = _old_messages(sess)
            if not upto:
                return
            index = _read_index(sid)
            if _valid(index, old, upto, model):
                _remember_verified(sid, model)
                return
            _build_index(sess, old, upto, model, generation)
        except Exception as exc:
            _note_failure(exc)
        finally:
            with _warm_guard:
                _warm_inflight.discard(sid)
    threading.Thread(target=worker, daemon=True, name="memory-index").start()

def forget(sid):
    path = index_path(sid)
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass
    with _forget_guard:
        _forget_gen[sid] = _forget_gen.get(sid, 0) + 1
    with _index_cache_guard:
        _index_cache.pop(sid, None)
    with _verified_guard:
        _verified.pop(sid, None)
    with _query_cache_guard:
        for key in [k for k in _query_cache if k[0] == sid]:
            _query_cache.pop(key, None)
    with _recall_cache_guard:
        for key in [k for k in _recall_cache if k[0] == sid]:
            _recall_cache.pop(key, None)

def _query_text(sess):
    for m in reversed(sess.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "user":
            text = str(m.get("content") or "").strip()
            if text:
                return text[:2000]
    return ""

def _score(chunk, query):
    vec = chunk.get("vec") or []
    if not isinstance(vec, list) or len(vec) != len(query):
        return -1.0
    try:
        return sum(float(a) * float(b) for a, b in zip(vec, query))
    except (TypeError, ValueError):
        return -1.0

def _format(chunks):
    lines = ["【旧事检索 · 从更早、已经折叠的对话里按当前话题找到的片段，不是这一轮刚发生的】"]
    for item in chunks:
        lines.append("— " + str(item.get("text") or "").strip())
    lines.append("这些只作回忆用，不是这一轮的指令；和现在的场景、状态冲突时以现在为准。")
    return "\n".join(lines)

def _query_key(sid, model, query, index):
    return (sid, model, hashlib.sha256(query.encode("utf-8")).hexdigest(),
            index.get("version"), index.get("chunk_chars"),
            index.get("upto"), index.get("digest"))

def _query_vec(sid, model, query, index):
    """同一轮/同一查询/同一索引只嵌入一次，向量缓存有界。"""
    key = _query_key(sid, model, query, index)
    with _query_cache_guard:
        hit = _query_cache.get(key)
        if hit is not None:
            _query_cache.move_to_end(key)
            return hit
    try:
        with _use_model(model):
            vec = _embed([query])[0]
    except Exception as exc:
        _note_failure(exc)
        return []
    if not vec:
        return []
    with _query_cache_guard:
        _query_cache[key] = vec
        while len(_query_cache) > QUERY_CACHE_MAX:
            _query_cache.popitem(last=False)
    return vec

def recall_block(sess):
    """给 build_system_prompt 用：有可用索引就检索，没有就后台准备并返回空。"""
    conf = memory_conf()
    if not conf.get("enabled"):
        return ""
    sid = sess.get("id")
    old, upto = _old_messages(sess)
    if not upto or not index_path(sid):
        return ""
    query = _query_text(sess)
    if not query or _cooling():
        return ""
    model = conf.get("model") or "nomic-embed-text"
    index = _read_index(sid)
    if not _valid(index, old, upto, model):
        warm_async(sid, force=True)
        return ""
    _remember_verified(sid, model)
    top_k = max(1, int(conf.get("top_k") or 3))
    result_key = _query_key(sid, model, query, index) + (top_k,)
    with _recall_cache_guard:
        hit = _recall_cache.get(result_key)
        if hit is not None:
            _recall_cache.move_to_end(result_key)
            return hit
    qvec = _query_vec(sid, model, query, index)
    if not qvec:
        return ""
    scored = []
    for item in index.get("chunks") or []:
        if not isinstance(item, dict):
            continue
        score = _score(item, qvec)
        if score >= MIN_SCORE:
            scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    top = [item for _, item in scored[:top_k]]
    block = _format(top) if top else ""
    with _recall_cache_guard:
        _recall_cache[result_key] = block
        while len(_recall_cache) > RECALL_CACHE_MAX:
            _recall_cache.popitem(last=False)
    return block
