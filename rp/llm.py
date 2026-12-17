# -*- coding: utf-8 -*-
"""模型调用：请求、SSE 解析、自动重试。"""
import json
import re

import requests

from .config import (
    REQUEST_TIMEOUT, RETRY_TEMP_STEP,
    current_target, provider_endpoint, provider_headers, reasoning_effort,
)

# 哪些提供方已经因为发了 reasoning_effort 而报错。
# 只存内存：重启后重探一次，比把探测结果写进配置文件安全。
_NO_REASONING = set()
# 不认 stream_options（拿不到用量）的提供方，同样只记内存
_NO_STREAM_USAGE = set()

def reasoning_supported():
    """当前提供方是否还应当发思考档位。供设置界面提示用。"""
    return current_target()[0] not in _NO_REASONING

# ============================== 模型调用 ==============================
def model_call(messages, temperature=0.8, stream=False, extra=None, reasoning=None):
    provider, model = current_target()
    payload = {
        "model": model,
        "messages": messages,
        "stream": stream,
        "temperature": temperature,
    }
    # 思考强度是 OpenAI 规范字段，云端和本地都该带上：
    # 以前只给 ollama 发，选了云端后这个设置就彻底失效了。
    # 「关闭」不能靠省略：省略只是用服务端默认，而服务端默认通常就是开着思考。
    # OpenAI 规范里没有 none 这个值，想关得走各家自己的开关——目前知道的是
    # DeepSeek 的 thinking.type。发过去不认的会回 400，下面有降级。
    level = (reasoning or reasoning_effort() or "").strip()
    if level and provider not in _NO_REASONING:
        if provider == "ollama":
            # ollama 的 OpenAI 兼容层认 "none"：实测四连发思考长度全是 0，
            # 而顶层 think=false 只在原生 /api/chat 有效，走 /v1 时不生效
            payload["reasoning_effort"] = level
        elif level == "none":
            # 云端没法和 ollama 共用一套：DeepSeek 系关思考是 thinking.type，
            # 它的 reasoning_effort 只认 low/high/max
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["reasoning_effort"] = level
    # 流式默认不报用量，要主动要。不认这个参数的端点会 400，
    # 所以下面还有一次去掉重发。
    if stream and provider not in _NO_STREAM_USAGE:
        payload["stream_options"] = {"include_usage": True}
    if extra:
        payload.update(extra)

    def _post(body):
        r = requests.post(
            provider_endpoint(provider),
            json=body,
            stream=stream,
            headers=provider_headers(provider),
            timeout=REQUEST_TIMEOUT,
        )
        r.encoding = "utf-8"
        return r

    resp = _post(payload)
    # 服务端不认这个字段时会回 400。不能因为思考档位把正文请求带死，
    # 去掉重发一次，并记下来，下次直接不发。这就是能拿到的最强“探测”：
    # 没有任何云端提供方会告诉你它支持哪几个档位，但拒绝的方式是统一的。
    if resp.status_code == 400:
        low = (resp.text or "").lower()
        changed = False
        if "reasoning_effort" in payload and (
                "reasoning" in low or "unrecognized" in low or "unknown" in low or "extra" in low):
            payload.pop("reasoning_effort", None)
            _NO_REASONING.add(provider)
            changed = True
        if "thinking" in payload and (
                "thinking" in low or "unrecognized" in low
                or "unknown" in low or "extra" in low):
            payload.pop("thinking", None)
            _NO_REASONING.add(provider)
            changed = True
        if "stream_options" in payload and (
                "stream_options" in low or "unrecognized" in low
                or "unknown" in low or "extra" in low):
            payload.pop("stream_options", None)
            _NO_STREAM_USAGE.add(provider)
            changed = True
        if changed:
            resp = _post(payload)
    return resp

def model_text(messages, temperature=0.8, reasoning=None, max_tokens=4000):
    """一次拿全文的调用（状态刷新、摘要压缩走这里）。

    预算必须给足：推理模型先写思考再写正文，两者共用同一个 max_tokens。
    不给就按服务端默认，思考一长正文就是空的——而调用方多半是
    except 里静默 return，于是状态悄无声息地不再更新。
    """
    resp = model_call(messages, temperature=temperature, stream=False, reasoning=reasoning,
                      extra={"max_tokens": max_tokens} if max_tokens else None)
    if resp.status_code != 200:
        raise RuntimeError("Ollama 返回 %s：%s" % (resp.status_code, resp.text[:300]))
    data = resp.json()
    msg = data["choices"][0]["message"]
    # 只认 content。reasoning 是草稿不是结果，拿它顶替等于把思考写进摘要和状态
    content = (msg.get("content") or "").strip()
    if not content and (msg.get("reasoning_content") or msg.get("reasoning")):
        raise RuntimeError("模型只输出了思考，没有正文")
    return strip_thinking(content)

def iter_sse_parts(resp, usage=None):
    """逐块解析 OpenAI 兼容流，产出 (content, reasoning)。

    usage 传一个 dict 进来就把服务端报的用量装回去。这个块往往
    在最后一个 chunk（choices 为空），所以要在跳过 choices 之前取。
    """
    for raw in resp.iter_lines(decode_unicode=True):
        if not raw:
            continue
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        u = obj.get("usage")
        if isinstance(u, dict) and u and usage is not None:
            usage.update(u)
        choices = obj.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        content = delta.get("content") or ""
        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
        if content or reasoning:
            yield content, reasoning

def _retry_messages(messages, last_error):
    """带上一轮失败原因的消息副本。"""
    msgs = [dict(m) for m in messages]
    for _m in reversed(msgs):
        if _m.get("role") == "user":
            _m["content"] = ((_m.get("content") or "")
                             + chr(10) + chr(10) + "（上一次没通过：%s。"
                             "这次直接写正文，不要复述任务要求，不要自问自答。）" % last_error)
            break
    return msgs


def _stream_attempt(resp, usage, with_reasoning, should_stop, collected, reasonings):
    """读一次流式响应；返回 True 表示用户喊停，这一轮到此为止。"""
    think_chars = 0
    content_chars = 0
    # 循环变量不能叫 reasoning：那会盖掉同名的函数参数（调用方指定的
    # 思考档位 low/none）。盖掉之后重试时就把上一段的思考正文当成档位
    # 发出去，模型不吐思考时又退化成空串，档位就此丢失
    for content, rea in iter_sse_parts(resp, usage):
        # 用户喊停就立刻走人。不这么做的话线程会一直把整段读完，
        # busy 挂在那儿，界面上说"在后台生成"，最后还把完整的一段
        # 当成半截存下来——用户点了停止，回头却多出一整轮。
        if should_stop and should_stop():
            try:
                resp.close()      # 上游还在吐，主动断掉，别等它写完
            except Exception:
                pass
            yield {"type": "stopped"}
            return True
        if rea:
            reasonings.append(rea)
            if with_reasoning:
                think_chars += len(rea)
                yield {"type": "thinking", "chars": think_chars}
        if content:
            collected.append(content)
            content_chars += len(content)
            yield {"type": "delta", "content": content, "chars": content_chars}
    return False


def _output_problem(last_raw, reasonings, min_chars, validate):
    """内容不合格就返回原因；合格返回空串。"""
    # 不能拿 reasoning 顶替正文。推理模型的 reasoning 是草稿——
    # 「用户要求写角色卡，我需要……任务说……」，它不是结果。
    # 预算不够时正文会是空的，那时候该重试，不该把草稿存进设定。
    if not last_raw:
        return ("模型只输出了思考，没有正文"
                if reasonings else "模型返回空内容")
    # 量长度要剥掉状态行：二十字正文配一百字 [[在场：…]]，
    # 按原文长度算就合格了，短回复被放过去。这里只影响判定，
    # 不动 last_raw——下游 parse_turn 还要从里面读状态
    if min_chars and len(strip_status_leaks(last_raw)) < min_chars:
        return "输出过短"
    if validate:
        problem = validate(last_raw)
        if problem:
            return problem
    return ""


def completion_events(messages, base_temp, max_attempts, min_chars=0,
                      extra=None, validate=None, with_reasoning=False,
                      reasoning=None, should_stop=None):
    """流式生成，质量不达标自动重试（chat / opening / enhance 共用）。

    reasoning 传 None 用全局设置，传 "none" 强制关掉。设定生成这类「照着
    用户的话重组」的活儿不需要推理，开着反而会让模型把思考写进正文——
    不是所有模型都把分析分到 reasoning_content 里，deepseek 就会塞进 content。

    事件与 SSE 同构：thinking / delta / retry / final / error。
    最后一个事件必定是 final（成功）或 error（失败）。
    """
    last_error = "未知错误"
    last_raw = ""
    attempts_used = 0

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        if attempt > 1:
            yield {"type": "retry", "attempt": attempt,
                   "max": max_attempts, "reason": last_error}
        collected = []
        reasonings = []
        usage = {}
        # 重试光调温度不够：模型不知道上次错在哪，会用同样的方式再错一遍。
        # 把失败原因写回最后一条用户消息，等于把返工理由摆在它眼前。
        msgs = messages
        if attempt > 1 and last_error:
            msgs = _retry_messages(messages, last_error)
        resp = None
        try:
            resp = model_call(
                msgs,
                temperature=min(1.5, base_temp + RETRY_TEMP_STEP * (attempt - 1)),
                stream=True,
                extra=extra,
                reasoning=reasoning,
            )
            if resp.status_code != 200:
                last_error = "接口返回 %s" % resp.status_code
                continue
            stopped = yield from _stream_attempt(
                resp, usage, with_reasoning, should_stop, collected, reasonings)
            if stopped:
                return
        except RuntimeError as exc:
            # 地址 / Key 没配好：重试没有意义，直接报给用户
            yield {"type": "error", "attempts": attempt,
                   "message": "模型配置有误：%s" % exc, "raw": ""}
            return
        except requests.exceptions.RequestException as exc:
            last_error = "连接失败：%s" % exc
            continue
        finally:
            # 不管这轮是成功、失败还是继续重试，连接都得还回去。stream=True
            # 的响应读到一半就弃掉不会自己关，连接池和句柄会一路涨
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

        last_raw = strip_thinking("".join(collected)).strip()
        problem = _output_problem(last_raw, reasonings, min_chars, validate)
        if problem:
            last_error = problem
            continue
        yield {"type": "final", "text": last_raw, "attempts": attempts_used,
               "usage": usage,
               # 思考过程只给界面看，不进上下文；调用方需要时从 final 拿。
               # 重试会重置 reasonings，所以这里只带最后一次尝试的。
               "reasoning": "".join(reasonings)}
        return

    yield {"type": "error", "attempts": attempts_used,
           "message": "已自动重试 %d 次仍失败：%s" % (attempts_used, last_error),
           "raw": last_raw[:800]}

def sse(obj):
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)

# 模型有时候不写 <thinking> 标签，直接把分析过程当正文交上来：
# 「用户想让我写一个故事背景……让我想想需要什么……等等，重新读一下」。
# 这类输出以第一人称分析开头，最后才给结果。
_THINK_HEAD = re.compile(
    r"^\s*(?:用户想让我|用户想要|用户希望|用户要求|我需要|让我想想|让我再"
    r"|让我构思|我们先|首先我|先把|先看|先确认|好的[，,]\s*(?:我|让我|先)"
    r"|嗯[，,]\s*(?:我|让)|等等[，,]|重新读一下|再读一遍)",
    re.M)

def strip_thinking(text):
    if not text:
        return ""
    t = THINK_RE.sub("", text).strip()
    # 推理字段常在正文前带一段分隔线，去掉
    t = re.sub(r"^(?:[-*_]{3,}[ \t]*\n+)+", "", t).strip()
    if not _THINK_HEAD.match(t):
        return t
    # 命中分析口吻：找最后一个「X：」式标题，取它后面那段当正文。
    # 找不到标题就不猜，原样返回，交给 validate 判长度和口吻
    # 标题可能被引号包着：「把"故事背景"补全成…」，也可能直接跟冒号
    marks = list(re.finditer(
        r"(?:故事背景|背景|世界观|设定正文)[”\"」』]?\s*[:：]", t, re.M))
    if marks:
        return t[marks[-1].end():].strip()
    return t

# 模型常把状态写成裸 JSON 而不是带标签，或者标签只写了一半；这些都会漏进正文
_LEAK_BLOCK = re.compile(r"<StatusBlock>.*?(?:</StatusBlock>|$)", re.S | re.I)
_LEAK_TAG = re.compile(r"</?StatusBlock>", re.I)
_LEAK_JSON = re.compile(
    r'\{(?:[^{}]|\{[^{}]*\})*"(?:location|time|relations|items|goal|facts'
    r'|地点|时间|关系|物品|目标|事实)"(?:[^{}]|\{[^{}]*\})*\}',
    re.S | re.I,
)
# 正文后面紧跟的 [[地点：…]]：_LEAK_LINE 是整行锚定的，挤在同一行就吃不到。
# 只认带状态键的，正文里偶然出现的其他方括号不动（键名跟 characters.MARK_KEYS 一致，
# 那边是从这里导入的，不能反过来）。
_LEAK_MARK = re.compile(
    r"[ \t]*\[\[(?:在场|离场|退场|地点|位置|场景|时间|关系|人物|物品|携带|目标|意图|事实)"
    r"[：:][^\[\]]{0,400}\]\][ \t]*"
)
# 状态块前后常带的分隔线与空字段名，本身没有意义
_LEAK_LINE = re.compile(
    r"^[ 	]*(?:-{2,}|={2,}|新事实[：:]?|事实[：:]?|状态[：:]?|当前状态[：:]?"
    r"|旁白[：:]?|\[\[[^\]]*\]\])[ 	]*$",
    re.M,
)
def loose_status_json(text):
    """正文里没带标签的裸状态 JSON，能捞就捞一段出来。"""
    match = _LEAK_JSON.search(text or "")
    return match.group(0) if match else ""

def strip_status_leaks(text):
    """把漏进正文的状态残渣清掉：标签、裸 JSON、围栏、多余分隔行。"""
    body = text or ""
    if not body:
        return ""
    body = _LEAK_BLOCK.sub("", body)
    body = _LEAK_TAG.sub("", body)
    body = _LEAK_JSON.sub("", body)
    body = _LEAK_MARK.sub("", body)
    body = body.replace("\x60\x60\x60json", "").replace("\x60\x60\x60", "")
    body = _LEAK_LINE.sub("", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()

def extract_json_all(text):
    """一段里可能连着写好几个对象（模型一次加两个人，中间只有换行），全都捞出来。

    extract_json 是从第一个 { 取到最后一个 }，两个对象连写就整段解析失败，
    结果一个都拿不到。
    """
    if not text:
        return []
    t = strip_thinking(text)
    t = re.sub(r"\x60{3}(?:json|JSON)?", "", t)
    decoder = json.JSONDecoder()
    out, i = [], 0
    while i < len(t):
        start = t.find("{", i)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(t[start:])
        except ValueError:
            i = start + 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        i = start + end
    return out

def escape_inner_newlines(raw):
    """把 JSON 字符串里的裸换行、裸制表符转成转义写法。

    模型交多行状态时不做转义，整段 JSON 因此不合法：内容明明答对了，
    一条也读不出来。只动引号内的字符，引号外的结构保持原样。
    """
    out, in_str, esc = [], False, False
    for ch in raw or "":
        if esc:
            out.append(ch)
            esc = False
        elif ch == "\\":
            out.append(ch)
            esc = True
        elif ch == '"':
            in_str = not in_str
            out.append(ch)
        elif in_str and ch in "\r\n":
            out.append("\\n")
        elif in_str and ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
    return "".join(out)


def extract_json(text):
    if not text:
        return None
    t = strip_thinking(text)
    t = re.sub(r"^```(?:json|JSON)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        return None
    raw = t[start:end + 1]
    # 裸换行的版本先补一份：多行状态是常态，不是异常
    fixed = escape_inner_newlines(raw)
    for candidate in (raw, fixed,
                      re.sub(r",\s*([}\]])", r"\1", raw),
                      re.sub(r",\s*([}\]])", r"\1", fixed)):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None
