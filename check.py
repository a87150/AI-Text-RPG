# -*- coding: utf-8 -*-
"""自检：验证存储、统计与配置的核心不变量；不访问网络——
本机 Ollama 的模型列表用假数据，云端模型不调用。

用法：python check.py
"""
import json
import io
import os
import re
import pathlib
import shutil
import socket
import sys
import subprocess
import tempfile
import time
import urllib.parse
import zipfile

# 所有相对仓库的路径都从这里推：换个目录运行也能找到模板、脚本和测试夹具。
ROOT = pathlib.Path(__file__).resolve().parent

TMP_DIR = tempfile.mkdtemp(prefix="lt-check-")
os.environ["LT_DATA_DIR"] = TMP_DIR
# 备份也别落在项目里：以前每次跑检查都往真实 backups/ 塞一对包
os.environ["LT_BACKUP_DIR"] = os.path.join(TMP_DIR, "backups")
# 日志同理。自检会造 gpt-4o、百万 token 这类假事件，混进真实 logs/
# 之后出事复盘 grep 到的全是噪声。
os.environ["LT_LOG_DIR"] = os.path.join(TMP_DIR, "logs")

import lt  # noqa: E402  必须在设置数据目录之后导入
import threading  # noqa: E402
import rp.api as rp_api  # noqa: E402
import rp.characters as rp_characters  # noqa: E402
import rp.config as rp_config
import rp.speech as rp_speech  # noqa: E402
import rp.context as rp_context  # noqa: E402
import rp.llm as rp_llm  # noqa: E402
import rp.metrics as rp_metrics  # noqa: E402
import rp.prompts as rp_prompts  # noqa: E402
import rp.storage as rp_storage  # noqa: E402
import rp.stories as rp_stories
import rp.covers as rp_covers  # noqa: E402
import rp.snapshots as rp_snapshots  # noqa: E402
import rp.memory as rp_memory  # noqa: E402
import rp.cards as rp_cards  # noqa: E402

FAILED = []

def _png_chunk(kind, data):
    import struct
    import zlib
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))

def _png_text_chunk(keyword, text, method="tEXt"):
    """造一个 chara 文本块；text 是已经 base64 过的正文。"""
    import zlib
    raw = text if isinstance(text, bytes) else text.encode("utf-8")
    key = keyword.encode("ascii")
    if method == "tEXt":
        payload = key + b"\0" + raw
    elif method == "zTXt":
        payload = key + b"\0\0" + zlib.compress(raw)
    elif method == "iTXt":
        # 压缩标志=1、压缩方式=0，语言和翻译关键字都留空
        payload = key + b"\0\x01\x00\0\0" + zlib.compress(raw)
    else:
        raise ValueError(method)
    return _png_chunk(method.encode("ascii"), payload)

def _png_card(card, keyword="chara", method="tEXt"):
    """造一张最小 PNG 角色卡：一个文本块 + IEND，用来测 PNG 解析。"""
    import base64
    text = base64.b64encode(json.dumps(card, ensure_ascii=False).encode("utf-8"))
    return (b"\x89PNG\r\n\x1a\n" + _png_text_chunk(keyword, text, method)
            + _png_chunk(b"IEND", b""))

def check(name, ok, detail=""):
    where = ""
    if not ok:
        try:
            where = " (check.py:%d)" % sys._getframe(1).f_lineno
        except Exception:
            where = ""
    print(("PASS " if ok else "FAIL ") + name + where
          + ((" :: " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILED.append(name + where)


def _wait_until(pred, timeout=5.0, step=0.02):
    """轮询到条件成立或超时；并发行为测试用它等后台线程落盘。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def _sse_events(resp):
    out = []
    for _ln in resp.get_data(as_text=True).splitlines():
        if _ln.startswith("data: "):
            try:
                out.append(json.loads(_ln[6:]))
            except json.JSONDecodeError:
                pass
    return out


MODE = {"kind": "error"}
TURN_TEXT = (
    "【旁白】雨还在下，走廊的灯闪了一下。\n"
    "【甲】他把伞收起来，靠在门边。\n"
    "【庚】这是抢话，必须被丢掉。\n"
    '【新角色】{"name":"庚","role":"房东，耳朵很尖","relation":"住在楼下"}\n'
    '【变化】{"name":"甲","change":"开始怀疑有人跟踪"}'
)


TURN_LORE = TURN_TEXT + chr(10) +     '【新词条】{"keys":"旧钟楼","content":"城里的钟楼。"}'

def fake_completion_events(messages, base_temp=0.8, max_attempts=3, min_chars=0,
                           extra=None, validate=None, with_reasoning=False, **kw):
    if MODE["kind"] == "final":
        text = TURN_LORE if MODE.get("lore") else TURN_TEXT
        yield {"type": "final", "text": text, "attempts": 1,
               "reasoning": "先看清现场。"}
        return
    yield {"type": "error", "attempts": 1, "message": "离线自检不调用模型", "raw": ""}

def fake_model_text(messages, temperature=0.8, **kw):
    """状态补全走的是 model_text 这条路，跟主生成不是同一个函数。

    不 patch 它，自检里每次落一回轮次都会真打一次外网。
    """
    return '{"changes":[]}'

def main():
    # 路由模块用的是自己命名空间里的名字，patch 在这一层才生效
    rp_api.completion_events = fake_completion_events
    lt.completion_events = fake_completion_events
    rp_characters.model_text = fake_model_text
    # 自检不连本机 Ollama：模型列表走固定假数据，任何 GET 都直接失败。
    _offline_models = ["dmtx/qwen3.5-9b-abliterated:latest", "qwen3.5:9b"]
    rp_api.list_local_models = lambda timeout=8: list(_offline_models)
    rp_config.list_local_models = rp_api.list_local_models
    _net_gets = []
    def _forbid_get(*args, **kwargs):
        _net_gets.append(args[0] if args else kwargs.get("url") or "")
        raise AssertionError("自检不允许访问网络")
    rp_config.requests.get = _forbid_get
    client = lt.app.test_client()
    # 写接口只收 application/json（防跨站表单）。测试里嵌一个默认头，
    # 省得三四十处 client.delete(...) / client.post(url) 逐个补 json。
    client.environ_base = {"CONTENT_TYPE": "application/json"}
    _home = client.get("/")
    check("首页能打开", _home.status_code == 200 and len(_home.data) > 100,
          str(_home.status_code))

    # 0. 模式与可配参数
    check("默认是一般模式", rp_config.mode_of() == "normal", rp_config.mode_of())
    check("默认角色上限是 4 个",
          rp_config.writing()["max_characters"] == 4, rp_config.writing())
    rp_config.save_writing({"max_characters": 99, "line_min": 5, "keep_recent": 999},
                           persist=False)
    clamped = rp_config.writing()
    check("写作参数越界被夹紧",
          clamped["max_characters"] == 10 and clamped["line_min"] == 10
          and clamped["keep_recent"] == 60, clamped)
    rp_config.save_writing({"max_characters": 4, "line_min": 120, "keep_recent": 16},
                           persist=False)

    # 后续用例都走角色扮演路径
    rp_config.save_mode("rp", persist=False)

    # 1. 会话创建与上下文统计
    created = client.post("/api/sessions", json={}).get_json()
    sid = created["id"]
    check("创建会话返回完整上下文统计",
          created["context"]["limit"] == lt.MAX_CONTEXT_TOKENS
          and created["context"]["keep_recent"] == lt.KEEP_RECENT_MESSAGES,
          created.get("context"))

    client.put("/api/sessions/" + sid, json={
        "ai_name": "甲", "ai_role": "沉默的警察",
        "world": "雨夜小城", "opening": "雨水敲打着窗。",
    })
    sess = client.get("/api/sessions/" + sid).get_json()
    check("开场白落成第一条助手消息",
          [m["role"] for m in sess["messages"]] == ["assistant"],
          sess["messages"])
    check("上下文用量与实际内容一致",
          sess["context"]["used"] == rp_context.total_tokens(sess),
          (sess["context"]["used"], rp_context.total_tokens(sess)))

    # 2. 回归：消息列表为空时，首条用户消息必须落盘
    empty = client.post("/api/sessions", json={}).get_json()
    empty_sid = empty["id"]
    check("新会话消息为空", empty["messages"] == [], empty["messages"])
    resp = client.post("/api/chat", json={"session_id": empty_sid, "message": "第一句"})
    body = resp.get_data(as_text=True)
    check("模型失败时仍返回 error 事件", '"type": "error"' in body, body[:200])
    after = client.get("/api/sessions/" + empty_sid).get_json()
    check("首条用户消息不丢失",
          [m["content"] for m in after["messages"]] == ["第一句"],
          after["messages"])
    check("失败后保留重试入口所需的消息", after["messages"][-1]["role"] == "user")

    # 3. 重试同一句不重复插入
    client.post("/api/chat", json={"session_id": empty_sid, "message": "第一句", "retry": True})
    after2 = client.get("/api/sessions/" + empty_sid).get_json()
    check("重试不重复插入用户消息",
          [m["content"] for m in after2["messages"]].count("第一句") == 1,
          after2["messages"])

    # 4. 模型配置：校验与密钥不外泄
    listed = [p["id"] for p in client.get("/api/models").get_json()["providers"]]
    check("未配置的云端不出现在可选模型里",
          listed == ["ollama"] or "deepseek" not in listed, listed)
    blocked = client.post("/api/model", json={"provider": "deepseek", "model": "deepseek-chat"})
    check("切到未配置的云端被拒绝", blocked.status_code == 400, blocked.get_json())

    ok = client.post("/api/model", json={"provider": "ollama", "model": "qwen3.5:9b"})
    check("切换本地模型成功", ok.status_code == 200, ok.get_json())
    bad = client.post("/api/model", json={"provider": "nope", "model": "x"})
    check("未知提供方被拒绝", bad.status_code == 400, bad.get_json())

    saved = client.post("/api/providers/deepseek", json={
        "base_url": "https://api.deepseek.com/v1",
        "models": "deepseek-chat,deepseek-reasoner",
        "api_key": "sk-offline-test",
    }).get_json()
    check("云端提供方保存后标记已配置", saved["has_key"] is True, saved)
    check("接口不回显 API Key", "sk-offline-test" not in json.dumps(saved), saved)

    providers = client.get("/api/providers").get_json()
    deepseek = [p for p in providers if p["id"] == "deepseek"][0]
    check("提供方列表不泄露 Key", "sk-offline-test" not in json.dumps(providers))
    check("云端模型名已保存", "deepseek-chat" in deepseek["models"], deepseek)

    listed2 = [p["id"] for p in client.get("/api/models").get_json()["providers"]]
    check("配置后云端进入可选列表", "deepseek" in listed2, listed2)

    client.post("/api/providers/deepseek", json={"clear_key": True})
    listed3 = [p["id"] for p in client.get("/api/models").get_json()["providers"]]
    check("清除 Key 后云端退出可选列表", "deepseek" not in listed3, listed3)

    # 5. 清空会话重置压缩统计
    client.post("/api/sessions/" + sid + "/clear")
    cleared = client.get("/api/sessions/" + sid).get_json()
    check("清空后消息与前情提要归零",
          cleared["messages"] == [] and cleared["summary"] == "",
          cleared["messages"])

    # 6. 旁白 / 单角色发言 / 轮换 / 新角色 / 设定演进
    parsed = lt.parse_turn(TURN_TEXT, "甲")
    check("旁白与台词分开", parsed["narrator"].startswith("雨还在下")
          and parsed["line"].startswith("他把伞"), parsed)
    check("越权发言被丢弃", "抢话" not in parsed["line"], parsed["line"])
    check("新角色与变化被解析",
          parsed["new_character"]["name"] == "庚"
          and parsed["updates"][0]["name"] == "甲", parsed)
    check("无标记输出整段归给发言人",
          lt.parse_turn("他点了点头。", "甲")["line"] == "他点了点头。")

    story = client.post("/api/sessions", json={}).get_json()
    story_sid = story["id"]
    client.put("/api/sessions/" + story_sid, json={"ai_name": "甲", "ai_role": "沉默的警察"})
    MODE["kind"] = "final"

    client.post("/api/chat", json={"session_id": story_sid, "message": "我回来了"}).get_data(as_text=True)
    after_turn = client.get("/api/sessions/" + story_sid).get_json()
    last = after_turn["messages"][-1]
    check("落盘的助手消息带说话人", last["speaker"] == "甲", last)
    check("落盘的助手消息带旁白", last.get("narrator", "").startswith("雨还在下"), last)
    check("落盘内容不含抢话段落", "抢话" not in last["content"], last["content"])
    check("模型的思考跟着助手消息存下来",
          last.get("reasoning") == "先看清现场。", last.get("reasoning"))
    check("思考不进上下文",
          all("先看清现场" not in (m.get("content") or "")
              for m in rp_prompts.build_messages(after_turn)))
    names = [c["name"] for c in after_turn["characters"]]
    check("新角色已加入角色表", "庚" in names, names)
    shen = [c for c in after_turn["characters"] if c["name"] == "甲"][0]
    check("角色设定随进展更新", shen["state"] == "开始怀疑有人跟踪", shen)
    check("回合数推进", after_turn["turn"] == 1, after_turn["turn"])

    # 用户对角色表有最终决定权
    edited = client.put("/api/sessions/" + story_sid, json={
        "characters": [
            {"name": "甲", "role": "刑警"},
            {"name": "庚", "role": "房东"},
            {"name": "阿岚", "role": "线人"},
        ]
    }).get_json()
    check("用户可以新增角色", [c["name"] for c in edited["characters"]]
          == ["甲", "庚", "阿岚"], edited["characters"])

    removed = client.put("/api/sessions/" + story_sid, json={
        "characters": [{"name": "甲", "role": "刑警"}]
    }).get_json()
    check("用户可以删除角色",
          [c["name"] for c in removed["characters"]] == ["甲"], removed["characters"])

    kept = client.put("/api/sessions/" + story_sid, json={
        "characters": [{"name": "甲", "role": "刑警，旧城区长大"}]
    }).get_json()
    check("用户改的人设被保留",
          kept["characters"][0]["role"] == "刑警，旧城区长大", kept["characters"])

    # AI 引入同名角色时，不能覆盖用户写的人设
    lt.upsert_character(kept, {"name": "甲", "role": "其实是鬼", "change": "伤了一条腿"})
    check("AI 不会改写用户的人设",
          kept["characters"][0]["role"] == "刑警，旧城区长大", kept["characters"][0])
    check("AI 只推进状态",
          kept["characters"][0]["state"] == "伤了一条腿", kept["characters"][0])

    # 第二回合必须换人说话
    # 圆桌式后不再由代码指定单一发言人
    check("不再按轮次指定发言人", lt.next_speaker(after_turn) == "",
          lt.next_speaker(after_turn))
    check("角色数不超过上限", len(after_turn["characters"]) <= rp_config.writing()["max_characters"])

    # 7. 模式切换：一般模式由系统叙述，不分配发言人
    rp_config.save_mode("normal", persist=False)
    plain = client.post("/api/sessions", json={}).get_json()
    plain_sid = plain["id"]
    client.put("/api/sessions/" + plain_sid, json={
        "ai_name": "甲", "ai_role": "沉默的警察", "world": "雨夜小城",
        "characters": [{"name": "甲", "role": "沉默的警察"},
                       {"name": "庚", "role": "房东"}],
    })
    plain_sess = client.get("/api/sessions/" + plain_sid).get_json()
    check("一般模式没有发言人",
          rp_characters.next_speaker(plain_sess) == "",
          rp_characters.next_speaker(plain_sess))
    turn = rp_characters.parse_turn("雨还在下。\n【甲】他把伞收起来。", "")
    check("一般模式整段算叙述",
          turn["narrator"].startswith("雨还在下") and not turn["lines"], turn)

    MODE["kind"] = "final"
    plain_resp = client.post("/api/chat", json={"session_id": plain_sid, "message": "我推门进去。"})
    plain_body = plain_resp.get_data(as_text=True)   # 流式响应必须读完才会真正生成
    psess = client.get("/api/sessions/" + plain_sid).get_json()
    last_plain = psess["messages"][-1]
    check("一般模式落盘为系统消息",
          last_plain["role"] == "assistant" and not last_plain.get("speaker")
          and bool(last_plain.get("narrator")),
          (last_plain, plain_body[:160]))

    # 8b. 候选回复（swipes）：旧回复留在会话里，成功后合并，失败不丢旧版
    _sw = rp_storage.new_session("候选测试")
    _sw["mode"] = "rp"
    _sw["user_name"] = "我"
    _sw["characters"] = [{"name": "甲", "role": "旧城守夜人", "state": "站着", "history": []}]
    _sw["messages"] = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "旧回复", "speaker": "甲", "turn": 1,
         "snap": {"status": {"present": ["甲"]}, "states": {"甲": "站着"}, "names": ["甲"]}},
    ]
    _sw["turn"] = 1
    rp_storage.save_session(_sw)
    _sw_mode = MODE["kind"]
    MODE["kind"] = "final"
    _sw_ok = client.post("/api/chat", json={
        "session_id": _sw["id"], "message": "你好", "swipe": True,
    })
    _sw_ok.get_data(as_text=True)
    _sw_after = client.get("/api/sessions/" + _sw["id"]).get_json()
    _sw_msgs = _sw_after.get("messages") or []
    _sw_last = _sw_msgs[-1] if _sw_msgs else {}
    check("换候选不新增消息，旧版和新版并到同一条",
          len(_sw_msgs) == 2 and len(_sw_last.get("swipes") or []) == 2
          and (_sw_last["swipes"][0].get("content") or "") == "旧回复"
          and _sw_last.get("swipe") == 1
          and (_sw_last.get("content") or "") != "旧回复"
          and "pending_swipes" not in _sw_after,
          str(_sw_last)[:200])

    _sw_sel = client.post("/api/sessions/" + _sw["id"] + "/swipe",
                          json={"index": 1, "to": 0})
    _sw_sel_body = _sw_sel.get_json() or {}
    _sw_sel_last = (_sw_sel_body.get("messages") or [{}])[-1]
    check("切换候选会换回对应正文",
          _sw_sel.status_code == 200
          and _sw_sel_last.get("content") == "旧回复"
          and _sw_sel_last.get("swipe") == 0
          and (_sw_sel_last.get("swipes") or [{}])[1].get("content", "") != "旧回复",
          str(_sw_sel.status_code) + " " + str(_sw_sel_last)[:200])

    _sw_fail = rp_storage.new_session("候选失败测试")
    _sw_fail["mode"] = "rp"
    _sw_fail["characters"] = [{"name": "甲", "role": "旧城守夜人", "state": "", "history": []}]
    _sw_fail["messages"] = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "旧回复", "speaker": "甲", "turn": 1},
    ]
    _sw_fail["turn"] = 1
    rp_storage.save_session(_sw_fail)
    MODE["kind"] = "error"
    _sw_fail_resp = client.post("/api/chat", json={
        "session_id": _sw_fail["id"], "message": "你好", "swipe": True,
    })
    _sw_fail_resp.get_data(as_text=True)
    _sw_fail_after = client.get("/api/sessions/" + _sw_fail["id"]).get_json()
    _sw_fail_msgs = _sw_fail_after.get("messages") or []
    check("换候选失败不删旧回复",
          len(_sw_fail_msgs) == 2
          and (_sw_fail_msgs[-1].get("content") or "") == "旧回复"
          and not (_sw_fail_msgs[-1].get("swipes") or []),
          str(_sw_fail_after)[:200])
    MODE["kind"] = _sw_mode

    rules_plain = rp_prompts.build_rules("我", "normal", "甲、庚")
    check("一般模式提示词是叙述者口吻",
          "叙述者" in rules_plain and "你这一轮演的就是" not in rules_plain,
          rules_plain[:80])
    rules_rp = rp_prompts.build_rules("我", "rp", "甲")
    check("角色扮演提示词要求在场角色各自发言",
          "各写一段" in rules_rp and "旁白" in rules_rp, rules_rp[:90])
    rp_config.save_mode("rp", persist=False)

    # 8. 模式固定在会话上；故事能复用开多局
    rp_config.save_mode("normal", persist=False)
    fresh = client.post("/api/sessions", json={}).get_json()
    check("新对话带自己的模式", fresh["mode"] == "normal", fresh.get("mode"))
    check("新对话自动绑定一个故事", bool(fresh.get("story_id")), fresh.get("story_id"))

    saved = client.put("/api/sessions/" + fresh["id"], json={
        "title": "雨夜旧城", "user_name": "我", "user_role": "记者",
        "world": "雨夜", "opening": "雨落下来。",
        "characters": [{"name": "甲", "role": "守灯人"},
                       {"name": "庚", "role": "房东"}],
        "mode": "rp",
    }).get_json()
    check("模式改为扮演后固定在这个对话",
          saved["mode"] == "rp", saved.get("mode"))
    check("第一个角色就是 AI 角色",
          saved["ai_name"] == "甲" and saved["ai_role"] == "守灯人",
          (saved.get("ai_name"), saved.get("ai_role")))

    # 模板是独立一层：想让新局带上设定，得显式改模板，改对话不会写回去
    client.put("/api/stories/" + saved["story_id"], json={
        "title": saved["title"], "user_name": saved["user_name"],
        "user_role": saved["user_role"], "world": saved["world"],
        "rules": saved["rules"], "opening": saved["opening"],
        "characters": saved["characters"],
    })
    second = client.post("/api/sessions", json={"story_id": saved["story_id"]}).get_json()
    check("同一故事开新局沿用设定",
          [c["name"] for c in second["characters"]] == ["甲", "庚"]
          and second["world"] == "雨夜" and second["user_name"] == "我",
          second.get("characters"))
    check("新局只带开场，不带旧对话",
          [m["role"] for m in second["messages"]] == ["assistant"],
          second.get("messages"))
    check("新局用自己的模式", second["mode"] == "normal", second.get("mode"))
    stories = client.get("/api/stories").get_json()
    mine = [s for s in stories if s["id"] == saved["story_id"]]
    check("故事列表记录开过几局", bool(mine) and mine[0]["runs"] == 2, stories)

    # 9b. 新建对话可以让 AI 按设定写开场白，而不是照搬设定里那句
    auto_story = client.post("/api/stories", json={}).get_json()
    client.put("/api/stories/" + auto_story["id"], json={
        "title": "自动开场", "opening": "【旁白】雨夜。\n【甲】他点头。",
        "world": "雨夜", "characters": [{"name": "甲", "role": "守灯人"}],
        "user_name": "我", "user_role": "记者",
    })
    seeded = client.post("/api/sessions", json={"story_id": auto_story["id"], "mode": "rp"}).get_json()
    check("不选自动开场时照旧用设定的开场白",
          [m.get("role") for m in seeded.get("messages") or []] == ["assistant"],
          seeded.get("messages"))
    auto = client.post("/api/sessions", json={
        "story_id": auto_story["id"], "mode": "rp", "auto_opening": True,
    }).get_json()
    check("选自动开场时先不放设定里的开场白",
          (auto.get("messages") or []) == [] and (auto.get("opening") or "") == "",
          (auto.get("messages"), auto.get("opening")))
    MODE["kind"] = "final"
    client.post("/api/sessions/" + auto["id"] + "/opening", json={}).get_data(as_text=True)
    auto_done = client.get("/api/sessions/" + auto["id"]).get_json()
    check("自动开场写完落在第一条消息和 opening 上",
          [m.get("role") for m in auto_done.get("messages") or []][:1] == ["assistant"]
          and "雨还在下" in ((auto_done.get("messages") or [{}])[0].get("narrator") or "")
          and bool(auto_done.get("opening")),
          (auto_done.get("messages"), auto_done.get("opening")))

    # 9c. 我的身份库：
    _pp = client.post("/api/personas", json={
        "name": "林晚", "role": "夜班护士", "state": "好感度：40/100",
        "voice": "female_1", "style": "温柔",
    }).get_json().get("personas") or []
    check("身份能存进库", any(p.get("name") == "林晚" for p in _pp), _pp)
    _pp_get = client.get("/api/personas")
    check("身份库路由能列出刚存的身份",
          _pp_get.status_code == 200
          and any(p.get("name") == "林晚"
                  for p in (_pp_get.get_json() or {}).get("personas") or []),
          str(_pp_get.get_json())[:160])
    _pp2 = client.post("/api/personas", json={
        "name": "林晚", "role": "夜班护士（改）", "state": "", "voice": "", "style": "",
    }).get_json().get("personas") or []
    _same = [p for p in _pp2 if p.get("name") == "林晚"]
    check("同名身份是覆盖不是重复",
          len(_same) == 1 and _same[0].get("role") == "夜班护士（改）", _same)
    _conf_people = [p.get("name") for p in
                    (client.get("/api/config").get_json().get("personas") or [])]
    check("配置接口带身份库", "林晚" in _conf_people, _conf_people)
    _empty_p = client.post("/api/personas", json={"name": "  "})
    check("名字空的身份存不进去", _empty_p.status_code == 400, _empty_p.status_code)
    _del_p = client.delete("/api/personas/" + urllib.parse.quote("林晚")).get_json()
    check("身份能删掉",
          not any(p.get("name") == "林晚" for p in (_del_p.get("personas") or [])), _del_p)

    # 9. 状态面板：剥离、解析、注入
    status_text = ('【旁白】雨还在下。\n【甲】他收起伞。\n'
                   '<StatusBlock>{"location":"酒馆","time":"深夜",'
                   '"relations":"互相试探","items":["伞","旧钥匙"],'
                   '"goal":"问清来意"}</StatusBlock>')
    st_turn = rp_characters.parse_turn(status_text, "甲")
    check("状态块从正文里剥离",
          "StatusBlock" not in st_turn["line"]
          and "StatusBlock" not in st_turn["narrator"], st_turn)
    check("状态块解析成结构化数据",
          st_turn["status"]["location"] == "酒馆"
          and st_turn["status"]["items"] == "伞，旧钥匙"
          and st_turn["status"]["goal"] == "问清来意", st_turn["status"])

    with_status = dict(saved)
    with_status["status"] = st_turn["status"]
    prompt = rp_prompts.build_system_prompt(with_status, "甲")
    check("上一轮状态注入下一轮提示词",
          "【此刻的处境】" in prompt and "问清来意" in prompt, prompt[-160:])

    # 10. 消息控制权：重写、就地编辑、分叉
    edit_sess = client.post("/api/sessions", json={}).get_json()
    esid = edit_sess["id"]
    raw = rp_storage.load_session(esid)
    raw["messages"] = [
        {"role": "user", "content": "第一句"},
        {"role": "assistant", "content": "第一答", "speaker": "甲"},
        {"role": "user", "content": "第二句"},
        {"role": "assistant", "content": "第二答", "speaker": "甲"},
    ]
    rp_storage.save_session(raw)

    rewound = client.post("/api/sessions/" + esid + "/rewind",
                          json={"index": 3}).get_json()
    check("重写会砍掉这条及之后", 
          [m["content"] for m in rewound["messages"]] == ["第一句", "第一答", "第二句"],
          [m["content"] for m in rewound["messages"]])

    edited = client.put("/api/sessions/" + esid + "/message",
                        json={"index": 0, "content": "改过的第一句"}).get_json()
    check("消息可以就地编辑",
          edited["messages"][0]["content"] == "改过的第一句", edited["messages"][0])

    forked = client.post("/api/sessions/" + esid + "/branch", json={"index": 1}).get_json()
    check("分叉出独立的新对话",
          forked["id"] != esid and len(forked["messages"]) == 2
          and forked["messages"][1]["content"] == "第一答",
          [m["content"] for m in forked["messages"]])
    check("分叉带上设定且不动原对话",
          bool(forked.get("story_id"))
          and len(client.get("/api/sessions/" + esid).get_json()["messages"]) == 3,
          forked.get("story_id"))

    # 11. 世界书：只注入命中关键词的条目
    lore_sess = dict(saved)
    lore_sess["lore"] = [
        {"keys": "某酒馆,酒馆", "content": "某酒馆的老板只收旧币。"},
        {"keys": "遗迹", "content": "遗迹在城北，夜里会浮起来。"},
    ]
    lore_sess["messages"] = [{"role": "user", "content": "我推开酒馆的门"}]
    hit_msgs = rp_prompts.build_messages(lore_sess, "甲")
    check("提到关键词才注入世界书",
          "某酒馆的老板只收旧币" in hit_msgs[0]["content"]
          and "遗迹在城北" not in hit_msgs[0]["content"],
          hit_msgs[0]["content"][:80])
    lore_sess["messages"] = [{"role": "user", "content": "外面还在下雨"}]
    calm_msgs = rp_prompts.build_messages(lore_sess, "甲")
    check("没提到就不塞世界书",
          all("某酒馆的老板只收旧币" not in (m.get("content") or "") for m in calm_msgs),
          len(calm_msgs))

    saved_lore = client.put("/api/sessions/" + fresh["id"], json={
        "lore": [{"keys": "酒馆", "content": "老板只收旧币。"}],
    }).get_json()
    check("世界书会随设定保存", saved_lore["lore"][0]["content"] == "老板只收旧币。",
          saved_lore.get("lore"))
    story_after = client.get("/api/sessions/" + fresh["id"]).get_json()["story"]
    # 以前这里会把对话的世界书也写进故事模板；现在故事只能在故事视图里改
    check("世界书不再同步进故事模板",
          not (story_after or {}).get("lore"),
          (story_after or {}).get("lore"))

    # 12b. 世界书：递归、预算、优先级、注入位置
    _lore_rec = json.loads(json.dumps(saved))
    _lore_rec["lore"] = [
        {"keys": "酒馆", "content": "酒馆后巷有座钟楼。"},
        {"keys": "钟楼", "content": "钟楼里藏着旧钟。"},
        {"keys": "遗迹", "content": "遗迹在城北。"},
    ]
    _rec_hits = rp_prompts.lore_hits(_lore_rec, "我推开酒馆的门")
    check("世界书递归带出二级词条",
          any("钟楼里藏着旧钟" in h["content"] for h in _rec_hits)
          and not any("遗迹在城北" in h["content"] for h in _rec_hits),
          str([h["content"][:10] for h in _rec_hits]))

    _old_ctx_limit = rp_config.writing()["context_limit"]
    try:
        rp_config.save_writing({"context_limit": 2000}, persist=False)
        _lore_bdg = json.loads(json.dumps(saved))
        _lore_bdg["lore"] = [
            {"keys": "甲", "content": "低" * 400, "order": 0},
            {"keys": "甲", "content": "高" * 400, "order": 9},
        ]
        _bdg_hits = rp_prompts.lore_hits(_lore_bdg, "甲")
        check("世界书按上下文预算截断，优先留 order 大的",
              len(_bdg_hits) == 1 and _bdg_hits[0]["content"].startswith("高"),
              str([(h["content"][0], h["order"]) for h in _bdg_hits]))
    finally:
        rp_config.save_writing({"context_limit": _old_ctx_limit}, persist=False)

    _lore_dp = json.loads(json.dumps(saved))
    _lore_dp["mode"] = "rp"
    _lore_dp["turn"] = 0
    _lore_dp["lore"] = [
        {"keys": "问", "content": "顶部条目。"},
        {"keys": "问", "content": "倒数第一前。", "depth": 1},
        {"keys": "问", "content": "倒数第二前。", "depth": 2},
    ]
    _lore_dp["messages"] = [
        {"role": "user", "content": "一问"},
        {"role": "assistant", "content": "一答", "speaker": "甲"},
        {"role": "user", "content": "二问"},
        {"role": "assistant", "content": "二答", "speaker": "甲"},
        {"role": "user", "content": "三问"},
    ]
    _dp_msgs = rp_prompts.build_messages(_lore_dp, "甲")
    _dp_at = lambda text: next((i for i, m in enumerate(_dp_msgs)
                                if text in (m.get("content") or "")), -1)
    _i_top = _dp_at("顶部条目")
    _i_d2 = _dp_at("倒数第二前")
    _i_d1 = _dp_at("倒数第一前")
    check("世界书 depth=0 仍在最前", _i_top == 0, str(_i_top))
    check("世界书 depth=1 紧挨最后一条用户消息之前",
          _i_d1 == len(_dp_msgs) - 2 and _dp_msgs[-1].get("role") == "user"
          and "三问" in (_dp_msgs[-1].get("content") or ""),
          str((_i_d1, len(_dp_msgs), _dp_msgs[-1].get("content", "")[:20])))
    check("世界书 depth=2 插在倒数第二条消息前",
          0 < _i_d2 < _i_d1 and "二答" in (_dp_msgs[_i_d2 + 1].get("content") or ""),
          str((_i_d2, _dp_msgs[_i_d2 + 1].get("content", "")[:20])))

    _lore_api = client.put("/api/sessions/" + fresh["id"], json={
        "lore": [{"keys": "测试", "content": "内容", "order": "5", "depth": "99"}],
    }).get_json()
    _saved_lore = (_lore_api.get("lore") or [{}])[0]
    check("世界书 order/depth 随设定保存并被夹到范围",
          _saved_lore.get("order") == 5 and _saved_lore.get("depth") == 20,
          str(_saved_lore))

    # 12c. 故事导入导出：导出的 JSON 能再导入，坏文件不建故事
    _exp_story = rp_stories.new_story("导出测试故事")
    rp_stories.update_from(_exp_story, {
        "title": "导出测试故事",
        "user_name": "我",
        "user_role": "夜班护士，手上有一道旧疤。",
        "world": "旧城，常年下雨。",
        "rules": "别写太长。",
        "opening": "门开了。",
        "user_fields": "当前好感度",
        "user_state": "当前好感度：30/100",
        "characters": [{"name": "甲", "role": "守夜人", "state": "站着",
                        "voice": "低沉", "style": "克制", "history": ["伤了一条腿"]}],
        "lore": [{"keys": "钟楼", "content": "午夜会响。", "order": 7, "depth": 2}],
    })
    rp_stories.save_story(_exp_story)
    _story_exp = client.get("/api/stories/" + _exp_story["id"] + "/export.json")
    _story_payload = _story_exp.get_json() or {}
    check("故事能导出成可再导入的 JSON",
          _story_exp.status_code == 200
          and _story_payload.get("kind") == "daimian-story"
          and _story_payload.get("title") == "导出测试故事"
          and _story_payload.get("user_role") == "夜班护士，手上有一道旧疤。"
          and _story_payload.get("world") == "旧城，常年下雨。"
          and (_story_payload.get("characters") or [{}])[0].get("name") == "甲"
          and (_story_payload.get("lore") or [{}])[0].get("order") == 7
          and "cover" not in _story_payload,
          str(_story_exp.status_code) + " " + str(_story_payload)[:200])
    check("故事导出带下载文件名",
          "attachment" in (_story_exp.headers.get("Content-Disposition") or "")
          and _story_exp.headers.get("Content-Disposition", "").endswith(".json"),
          _story_exp.headers.get("Content-Disposition"))
    _st_data = _story_payload.get("data") or {}
    _st_book = _st_data.get("character_book") or {}
    check("故事导出同时是 SillyTavern V2 角色卡",
          _story_payload.get("spec") == "chara_card_v2"
          and _story_payload.get("spec_version") == "2.0"
          and _st_data.get("name") == "甲"
          and _st_data.get("first_mes") == "门开了。"
          and isinstance(_st_book.get("extensions"), dict)
          and (_st_book.get("entries") or [{}])[0].get("keys") == ["钟楼"],
          str(_st_data)[:200])
    _st_required = {"name", "description", "personality", "scenario", "first_mes",
                     "mes_example", "creator_notes", "system_prompt",
                     "post_history_instructions", "alternate_greetings",
                     "character_book", "tags", "creator", "character_version",
                     "extensions"}
    check("SillyTavern V2 必需字段齐全", _st_required <= set(_st_data))
    _st_parsed = rp_cards.parse_card(
        json.dumps(_story_payload, ensure_ascii=False).encode("utf-8"), "story.json")
    check("导出的故事 JSON 能被角色卡解析器接回",
          _st_parsed["name"] == "甲" and _st_parsed["format"] == "v2",
          str((_st_parsed.get("name"), _st_parsed.get("format"))))

    _story_imp = client.post("/api/stories/import", json=_story_payload)
    _story_imp_body = _story_imp.get_json() or {}
    check("故事导入新建一份并保留设定 / 角色 / 世界书",
          _story_imp.status_code == 201
          and _story_imp_body.get("id") != _exp_story["id"]
          and _story_imp_body.get("title") == "导出测试故事"
          and _story_imp_body.get("user_state") == "当前好感度：30/100"
          and (_story_imp_body.get("characters") or [{}])[0].get("name") == "甲"
          and (_story_imp_body.get("characters") or [{}])[0].get("voice") == "低沉"
          and (_story_imp_body.get("lore") or [{}])[0].get("depth") == 2,
          str(_story_imp.status_code) + " " + str(_story_imp_body)[:200])
    check("导入的故事出现在列表里",
          any(s.get("id") == _story_imp_body.get("id")
              for s in client.get("/api/stories").get_json()),
          str(_story_imp_body.get("id")))

    _story_bad = client.post("/api/stories/import", json={"hello": "world"})
    check("不是故事文件时返回 400",
          _story_bad.status_code == 400
          and "故事文件" in ((_story_bad.get_json() or {}).get("error") or ""),
          str(_story_bad.status_code) + " " + str(_story_bad.get_json())[:120])
    _story_bad_type = client.post("/api/stories/import", json={
        "kind": "daimian-story", "version": 1, "characters": "不是数组"})
    check("故事文件字段类型不对时返回 400",
          _story_bad_type.status_code == 400,
          str(_story_bad_type.status_code))

    # 12d. 角色卡导入：V1 / V2 解析、PNG chara 块、路由、话痨值与坏文件
    _card_v2 = {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {
            "name": "艾莉",
            "description": "守夜人，住在钟楼下面。",
            "personality": "寡言",
            "scenario": "雨夜旧城，钟楼会在午夜敲响。",
            "first_mes": "【艾莉】雨还没停。",
            "system_prompt": "保持冷硬、克制的文风。",
            "post_history_instructions": "别替用户做决定。",
            "alternate_greetings": ["另一句开场，不该被导入。"],
            "extensions": {"talkativeness": 0.8},
            "character_book": {"entries": [
                {"keys": ["钟楼", "旧钟"],
                 "content": "钟楼会在午夜响，没人知道是谁敲的。",
                 "enabled": True, "insertion_order": 7},
                {"keys": [], "content": "世上没有神。", "enabled": True},
                {"keys": ["遗物"], "content": "已经删掉的设定。", "enabled": False},
            ]},
        },
    }
    _card = rp_cards.parse_card(
        json.dumps(_card_v2, ensure_ascii=False).encode("utf-8"), "night.json")
    _draft = rp_cards.card_to_story(_card)
    _role = _draft["characters"][0]["role"]
    check("角色卡 V2 解出名称与版本",
          _card["name"] == "艾莉" and _card["format"] == "v2",
          str((_card.get("name"), _card.get("format"))))
    check("角色卡映射到人设 / 世界 / 开场 / 世界书",
          _draft["title"] == "艾莉"
          and _draft["characters"][0]["name"] == "艾莉"
          and "守夜人" in _role and "性格：寡言" in _role
          and "雨夜旧城" in _draft["world"]
          and "【角色卡系统说明】" in _draft["world"]
          and "【回复前提醒】" in _draft["world"]
          and "【常驻设定】" in _draft["world"]
          and _draft["opening"].startswith("【艾莉】")
          and _draft["lore"][0]["keys"] == "钟楼,旧钟"
          and _draft["lore"][0]["order"] == 7,
          str(_draft)[:200])
    check("角色卡话痨值按 0~1 比例映射",
          _draft["characters"][0].get("talkativeness") == 80,
          str(_draft["characters"][0].get("talkativeness")))
    _v1 = rp_cards.parse_card(
        json.dumps({"name": "旧卡", "description": "旧时代角色", "first_mes": "你好"}).encode("utf-8"),
        "old.json")
    check("角色卡兼容 V1 平铺 JSON",
          _v1["name"] == "旧卡" and _v1["format"] == "v1", str(_v1.get("format")))
    check("角色卡没写话痨值时用默认",
          rp_cards.card_to_story(_v1)["characters"][0].get("talkativeness") == 50)

    _png = _png_card(_card_v2)
    _png_card_data = rp_cards.parse_card(_png, "night.png")
    check("角色卡能从 PNG 的 chara 块解出",
          _png_card_data["name"] == "艾莉" and _png_card_data["format"] == "v2",
          str(_png_card_data.get("name")))
    for _method in ("zTXt", "iTXt"):
        _variant = rp_cards.parse_card(_png_card(_card_v2, method=_method), "night.png")
        check("角色卡能从 PNG 的 %s 块解出" % _method,
              _variant["name"] == "艾莉" and _variant["format"] == "v2",
              str(_variant.get("name")))
    _v3 = rp_cards.parse_card(json.dumps({
        "spec": "chara_card_v3", "spec_version": "3.0",
        "data": {"name": "新卡", "description": "V3 也收。"},
    }, ensure_ascii=False).encode("utf-8"), "v3.json")
    check("角色卡兼容 V3 JSON",
          _v3["name"] == "新卡" and _v3["format"] == "v3",
          str((_v3.get("name"), _v3.get("format"))))

    _card_sem = rp_cards.parse_card(json.dumps({
        "spec": "chara_card_v2",
        "data": {
            "name": "语义卡", "description": "测试世界书语义。",
            "character_book": {"entries": [
                {"keys": ["常驻"], "content": "常驻秘密。",
                 "enabled": True, "constant": True},
                {"keys": ["主"], "secondary_keys": ["副"], "selective": True,
                 "content": "选择性触发。", "insertion_order": 300,
                 "position": 4, "depth": 6, "enabled": True},
                {"keys": ["甲"], "content": "高优先级。",
                 "insertion_order": 200, "enabled": True},
                {"keys": ["乙"], "content": "中优先级。",
                 "insertion_order": 100, "enabled": True},
            ]},
        },
    }, ensure_ascii=False).encode("utf-8"), "semantic.json")
    _sem_draft = rp_cards.card_to_story(_card_sem)
    check("角色卡常驻条目进世界，选择性触发合并次要键",
          "常驻秘密。" in _sem_draft["world"]
          and all("常驻秘密。" not in x["content"] for x in _sem_draft["lore"])
          and _sem_draft["lore"][0]["keys"] == "主,副"
          and _sem_draft["lore"][0]["depth"] == 6,
          str(_sem_draft)[:200])
    check("角色卡超范围的 insertion_order 保留相对顺序",
          [x["order"] for x in _sem_draft["lore"]] == [99, 98, 97],
          str([x["order"] for x in _sem_draft["lore"]]))

    _meta_only = {"spec": "chara_card_v2", "data": {
        "mes_example": "示例", "creator_notes": "备注",
        "alternate_greetings": ["另一句"],
    }}
    try:
        rp_cards.parse_card(json.dumps(_meta_only).encode("utf-8"), "meta.json")
        _meta_rejected = False
    except rp_cards.CardError as _exc:
        _meta_rejected = "没有任何可用" in str(_exc)
    check("只含不导入字段的角色卡被拒", _meta_rejected)

    _old_max = rp_cards.MAX_CARD_TEXT
    try:
        rp_cards.MAX_CARD_TEXT = 1000
        _two_big = (b"\x89PNG\r\n\x1a\n"
                    + _png_text_chunk("chara", "x" * 700, "zTXt")
                    + _png_text_chunk("chara", "y" * 700, "zTXt")
                    + _png_chunk(b"IEND", b""))
        try:
            rp_cards.parse_card(_two_big, "big.png")
            _big_rejected = False
        except rp_cards.CardError as _exc:
            _big_rejected = "累计上限" in str(_exc)
    finally:
        rp_cards.MAX_CARD_TEXT = _old_max
    check("多个 zTXt 块累计超过解压上限时拒绝", _big_rejected)

    _imp = client.post(
        "/api/stories/import-card",
        data={"file": (io.BytesIO(_png), "night.png")},
        content_type="multipart/form-data",
        headers={"X-Card-Upload": "1"})
    _imp_body = _imp.get_json() or {}
    check("角色卡导入路由建出一份故事",
          _imp.status_code == 201 and _imp_body.get("title") == "艾莉"
          and (_imp_body.get("characters") or [{}])[0].get("name") == "艾莉"
          and (_imp_body.get("characters") or [{}])[0].get("talkativeness") == 80
          and (_imp_body.get("lore") or [{}])[0].get("keys") == "钟楼,旧钟",
          str(_imp.status_code) + " " + str(_imp_body)[:200])
    check("导入的故事出现在故事列表",
          any(s.get("id") == _imp_body.get("id")
              for s in client.get("/api/stories").get_json()),
          str(_imp_body.get("id")))

    _bad_card = client.post(
        "/api/stories/import-card",
        data={"file": (io.BytesIO(b"{not json"), "bad.json")},
        content_type="multipart/form-data",
        headers={"X-Card-Upload": "1"})
    check("坏角色卡返回 400 和可读错误",
          _bad_card.status_code == 400
          and "JSON" in ((_bad_card.get_json() or {}).get("error") or ""),
          str(_bad_card.status_code) + " " + str(_bad_card.get_json())[:120])
    _no_head = client.post(
        "/api/stories/import-card",
        data={"file": (io.BytesIO(_png), "night.png")},
        content_type="multipart/form-data")
    check("角色卡上传没有自定义头时被拒", _no_head.status_code == 403,
          str(_no_head.status_code))

    # 12. 设定扩写：一次一个字段，贴住用户原话、不丢其它角色
    solo = rp_prompts.build_field_prompt(
        "user_role", user_role="我是实习生，想和上司搞暧昧，日常向", rules="别搞悬疑")
    check("单字段提示词只要一个部分",
          "这次只写一个部分" in solo and '{"' not in solo)
    check("用户原话整句进提示词",
          "我是实习生，想和上司搞暧昧，日常向" in solo and "别搞悬疑" in solo)
    check("没写 AI 角色时让模型自己推断",
          "AI 角色还没定" in solo, solo[-160:])

    named = rp_prompts.build_field_prompt(
        "character", name="甲", user_role="夜班护士",
        characters=[{"name": "甲", "role": "跑网约车的"},
                    {"name": "庚", "role": "房东"}])
    check("角色卡要求照着名字写并给出字数",
          "甲" in named and "只写一个部分" in named, named[:80])
    check("其它角色一并列出", "庚" in named and "必须原样保留" in named)

    name_prompt = rp_prompts.build_field_prompt("ai_name", user_role="夜班护士")
    check("起名任务只要名字", "只输出名字" in name_prompt)

    world_prompt = rp_prompts.build_field_prompt("world", world="雨夜旧城")
    check("世界观要求保留已有事实但重新组织",
          "雨夜旧城" in world_prompt and "不要先照抄一遍再补一段" in world_prompt)

    # 简述是底稿：生成结果要吸收它，而不是把原文再贴一遍
    brief = "我是赛博朋克城市的夜班护士，值完班天刚亮，累得不想说话"
    absorbed = ("赛博朋克城市的凌晨，你刚结束十二小时的夜班，护士服袖口沾着消毒水味。"
                "你二十七岁，说话简短，不主动开口。")
    merged = rp_prompts.ensure_original_kept(brief, absorbed)
    check("改写吸收了简述就整段替换",
          merged == absorbed and merged.count("夜班护士") <= 1, merged[:40])
    check("生成本身已含简述时不会贴两遍",
          rp_prompts.ensure_original_kept(brief, brief + "\n\n你不是本地人。").count("夜班护士") == 1)
    weak = rp_prompts.ensure_original_kept(brief, "一个年轻女人，在城市的凌晨下班。")
    check("模型漏了简述才补回原文", brief in weak and weak.count("夜班护士") == 1)

    # 13. 一般模式同样用得上整份角色表（只是由系统发言）
    normal_sess = dict(saved)
    normal_sess["mode"] = "normal"
    normal_sess["characters"] = [
        {"name": "甲", "role": "守灯人，话少"},
        {"name": "庚", "role": "房东，爱管闲事"},
    ]
    normal_prompt = rp_prompts.build_system_prompt(normal_sess, "")
    check("一般模式也拿到完整角色卡",
          "守灯人，话少" in normal_prompt and "房东，爱管闲事" in normal_prompt)
    check("一般模式不指定发言人", "你这一轮演的就是" not in normal_prompt)
    check("一般模式要求按人设写所有角色",
          "角色按各自的人设" in normal_prompt and "不必轮流" in normal_prompt)

    rp_sess = dict(normal_sess, mode="rp")
    rp_prompt = rp_prompts.build_system_prompt(rp_sess, "庚")
    check("两种模式读的是同一份角色表",
          "房东，爱管闲事" in rp_prompt and "你这一轮演的就是：庚" in rp_prompt)
    check("RP 模式先钉死身份",
          rp_prompt.startswith("你这一轮就是【庚】本人"), rp_prompt[:30])

    # 14. 思考强度（Ollama 的 reasoning_effort）
    check("/api/config 下发是否支持思考强度",
          "reasoning_supported" in client.get("/api/config").get_json())
    check("默认思考强度是中等", rp_config.reasoning_effort() == "medium",
          rp_config.reasoning_effort())
    rp_config.save_reasoning("high", persist=False)
    check("可以改成其它档位", rp_config.reasoning_effort() == "high")
    rp_config.save_reasoning("bogus", persist=False)
    check("非法思考强度被忽略", rp_config.reasoning_effort() == "high")
    rp_config.save_reasoning("medium", persist=False)
    check("配置接口带出思考强度",
          client.get("/api/config").get_json()["reasoning_effort"] == "medium")
    saved_conf = client.post("/api/writing", json={"reasoning_effort": "low"}).get_json()
    check("设置窗能改思考强度", saved_conf["reasoning_effort"] == "low",
          saved_conf.get("reasoning_effort"))
    rp_config.save_reasoning("medium", persist=False)

    # 15. 补全只输出正文：去前言、去标题、去重复、整段覆盖简述
    dirty = ("好的，以下是为你生成的角色设定：\n\n**角色卡：**\n\n"
             "我，27 岁，赛博朋克城市的夜班护士，习惯把疲惫藏在利落的手脚里。\n\n"
             "我今年 27 岁，是赛博朋克城市的夜班护士，习惯把疲惫藏在利落的手脚里。\n\n"
             "说话简短，不主动开口。")
    cleaned = rp_prompts.clean_generated(dirty)
    check("补全不带开场客套", not cleaned.startswith("好的"), cleaned[:16])
    check("补全不带小标题与 Markdown",
          "角色卡" not in cleaned and "**" not in cleaned, cleaned[:40])
    check("补全不留重复段落", cleaned.count("夜班护士") == 1, cleaned)
    check("补全保留正文内容", "说话简短" in cleaned)

    brief = "我是赛博朋克城市的夜班护士"
    check("简述已被吸收时整段覆盖",
          rp_prompts.ensure_original_kept(brief, cleaned) == cleaned)
    gap = rp_prompts.ensure_original_kept(brief, "一个住在城南的年轻女人。")
    check("完全没吸收才补回原文", brief in gap)

    # 16. 故事能单独建、单独改，不牵动任何一局对话
    story = client.post("/api/stories", json={}).get_json()
    check("能单独建一份故事", bool(story.get("id")), str(story)[:40])
    saved = client.put("/api/stories/" + story["id"], json={
        "title": "雨夜旧城", "user_name": "我", "world": "旧城雨季。",
        "characters": [{"name": "甲", "role": "守灯人"}],
    }).get_json()
    check("故事设定能单独保存",
          saved.get("world") == "旧城雨季。" and saved["characters"][0]["name"] == "甲",
          str(saved)[:60])
    check("故事自己派生 AI 角色名", saved.get("ai_name") == "甲", saved.get("ai_name"))
    check("故事改动已落盘",
          client.get("/api/stories/" + story["id"]).get_json().get("user_name") == "我")
    check("删除故事返回成功",
          client.delete("/api/stories/" + story["id"]).get_json().get("ok") is True)

    # 17. 对话和故事的设定互相独立：建局时快照一份，之后各走各的
    story2 = client.post("/api/stories", json={}).get_json()
    sess2 = client.post("/api/sessions", json={"story_id": story2["id"]}).get_json()
    client.put("/api/sessions/" + sess2["id"], json={
        "characters": [{"name": "甲", "role": "守灯人", "state": "受伤"}],
    })
    cards_after = client.get("/api/stories/" + story2["id"]).get_json().get("characters") or []
    check("对话里加角色不动故事模板",
          not any((x.get("name") or "") == "甲" for x in cards_after), str(cards_after)[:80])
    check("对话里改设定不动故事世界观",
          (client.get("/api/stories/" + story2["id"]).get_json().get("world") or "") != "对话里的世界")
    client.put("/api/stories/" + story2["id"], json={"world": "故事里的世界"})
    check("改故事不影响已建的对话",
          (rp_storage.load_session(sess2["id"]).get("world") or "") != "故事里的世界")
    check("promote_characters 已移除", not hasattr(rp_stories, "promote_characters"))

    # 18. 人设锚定：聊久了把角色核心重插到近处
    anchor_sess = rp_storage.new_session("锚定测试")
    anchor_sess["characters"] = [{"name": "甲", "role": "守灯人，话少，不主动开口",
                                  "state": "", "history": []}]
    anchor_sess["messages"] = [
        {"role": "user", "content": "我推门进去。"},
        {"role": "assistant", "narrator": "【旁白】灯闪了一下。", "content": "【甲】谁？"},
        {"role": "user", "content": "我找个地方躲雨。"},
        {"role": "assistant", "narrator": "【旁白】雨更大了。", "content": "【甲】进来吧。"},
    ]
    # 间隔由档位决定，这里按当前档位的间隔来验
    every = rp_config.tier_limits()["anchor_every"]
    anchor_sess["turn"] = every
    msgs = rp_prompts.build_messages(anchor_sess)
    check("到锚定间隔会重插人设锚定",
          any("人设锚定" in m["content"] for m in msgs), str(len(msgs)))
    anchor_sess["turn"] = every - 1
    check("没到的轮次不插锚定",
          not any("人设锚定" in m["content"] for m in rp_prompts.build_messages(anchor_sess)))
    anchored_msgs = rp_prompts.build_messages({**anchor_sess, "turn": every})
    _ai_idx = [i for i, m in enumerate(anchored_msgs) if "人设锚定" in m["content"]][0]
    _last_user = max(i for i, m in enumerate(anchored_msgs) if m.get("role") == "user")
    # 以前是在 history 拼完之前算位置，len-3 是负数，一直插在 system 后面。
    # 现在要真的挨着最后一条用户消息（插在它前面）。
    check("锚定块挨着最后一条用户消息", _ai_idx > 1 and _ai_idx == _last_user - 1,
          "%d / %d" % (_ai_idx, _last_user))

    # 19. 上下文检查器：能看见这一轮发了什么
    dbg_sess = rp_storage.new_session("检查器测试")
    dbg_sess["user_role"] = "夜班护士"
    dbg_sess["characters"] = [{"name": "甲", "role": "守灯人", "state": "", "history": []}]
    dbg_sess["lore"] = [{"keys": "某酒馆", "content": "城南的酒馆，老板欠甲一条命。"}]
    dbg_sess["messages"] = [{"role": "user", "content": "去某酒馆看看"}]
    dbg = rp_prompts.build_context_debug(dbg_sess)
    check("检查器给出 system 全文", "【写法】" in dbg["system"])
    check("检查器标出命中的世界书",
          bool(dbg["lore"]) and dbg["lore"][0]["keys"] == "某酒馆", str(dbg["lore"])[:50])
    check("检查器给出 token 估算", dbg["tokens"] > 0)
    # 中文在 Qwen 词表里约 0.6 个 token/字，不是一字一个；
    # 但也不能像旧公式那样把标点当英文算，会低估一成
    _zh = "她站在门口，风从背后吹过来。"
    _t_zh = rp_prompts._tokens(_zh)
    check("中文不按一字一 token 估", _t_zh < len(_zh) * 0.85, str(_t_zh))
    check("中文估算也不至于过低", _t_zh >= len(_zh) * 0.5, str(_t_zh))
    check("中文标点比英文标点贵",
          rp_prompts._tokens("。。。。") > rp_prompts._tokens("...."),
          str(rp_prompts._tokens("。。。。")) + " vs " + str(rp_prompts._tokens("....")))
    check("上下文接口带 debug", "debug" in rp_context.context_info(dbg_sess))
    # 面板要画「系统提示词构成」，分段得在后端拼的时候就记下来：
    # 拼完再按标题切开，遇到用户自己写的正文就认错边界了
    _parts = dbg.get("system_parts") or {}
    check("面板能拆出系统提示词分段", bool(_parts), str(sorted(_parts)))
    check("分段之和约等于 system 全文",
          abs(sum(_parts.values()) - dbg["tokens"]) <= 3 * max(1, len(_parts)),
          str((sum(_parts.values()), dbg["tokens"])))
    check("写法块能单独量出来", _parts.get("rules", 0) > 0, str(_parts.get("rules")))
    # 三个字数口径各算各的：占用（会话数据）、本轮请求（system+历史）、系统构成。
    # 面板混着说就会自相矛盾，所以措辞也一起钉住
    _ui = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    _css = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    check("面板画出系统提示词占比条", "ctx-seg" in _ui and ".ctx-seg" in _css)
    check("面板把首字等待和生成速度分开",
          "首字等待" in _ui and "生成速度" in _ui)
    check("保留条数写成上限而不是实际条数",
          "保留上限" in _ui and "保留最近" not in _ui)
    check("面板写明占用口径含 system 模板", "会话数据加 system 模板" in _ui)
    # 面板四行成对排：上轮 / 累计，各一对 token 和费用，顺序固定
    check("面板给出上轮用量", "上轮 tok" in _ui)
    check("面板给出上轮费用", "上轮费用" in _ui)
    # 累计用量必须落盘：只放内存的话，重启后面板全是横杠，
    # 「总共用了多少 token」这个问题就永远答不上来
    # 并发累加不能丢：Flask 多线程，+= 是读改写三步，两根请求同时收尾会互相盖掉
    import threading as _threading
    _cnt0 = rp_metrics.TOTAL["calls"]
    def _rec():
        for _ in range(20):
            rp_metrics.record({"prompt_tokens": 1, "completion_tokens": 1})
    _ths = [_threading.Thread(target=_rec, daemon=True) for _ in range(8)]
    for _th in _ths:
        _th.start()
    for _th in _ths:
        _th.join(10)
    check("并发记录线程 10 秒内跑完",
          not any(_th.is_alive() for _th in _ths),
          ", ".join(str(_th.is_alive()) for _th in _ths))
    check("并发记录不丢计数",
          rp_metrics.TOTAL["calls"] - _cnt0 == 160,
          str(rp_metrics.TOTAL["calls"] - _cnt0))
    _before = dict(rp_metrics.TOTAL)
    rp_metrics.TOTAL["calls"] = 7
    rp_metrics.TOTAL["prompt_tokens"] = 1234
    rp_metrics._save_totals()
    rp_metrics.TOTAL["calls"] = 0
    rp_metrics.TOTAL["prompt_tokens"] = 0
    rp_metrics._load_totals()
    check("累计用量能跨重启读回",
          rp_metrics.TOTAL["calls"] == 7 and rp_metrics.TOTAL["prompt_tokens"] == 1234,
          str(rp_metrics.TOTAL))
    rp_metrics.TOTAL.update(_before)
    rp_metrics._save_totals()
    check("面板显示累计 token", "累计 tok" in _ui)
    check("面板显示累计费用", "累计费用" in _ui)
    # 角色登记的门槛：路人不能占名额。中文人名基本不带「的」，
    # 带上就是「卖面的老头」这类临时描述，建了卡会挤掉真正的主要角色
    check("描述性称呼不算人名", not rp_characters.looks_like_name("卖面的老头"))
    check("穿红衣服的女人不是角色", not rp_characters.looks_like_name("穿红衣服的女人"))
    check("正常名字仍然算人名",
          rp_characters.looks_like_name("林姐") and rp_characters.looks_like_name("老陈"))
    check("登记条件只针对主要角色",
          "只登记「主要角色」" in rp_prompts.build_rules("我", "normal", "甲"))
    check("角色扮演规则用同一道门槛",
          "只登记「主要角色」" in rp_prompts.build_rules("我", "rp", "甲"))
    check("状态判定不再把路人算进在场",
          "名单外的人一律不写" in rp_characters.STATE_SYSTEM)
    # 局域网访问不是跨站：手机从 192.168.x.x 打开页面，Origin 就是这个地址本身。
    # 只认回环地址会把正常的手机请求当成伪造，真正该拦的是别人的域名
    with rp_api.app.test_request_context("/api/x", headers={"Host": "192.168.5.10:5000"}):
        check("局域网来源算同源", rp_api._same_origin("http://192.168.5.10:5000"))
        check("回环来源算同源", rp_api._same_origin("http://localhost:5000"))
        check("外站来源不算同源", not rp_api._same_origin("https://evil.example"))

    # 20. 事实账本：旧说法让位，不双写
    book_sess = {"turn": 3}
    rp_characters.merge_facts(book_sess, ["甲拿走了钥匙"], turn=3)
    rp_characters.merge_facts(book_sess, ["钥匙被甲拿走了"], turn=4)
    live = rp_prompts.active_facts(book_sess)
    check("账本只留最新一条", len(live) == 1 and live[0]["turn"] == 4, str(live))
    check("旧事实标记为已失效",
          any(f["state"] == "resolved" for f in book_sess["facts"]))
    check("账本写进 system prompt",
          "已经发生" in rp_prompts.build_system_prompt(book_sess))
    parsed = rp_characters.parse_turn(
        '<StatusBlock>{"facts": ["两人约好三天后见"]}</StatusBlock>【甲】嗯。', "甲")
    check("状态块能声明事实", parsed["facts"] == ["两人约好三天后见"], str(parsed["facts"]))
    check("事实不会混进状态字段", "facts" not in (parsed["status"] or {}))

    # 一字不差的不再抄第二份：以前会留下 resolved + active 两条，看着就是重复
    repeat = {"turn": 1, "facts": []}
    for t_no in (1, 2, 3):
        rp_characters.merge_facts(repeat, ["甲拿走了钥匙"], turn=t_no)
    check("同一句说三遍只留一条",
          len(repeat["facts"]) == 1 and repeat["facts"][0]["turn"] == 3,
          str(repeat["facts"]))
    # 历史数据里已经攒下的 resolved + active 副本，下一次合并时清掉
    dirty = {"turn": 3, "facts": [
        {"turn": 1, "fact": "摄像头录像成为把柄", "state": "resolved"},
        {"turn": 2, "fact": "摄像头录像成为把柄", "state": "active"},
        {"turn": 2, "fact": "苏茵爱承认没有男朋友", "state": "resolved"},
        {"turn": 3, "fact": "苏茵爱承认没有男朋友", "state": "active"}]}
    rp_characters.merge_facts(dirty, ["新的一件事"], turn=4)
    check("旧的重复副本被清掉", len(dirty["facts"]) == 3, str(dirty["facts"]))

    # 包含关系也是重复：第 0 轮记「还有23天」，第 15 轮又记同一件事的简写。
    # 这类两条的集合相似度只有 0.63，阈值碰不到，只能按子串判
    sub = {"turn": 0, "facts": []}
    rp_characters.merge_facts(sub, ["丈夫出差第7天，还有23天"], turn=1)
    rp_characters.merge_facts(sub, ["丈夫出差第7天"], turn=15)
    live_sub = rp_prompts.active_facts(sub)
    check("简写并进长的那条",
          len(live_sub) == 1 and live_sub[0]["fact"] == "丈夫出差第7天，还有23天",
          str(live_sub))
    later = {"turn": 0, "facts": []}
    rp_characters.merge_facts(later, ["丈夫出差第7天"], turn=1)
    rp_characters.merge_facts(later, ["丈夫出差第7天，还有23天"], turn=15)
    check("后来的长版本升级掉简写",
          len(rp_prompts.active_facts(later)) == 1, str(later["facts"]))
    apart = {"turn": 0, "facts": []}
    rp_characters.merge_facts(apart, ["甲拿到了钥匙"], turn=1)
    rp_characters.merge_facts(apart, ["甲拿到了地图"], turn=2)
    check("不同的事不合并", len(rp_prompts.active_facts(apart)) == 2,
          str(apart["facts"]))

    # 21. 快照：能存能列能回滚
    snap_sess = rp_storage.new_session("快照测试")
    rp_storage.save_session(snap_sess)
    name = rp_snapshots.snapshot(snap_sess, "settings")
    check("快照能写下来", bool(name), str(name))
    items = rp_snapshots.list_snapshots(snap_sess["id"])
    check("快照能列出来", any(i["name"] == name for i in items), str(items)[:60])
    check("快照能读回来",
          (rp_snapshots.load_snapshot(snap_sess["id"], name) or {}).get("id") == snap_sess["id"])
    for _ in range(12):
        rp_snapshots.snapshot(snap_sess, "turn")
    check("只保留最近 10 份",
          len(rp_snapshots.list_snapshots(snap_sess["id"])) <= 10)
    check("非法名字读不到",
          rp_snapshots.load_snapshot(snap_sess["id"], "../settings.json") is None)

    # 22. 轮次与快照节奏：0 轮不该触发存档
    tick = rp_storage.new_session("节拍测试")
    rp_characters.advance_turn(tick)
    check("轮次从 0 开始累加", tick["turn"] == 1, str(tick["turn"]))
    check("第一轮不触发每 15 轮存档", tick["turn"] % 15 != 0)

    # 23. 备份：能打包、抹掉密钥、只认自己的文件名
    import rp.backup as rp_backup
    made = rp_backup.create("manual")
    check("备份能生成", bool(made.get("name")) and made.get("files", 0) > 0, str(made)[:80])
    zpath = rp_backup.path_of(made["name"])
    check("备份文件存在", bool(zpath))
    with zipfile.ZipFile(zpath) as zf:
        names = zf.namelist()
        check("包里有 settings.json", "data/settings.json" in names)
        packed = json.loads(zf.read("data/settings.json").decode("utf-8"))
        keys = [(v or {}).get("api_key") for v in (packed.get("providers") or {}).values()]
        check("包里的 API Key 被抹掉", all(not k for k in keys), str(keys)[:60])
        check("其他设置还在包里", "writing" in packed)
    _sig24 = rp_backup.archive_signature(made["name"])
    check("备份带当前数据签名",
          bool(_sig24) and _sig24 == rp_backup.data_signature(), _sig24[:12])
    check("数据没变时最新备份判定为未变更",
          rp_backup.unchanged_since_latest() is True)
    _probe24 = os.path.join(rp_config.DATA_DIR, "backup-probe24.json")
    with open(_probe24, "w", encoding="utf-8") as _f24:
        json.dump({"probe": 1}, _f24)
    try:
        check("数据变了就不再判定为未变更",
              rp_backup.unchanged_since_latest() is False)
        _auto24 = rp_backup.auto_once(
            {"enabled": True, "every_minutes": 1}, now=made["at"] + 120)
        check("内容变了后定时备份会生成",
              bool(_auto24 and _auto24.get("name")), str(_auto24)[:80])
        if _auto24:
            rp_backup.delete(_auto24["name"])
        if os.path.isfile(_probe24):
            os.remove(_probe24)
        check("内容没变时定时备份跳过",
              rp_backup.auto_once({"enabled": True, "every_minutes": 1},
                                  now=made["at"] + 240) is None)
    finally:
        if os.path.isfile(_probe24):
            os.remove(_probe24)
    _memprobe24 = os.path.join(rp_config.DATA_DIR, "memory", "probe24.json")
    os.makedirs(os.path.dirname(_memprobe24), exist_ok=True)
    with open(_memprobe24, "w", encoding="utf-8") as _fm24:
        json.dump({"probe": 1}, _fm24)
    try:
        check("可重建的记忆索引不进备份",
              not any(rel.startswith("memory/")
                      for _, rel in rp_backup._iter_files(rp_config.DATA_DIR)))
    finally:
        if os.path.isfile(_memprobe24):
            os.remove(_memprobe24)
    check("路径穿越读不到东西", rp_backup.path_of("../settings.json") is None)
    check("备份列表含刚才那份",
          any(x["name"] == made["name"] for x in rp_backup.listing()))
    _bk_route = client.get("/api/backups")
    _bk_route_j = _bk_route.get_json() or {}
    check("备份列表路由能读到包",
          _bk_route.status_code == 200
          and any(x.get("name") == made["name"]
                  for x in _bk_route_j.get("items") or []),
          str(_bk_route_j)[:160])
    _bk_dl = client.get("/api/backups/" + urllib.parse.quote(made["name"]))
    check("备份下载路由返回原包",
          _bk_dl.status_code == 200 and _bk_dl.data[:2] == b"PK",
          "%s %r" % (_bk_dl.status_code, _bk_dl.data[:2]))
    # Windows 上 send_file 的句柄要等响应关闭才放，不关的话随后删不动这个包
    _bk_dl.close()
    _bk_missing = client.get("/api/backups/no-such-backup.zip")
    check("不存在的备份下载返回 404", _bk_missing.status_code == 404,
          str(_bk_missing.status_code))
    _bk_del = client.delete("/api/backups/" + urllib.parse.quote(made["name"]))
    check("备份删除路由能删包", _bk_del.status_code == 200,
          str(_bk_del.status_code))
    _bk_del2 = client.delete("/api/backups/" + urllib.parse.quote(made["name"]))
    check("重复删除备份返回 404", _bk_del2.status_code == 404,
          str(_bk_del2.status_code))
    check("删除后再查就没了",
          not any(x["name"] == made["name"] for x in rp_backup.listing()))

    # 24. 定时备份配置：开了能存，越界值夹回范围
    _bc_prev = rp_config.backup_conf()
    _bc_keep = 4 if _bc_prev.get("keep") != 4 else 5
    _bc_route = client.put("/api/backup-config", json={
        "enabled": True, "every_minutes": 33, "keep": _bc_keep})
    _bc_route_j = _bc_route.get_json() or {}
    check("备份配置路由能保存",
          _bc_route.status_code == 200
          and _bc_route_j.get("every_minutes") == 33
          and _bc_route_j.get("keep") == _bc_keep,
          str(_bc_route_j)[:160])
    rp_config.save_backup_conf({"keep": _bc_prev.get("keep") or 30})
    saved = rp_config.save_backup_conf({"enabled": True, "every_minutes": 90})
    check("定时备份能开启", saved["enabled"] is True and saved["every_minutes"] == 90, str(saved))
    check("间隔超出范围会被夹住",
          rp_config.save_backup_conf({"every_minutes": 999999})["every_minutes"] <= 20160)
    check("短于 5 分钟会被抬回来",
          rp_config.save_backup_conf({"every_minutes": 1})["every_minutes"] >= 5)
    rp_config.save_backup_conf({"enabled": False, "every_minutes": 1440})
    now = 1_700_000_000
    check("关着就不该跑", rp_backup.due({"enabled": False, "every_minutes": 60}, 0, now) is False)
    check("开着且到期才跑",
          rp_backup.due({"enabled": True, "every_minutes": 120}, now - 3 * 3600, now) is True)
    check("没到期不重复跑",
          rp_backup.due({"enabled": True, "every_minutes": 120}, now - 3600, now) is False)

    # 25. 状态行三种写法都要接住，正文里不许留残渣
    NL = chr(10)
    body, status = rp_characters.extract_status(NL.join([
        "他把门让开。",
        "[[地点：门廊|时间：深夜|关系：试探|物品：湿伞|目标：等他开口|事实：钥匙易主]]",
    ]))
    check("单行状态行解析出全部字段",
          status and status.get("location") == "门廊" and status.get("facts") == ["钥匙易主"],
          str(status))
    check("单行状态行不进正文", "|" not in body and "[[" not in body, repr(body))
    body, status = rp_characters.extract_status(NL.join([
        "他把你让进门里。",
        "--",
        chr(123) + chr(34) + "location" + chr(34) + ":" + chr(34) + "门廊" + chr(34)
        + "," + chr(34) + "time" + chr(34) + ":" + chr(34) + "深夜" + chr(34) + chr(125),
        "新事实：",
    ]))
    check("裸 JSON 也能捞出状态", status and status.get("location") == "门廊", str(status))
    check("裸 JSON 不留在正文", "location" not in body and chr(123) not in body, repr(body))
    check("分隔线与空字段名被清掉", "--" not in body and "新事实" not in body, repr(body))
    body, status = rp_characters.extract_status(
        "<StatusBlock>" + chr(123) + chr(34) + "location" + chr(34) + ":" + chr(34)
        + "柜台" + chr(34) + chr(125) + "</StatusBlock>正文")
    check("旧 XML 写法仍然认", status and status.get("location") == "柜台", str(status))
    check("纯正文不受影响",
          rp_characters.extract_status("就是一段普通正文。") == ("就是一段普通正文。", None))

    # 26. 设定生成要去掉英文解释行
    cleaned = rp_prompts.clean_generated(NL.join([
        "Here is the setting:", "", "夜班护士我。", "She is calm.", "手上有疤。",
    ]))
    check("生成设定里没有英文行", "Here is" not in cleaned and "She is" not in cleaned, repr(cleaned))
    check("中文正文保留下来", "夜班护士我" in cleaned and "手上有疤" in cleaned, repr(cleaned))

    # 27. 状态格式提醒贴在最后一条 user 上，不能只在 system 里
    tail_sess = rp_storage.new_session()
    tail_sess["messages"] = [
        {"role": "user", "content": "我推门进去。", "id": "t1"},
        {"role": "assistant", "content": "他抬头。", "narrator": "", "id": "t2"},
    ]
    built = rp_prompts.build_messages(tail_sess)
    last_user = [m for m in built if m["role"] == "user"][-1]["content"]
    check("提醒写进了最后一条用户消息", "[[地点" in last_user, repr(last_user[-40:]))

    # 28. 模型能力档位：格式随之变化，非法值被忽略
    base_block = None
    for name in rp_config.TIERS:
        rp_config.save_tier(name, persist=False)
        block = rp_prompts.status_prompt()
        if name == "basic":
            base_block = block
            check("初级档给单行标记和多条示例", block.count("[[") >= 3, str(block.count("[[")))
        elif name == "standard":
            check("标准档示例更少", block.count("[[") == 1, str(block.count("[[")))
        else:
            check("高级档要结构化 JSON", "StatusBlock" in block and "location" in block)
    rp_config.save_tier("basic", persist=False)
    check("档位文案各不相同", len({rp_config.TIER_LABELS[t] for t in rp_config.TIERS}) == 3)
    rp_config.save_tier("nonsense", persist=False)
    check("非法档位被忽略", rp_config.tier() == "basic", rp_config.tier())
    check("配置接口带出档位", client.get("/api/config").get_json()["tier"] == "basic")

    # 29. 在场 / 离场：解析、分组、发言权、状态累积
    scene_status = {"present": ["甲"], "away": ["丙"]}
    scene_chars = [{"name": "甲", "role": "守灯人"},
                   {"name": "乙", "role": "跑堂"},
                   {"name": "丙", "role": "账房"}]
    on, off = rp_characters.scene_split(scene_chars, scene_status)
    check("按在场名单分组", [c["name"] for c in on] == ["甲"]
          and "丙" in [c["name"] for c in off], str((on, off)))
    check("没标过就全员在场",
          len(rp_characters.scene_split(scene_chars, {})[0]) == 3)
    scene_sess = {"turn": 3, "mode": "rp", "characters": scene_chars, "status": scene_status}
    check("圆桌式不再指定单一发言人", rp_characters.next_speaker(scene_sess) == "")   # 在场分组见下面两条
    block = rp_prompts.build_character_block(scene_chars, "甲", scene_status)
    check("离场角色写进提示但标注不要出现",
          "丙" in block and "不在这一场" in block, block[-80:])
    merged = rp_characters.merge_status(
        {"location": "酒馆", "present": ["甲"], "away": ["丙"]}, {"goal": "试探"})
    check("状态是累积的，没写到的字段不丢",
          merged.get("location") == "酒馆" and merged.get("goal") == "试探"
          and merged.get("away") == ["丙"], str(merged))
    check("状态行里写在场也能解析",
          (rp_characters.extract_status("正文。\n[[在场：甲,乙|离场：丙|地点：酒馆]]")[1] or {})
          .get("present") == ["甲", "乙"])
    check("JSON 里写在场也能解析",
          (rp_characters.extract_status(
              "正文。<StatusBlock>" + chr(123) + chr(34) + "present" + chr(34) + ":[" + chr(34)
              + "甲" + chr(34) + "]," + chr(34) + "away" + chr(34) + ":[" + chr(34)
              + "丙" + chr(34) + "]" + chr(125) + "</StatusBlock>")[1] or {})
          .get("away") == ["丙"])

    # 30. 只允许改自己的话，改 AI 的台词会被拒
    edit_sess2 = client.post("/api/sessions", json={}).get_json()
    rp_storage.save_session(dict(
        rp_storage.load_session(edit_sess2["id"]),
        messages=[{"role": "user", "content": "我说的"},
                  {"role": "assistant", "content": "它说的", "speaker": "甲"}]))
    ok = client.put("/api/sessions/%s/message" % edit_sess2["id"],
                    json={"index": 0, "text": "改自己的话"})
    check("能改自己的消息", ok.status_code == 200, str(ok.status_code))
    bad = client.put("/api/sessions/%s/message" % edit_sess2["id"],
                     json={"index": 1, "text": "想改 AI 的"})
    check("不能改 AI 的消息", bad.status_code == 400, str(bad.status_code))
    check("AI 的正文没被动过",
          (rp_storage.load_session(edit_sess2["id"])["messages"][1].get("speaker")) == "甲")

    # 31. 档位决定注入策略：历史条数、人设长度、账本条数、锚定间隔
    def _fat_sess():
        return {"turn": 8, "mode": "rp", "user_name": "甲",
                "characters": [{"name": "甲", "role": "守灯人，话少。" * 30}],
                "facts": [{"fact": "事实%d" % i, "state": "active", "turn": i} for i in range(20)],
                "messages": [{"role": "user", "content": "u%d" % i} if i % 2 == 0
                             else {"role": "assistant", "content": "a%d" % i} for i in range(40)]}

    rp_config.save_tier("basic", persist=False)
    msgs = rp_prompts.build_messages(_fat_sess(), "甲")
    hist = [m for m in msgs if m["role"] != "system"]
    check("初级只带最近 16 条历史", len(hist) == 16, str(len(hist)))
    # 锚定块是 system，不占 history 名额；只看非 system 的那部分
    check("历史不从 assistant 开头", hist[0]["role"] == "user", hist[0]["role"])
    _cut = rp_prompts.clip("守灯人，话少。" * 30, 200)
    check("初级每条人设截到 200 字左右", _cut.__len__() <= 240, str(len(_cut)))
    check("截断断在句号上", _cut.startswith("守灯人") and _cut.rstrip("…")[-1] in "。！？", _cut[-26:])
    check("截断后告诉模型这是节选",
          "节选" in rp_prompts.build_character_block(
              [{"name": "甲", "role": "守灯人，话少。" * 40}], "甲"))
    body = rp_prompts.build_system_prompt(_fat_sess(), "甲")
    check("初级只注入 6 条账本",
          body.count("· 事实") == 6, str(body.count("· 事实")))
    check("初级第 8 轮就重插人设",
          any("人设锚定" in m["content"] for m in msgs))

    rp_config.save_tier("advanced", persist=False)
    msgs2 = rp_prompts.build_messages(_fat_sess(), "甲")
    hist2 = [m for m in msgs2 if m["role"] != "system"]
    check("高级不砍历史", len(hist2) == 40, str(len(hist2)))
    body2 = rp_prompts.build_system_prompt(_fat_sess(), "甲")
    check("高级注入 20 条账本",
          body2.count("· 事实") == 20, str(body2.count("· 事实")))
    check("高级不截人设",
          rp_prompts.clip("守灯人，话少。" * 30, rp_config.tier_limits()["role_chars"]).__len__() > 150)
    check("高级第 8 轮不重插",
          not any("人设锚定" in m["content"] for m in msgs2))
    check("重试次数随档位", rp_config.tier_limits()["attempts"] == 2)
    rp_config.save_tier("basic", persist=False)
    check("配置接口带出完整策略",
          client.get("/api/config").get_json()["tier_limits"]["history_msgs"] == 16)

    # 32. 设置面板是折叠节，备份并进来了，不再有第二个弹窗
    _html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    # 默认模式那节已去掉：模式在建局和各自的「设定」里切
    # 文本模型、生图、语音拆成三节之后，加上外观、写作、长期记忆、备份一共七节
    _secs33 = _html.count('<details class="prefs-sec"')
    check("设置分成七个折叠节", _secs33 == 7, str(_secs33))
    check("每节都有标题和内容",
          _html.count("<summary>") == _secs33
          and _html.count('class="prefs-body"') == _secs33)
    check("不再有默认模式选择", 'data-sec="mode"' not in _html and 'id="prefs-mode"' not in _html)
    check("设置里有正文语言选择", 'id="language-seg"' in _html)
    check("语言只给中英两个", _html.count('data-lang=') == 2)
    check("云端控件并在模型节里",
          'data-sec="cloud"' not in _html and 'id="p-provider"' in _html)
    _bkjs = (ROOT / "static" / "js" / "backup.js").read_text(encoding="utf-8")
    check("每个备份都能还原", "bi-restore" in _bkjs and "/restore" in _bkjs)
    check("备份弹窗已删掉", 'id="backup-modal"' not in _html)
    check("备份控件搬进设置", 'data-sec="backup"' in _html and 'id="btn-backup-now"' in _html)
    check("不再有「打开备份面板」按钮", 'id="btn-open-backup"' not in _html)
    _main = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
    check("折叠状态存 localStorage", "lt.prefs" in _main and "PREFS_KEY" in _main)
    check("展开备份节会去取列表", "refreshBackups" in _main)
    _sessjs_persona = (ROOT / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    _setjs_persona = (ROOT / "static" / "js" / "settings.js").read_text(encoding="utf-8")
    _uijs_think = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    _css_think = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    check("新对话弹窗有自动开场白选项",
          'id="pick-auto-opening"' in _html and "auto_opening" in _sessjs_persona)
    check("新对话可挑身份库里的身份",
          'id="pick-persona"' in _html and "opts.persona" in _sessjs_persona)
    check("设定面板能存 / 用 / 删身份",
          'id="f-user-persona"' in _html and 'id="btn-persona-save"' in _html
          and "/api/personas" in _setjs_persona)
    check("再开一局也能选自动开场",
          'id="new-run-auto-opening"' in _html and "streamOpening" in _setjs_persona)
    check("消息里能折叠查看思考过程",
          "reasoningNode" in _uijs_think and "思考过程" in _uijs_think
          and ".reasoning" in _css_think)
    check("世界书条目能改优先级和注入位置",
          "lore-order" in _setjs_persona and "lore-depth" in _setjs_persona
          and ".lore-meta" in _css_think)
    _main_io = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
    check("故事侧栏只有一个导入入口，能识别故事和角色卡",
          'id="btn-import-story"' in _html and 'id="import-story-file"' in _html
          and 'id="btn-import-card"' not in _html and 'id="import-card-file"' not in _html
          and 'accept=".json,.png,application/json,image/png"' in _html
          and "daimian-story" in _main_io and "slice(0, 8)" in _main_io
          and "importCardStory" in _main_io and "/api/stories/import" in _main_io
          and "/api/stories/" in _main_io and "/export.json" in _main_io)
    check("角色卡上传接口还在",
          "/api/stories/import-card" in _sessjs_persona
          and "X-Card-Upload" in _sessjs_persona)
    _msgops_swipe = (ROOT / "static" / "js" / "msgops.js").read_text(encoding="utf-8")
    _chat_swipe = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    check("消息操作条有候选导航与再写候选",
          "swipe-new" in _uijs_think and "swipe-nav" in _uijs_think
          and ".swipe-nav" in _css_think
          and "swipe-new" in _msgops_swipe and "retryLast(text, true)" in _msgops_swipe
          and "swipe: !!isSwipe" in _chat_swipe
          and "switchSwipe" in _msgops_swipe)

    # 33. 规则文案也按档位分：初级短且硬，高级才谈写法
    def _rule_body(level):
        rp_config.save_tier(level, persist=False)
        return rp_prompts.build_rules("我", "rp", "甲")

    body_basic = _rule_body("basic").replace(rp_prompts.status_prompt(), "")
    body_std = _rule_body("standard").replace(rp_prompts.status_prompt(), "")
    body_adv = _rule_body("advanced").replace(rp_prompts.status_prompt(), "")
    check("规则正文随档位变长", len(body_basic) < len(body_std) < len(body_adv),
          "%d < %d < %d" % (len(body_basic), len(body_std), len(body_adv)))
    check("初级不谈文风", "文风" not in body_basic and "文风" in body_std and "节奏" in body_adv)
    check("高级才讲留白与感官", "留白" in body_adv and "留白" not in body_basic)
    check("三档都保留不能替用户说话",
          all("不要代替" in b or "绝不代替" in b for b in (body_basic, body_std, body_adv)))
    for _lv in ("basic", "standard", "advanced"):
        rp_config.save_tier(_lv, persist=False)
        _full = rp_prompts.build_rules("我", "rp", "甲")
        check("第 %s 档带状态说明" % _lv, rp_prompts.status_prompt()[:20] in _full)
    rp_config.save_tier("basic", persist=False)

    # 34. 分叉要把轮次和账本退回分叉点，别把没发生的事带过去
    br = client.post("/api/sessions", json={}).get_json()
    br_sess = rp_storage.load_session(br["id"])
    br_sess["turn"] = 9
    br_sess["status"] = {"location": "后巷"}
    br_sess["facts"] = [
        {"fact": "第三轮的旧事", "state": "active", "turn": 2},
        {"fact": "第九轮的新事", "state": "active", "turn": 8},
    ]
    br_sess["messages"] = [
        {"role": "user", "content": "第一句"},
        {"role": "assistant", "content": "回应", "speaker": "甲", "turn": 3},
        {"role": "user", "content": "第二句"},
        {"role": "assistant", "content": "后来的回应", "speaker": "甲", "turn": 9},
    ]
    rp_storage.save_session(br_sess)
    cut = client.post("/api/sessions/%s/branch" % br["id"], json={"index": 1}).get_json()
    check("分叉只保留到那一条", len(cut["messages"]) == 2, str(len(cut["messages"])))
    check("轮次退回分叉点", cut["turn"] == 3, str(cut["turn"]))
    check("账本只留分叉之前的事实",
          [f["fact"] for f in cut["facts"]] == ["第三轮的旧事"],
          str(cut["facts"]))
    check("原会话不受影响", len(rp_storage.load_session(br["id"])["messages"]) == 4)
    check("分叉标题带标记", cut["title"].endswith("（分支）"), cut["title"])
    check("分叉换新 id", cut["id"] != br["id"])

    # 35. 备份能还原，且 Key 不会被包里的空值冲掉
    import rp.backup as rp_backup
    made_restore = client.post("/api/sessions", json={}).get_json()
    client.put("/api/sessions/%s" % made_restore["id"], json={"title": "还原标记"})
    settings_path = os.path.join(rp_config.DATA_DIR, "settings.json")
    with open(settings_path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("providers", {})["deepseek"] = {
        "base_url": "https://api.deepseek.com/v1", "api_key": "sk-keep-me", "models": "deepseek-chat"}
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    rp_config.load_settings()

    item = rp_backup.create("manual")
    pack = rp_backup.path_of(item["name"])
    with zipfile.ZipFile(pack) as zf:
        packed = json.loads(zf.read("data/settings.json").decode("utf-8"))
    check("包里不含 API Key",
          packed["providers"]["deepseek"]["api_key"] == "", repr(packed["providers"]["deepseek"]))
    # 备份后把内存里的提供方地址改掉；还原后 API 必须重新读盘，否则界面还指着旧地址
    rp_config.save_provider("deepseek", {"base_url": "https://changed.example/v1"})

    client.delete("/api/sessions/%s" % made_restore["id"])
    check("还原前会话已删掉", not rp_storage.load_session(made_restore["id"]))

    res = client.post("/api/backups/%s/restore" % item["name"]).get_json()["result"]
    check("还原写回了文件", res["files"] > 0, str(res))
    check("还原留了保险包", "beforerestore" in res["guard"].replace("-", ""), res["guard"])
    check("会话回来了", bool(rp_storage.load_session(made_restore["id"])))
    with open(settings_path, encoding="utf-8") as f:
        after = json.load(f)
    check("还原后 Key 被补回来",
          after["providers"]["deepseek"]["api_key"] == "sk-keep-me",
          after["providers"]["deepseek"].get("api_key", "")[:8])
    _restored_provider = rp_config.provider_public("deepseek")
    check("还原后配置重新读进内存",
          res["keys"] >= 1 and _restored_provider.get("has_key") is True
          and _restored_provider.get("base_url") == "https://api.deepseek.com/v1",
          str(_restored_provider))

    # 路径穿越的包名进不来
    check("备份名挡住 ../", rp_backup.path_of("../settings.json") is None)
    bad = client.post("/api/backups/%s/restore" % "..%2F..%2Fetc")
    check("非法备份名还原被拒", bad.status_code in (404, 400), str(bad.status_code))

    # 36. 创意程度：温度 + 写法倾向，两样都随档位走
    check("创意档位有三个", list(rp_config.CREATIVITY_LEVELS) == ["standard", "creative", "wild"])
    _temps = [rp_config.creativity_temp(x) for x in rp_config.CREATIVITY_LEVELS]
    check("温度逐档变高", _temps == sorted(_temps) and len(set(_temps)) == 3, str(_temps))
    check("发散档不超过重试上限", rp_config.creativity_temp("wild") <= 1.2)

    def _tail(level):
        rp_config.save_creativity(level, persist=False)
        sess = {"turn": 1, "mode": "rp", "user_name": "甲",
                "characters": [{"name": "甲", "role": "守灯人"}],
                "messages": [{"role": "user", "content": "我推门进去。"}]}
        return rp_prompts.build_messages(sess, "甲")[-1]["content"]

    check("标准档不提换角度", "别写第一反应" not in _tail("standard"))
    check("创意档要求换一个接法", "别写第一反应" in _tail("creative"))
    _wild = _tail("wild")
    check("发散档允许节外生枝", "节外生枝" in _wild)
    check("发散档仍然不许替用户决定", "不能替用户决定" in _wild)
    rp_config.save_creativity("standard", persist=False)
    check("创意档落盘再读回",
          (client.post("/api/writing", json={"creativity": "creative"}).get_json()["creativity"])
          == "creative")
    client.post("/api/writing", json={"creativity": "standard"})
    check("配置接口带出三个档位",
          client.get("/api/config").get_json()["creativities"] == ["standard", "creative", "wild"])
    check("非法创意档被忽略",
          client.post("/api/writing", json={"creativity": "insane"}).get_json()["creativity"]
          == "standard")

    # 37. 设置分节保存 + 还原默认
    client.post("/api/writing", json={"narrator_min": 77, "narrator_max": 88,
                                      "creativity": "wild", "reasoning_effort": "high",
                                      "tier": "advanced", "mode": "rp"})
    _before = client.get("/api/config").get_json()
    check("还原前是改过的值", _before["writing"]["narrator_min"] == 77, str(_before["writing"]["narrator_min"]))

    _reset = client.post("/api/writing/reset").get_json()
    check("还原默认返回默认写作参数", _reset["writing"]["narrator_min"] == rp_config.WRITING_DEFAULTS["narrator_min"],
          str(_reset["writing"]["narrator_min"]))
    check("还原默认把模式换回默认", _reset["mode"] == rp_config.MODE_DEFAULT, _reset["mode"])
    check("还原默认把档位换回默认", _reset["tier"] == rp_config.TIER_DEFAULT, _reset["tier"])
    check("还原默认把思考强度换回默认", _reset["reasoning_effort"] == rp_config.REASONING_DEFAULT,
          _reset["reasoning_effort"])
    check("还原默认把创意程度换回默认", _reset["creativity"] == rp_config.CREATIVITY_DEFAULT,
          _reset["creativity"])
    _after = client.get("/api/config").get_json()
    check("还原默认后上下文跟着档位", _after["writing"]["context_limit"] == rp_config.TIER_LIMITS["basic"]["context"],
          str(_after["writing"]["context_limit"]))
    check("还原默认不动模型选择",
          _after["model"] == _before["model"] and _after["provider"] == _before["provider"],
          _after["model"])

    # 弹窗结构：底部不再有统一保存，三节各有自己的保存按钮
    _html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("底部统一保存按钮已删除", 'id="prefs-save"' not in _html)
    check("底部换成还原默认", 'id="prefs-reset"' in _html)
    # 前端是裸 ES module，这一条挡的是“整行被拼了两次”那种修改手误：
    # 重复后 export 掉进了函数体，浏览器按 module 解析直接报
    # Unexpected token 'export'，而 node --check 把它当嵌套函数放行。所以只能自己查。
    _js_bad = []
    for _f in sorted((ROOT / "static" / "js").glob("*.js")):
        for _i, _ln in enumerate(_f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\S\s+export\s+(function|const|let|class|default)\b", _ln) \
                    or _ln.count("export function") > 1:
                _js_bad.append("%s:%d" % (_f.name, _i))
    # 设置面板里同一种控件只能有一套样式。备份那几个旧类名一旦回归，说明又拆出了分叉
    _css = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    # 只查 class 属性里的类名；backup-msg 是个 id，不算
    _cls = set(re.findall(r'class="([^"]+)"', _html))
    _used = set()
    for c in _cls:
        _used.update(c.split())
    _dead = [c for c in ("backup-toggle", "bk-field", "backup-actions", "backup-msg")
             if c in _used or "." + c + " {" in _css or "." + c + "," in _css]
    check("设置控件样式已统一", not _dead, ", ".join(_dead))
    check("勾选行共用 prefs-check", 'class="prefs-check"' in _html and ".prefs-check" in _css)

    # 语音的两种用法是二选一，不是两个独立开关
    _spmodes = re.findall(r'data-smode="(\w+)"', _html)
    check("语音模式二选一", _spmodes == ["stream", "manual"], str(_spmodes))
    check("旧的 stream 开关已撤", 'id="sp-stream"' not in _html)

    check("export 都顶格（没被吞进函数体）", not _js_bad, ", ".join(_js_bad[:4]))

    check("各节各有保存按钮", _html.count('class="prefs-save"') == 5,
      str(_html.count('class="prefs-save"')))  # 生图、语音、记忆各自保存
    check("保存按钮分别标注",
      all('data-save="%s"' % k in _html
          for k in ("model", "writing", "image", "speech", "memory")))
    check("外观节没有多余保存按钮", 'data-save="look"' not in _html)

    # 遮罩关闭必须同时看按下点，否则从弹窗里拖到遮罩上松手会整窗消失
    _main = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
    check("遮罩关闭收成一个函数", "function bindBackdropClose" in _main)
    check("三个弹窗都走同一条路径", _main.count("bindBackdropClose(") == 4,
          str(_main.count("bindBackdropClose(")))
    check("按下点也参与判定", "e.target === el && onBackdrop && !moved" in _main)
    check("拖动超过阈值不算点击", "> 8" in _main.split("function bindBackdropClose")[1][:600])

    # 38. 提供方：内置不可删、可自建、ollama 不吃手填模型名、错配会被挡
    check("内置提供方只有三个", list(rp_config.PROVIDERS) == ["ollama", "deepseek", "openai"])
    check("内置的不带 custom 标记", rp_config.provider_public("deepseek")["custom"] is False)

    _ok = client.post("/api/providers/custom1", json={
        "label": "中转站", "base_url": "https://relay.example/v1",
        "api_key": "sk-test", "models": "a/b, c/d"})
    check("能新建自定义提供方", _ok.status_code == 200, _ok.get_data(as_text=True)[:120])
    _made = _ok.get_json()
    check("自定义带 custom 标记", _made["custom"] is True)
    check("自定义进得了提供方列表", "custom1" in rp_config.provider_ids(), str(rp_config.provider_ids()))
    check("自定义算可用", rp_config.provider_usable("custom1"))
    check("自定义端点拼对", rp_config.provider_endpoint("custom1") == "https://relay.example/v1/chat/completions",
          rp_config.provider_endpoint("custom1"))
    check("自定义下模型能选中", rp_config.set_current_model("custom1", "a/b") == ("custom1", "a/b"))

    _noname = client.post("/api/providers/custom9", json={"base_url": "https://x/v1"})
    check("没有名字的新提供方被拒", _noname.status_code == 400, str(_noname.status_code))

    check("内置提供方不能删", client.delete("/api/providers/deepseek").status_code == 400)
    check("自定义能删", client.delete("/api/providers/custom1").status_code == 200)
    check("删完就消失", "custom1" not in rp_config.provider_ids())
    check("删掉在用的提供方会退回本地",
          rp_config.current_target()[0] == rp_config.DEFAULT_PROVIDER, str(rp_config.current_target()))

    # ollama 的模型名不接受手填：填了会把云端模型名混进本地列表，选中就 404
    rp_config.save_provider("ollama", {"models": "deepseek-flash", "base_url": "http://evil/v1"})
    _local = rp_config.provider_public("ollama")
    check("本地模型名手填被丢弃", _local["models"] == [], str(_local["models"]))
    check("本地地址不接受覆盖", "evil" not in _local["base_url"], _local["base_url"])

    # provider 与 model 错配要被挡住，否则请求会打到错误端点然后 404
    client.post("/api/providers/custom2", json={"label": "X", "base_url": "https://x/v1",
                                                "api_key": "k", "models": "only-this"})
    _bad = client.post("/api/model", json={"provider": "custom2", "model": "别的模型"})
    check("错配的模型名被拒", _bad.status_code == 400, str(_bad.status_code))
    check("配对的模型名能设", client.post("/api/model", json={"provider": "custom2", "model": "only-this"}).status_code == 200)
    client.post("/api/model", json={"provider": "ollama", "model": "dmtx/qwen3.5-9b-abliterated:latest"})
    client.delete("/api/providers/custom2")

    # 重启后自定义提供方还在
    rp_config.save_provider("custom3", {"label": "留存检查", "base_url": "https://keep/v1",
                                        "api_key": "k2", "models": "m1"})
    rp_config.load_settings()
    check("重新加载后自定义提供方还在", "custom3" in rp_config.provider_ids())
    check("名字也读回来了", rp_config.provider_public("custom3")["label"] == "留存检查")
    client.delete("/api/providers/custom3")

    # 界面结构
    _html2 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("有起名输入框", 'id="p-label"' in _html2)
    check("有删除按钮", 'id="p-del"' in _html2)
    _main2 = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
    check("下拉里有新增项", "新增提供方" in _main2)
    check("设置面板用全量提供方列表", "state.allProviders || state.providers" in _main2)

    # 39. 回合平衡（跟着用户输入密度走）+ 时间线注入
    def _sess(text, time=""):
        st = {"time": time} if time else {}
        return {"turn": 3, "mode": "rp", "user_name": "我",
                "characters": [{"name": "甲", "role": "守灯人"}],
                "status": st, "messages": [{"role": "user", "content": text}]}

    check("极短输入判成 thin", rp_prompts.input_density(_sess("我点头。"))[0] == "thin")
    check("长段动作判成 thick",
          rp_prompts.input_density(_sess("我推开门，抬手挡了一下灯，转身把包扔在椅子上，走过去拉开窗帘。"))[0] == "thick")
    check("中等输入判成 normal",
          rp_prompts.input_density(_sess("我把外套挂在门边，问他今晚还走不走。"))[0] == "normal")
    _thin = rp_prompts.input_density(_sess("我点头。"))[1]
    _thick = rp_prompts.input_density(_sess("我推开门，抬手挡了一下灯，转身把包扔在椅子上，走过去拉开窗帘。"))[1]
    # 三档的目标区间必须是设置里那个原值：程序不替用户改他自己设的数。
    # 曾经按下限换算过 thin 22~45 / thick 45~270，那是为只会凑字的模型压的
    _mid = rp_prompts.input_density(_sess("我把外套挂在门边，抬头看了他一眼。"))[1]
    # 这里 _sess 是 rp 模式，所以区间的上限是「旁白 + 角色言行」的合计
    _wset = rp_config.writing()
    _expect = (_wset["narrator_min"] + _wset["line_min"],
               _wset["narrator_max"] + _wset["line_max"])
    check("三档的字数区间都等于设置值",
          _thin == _mid == _thick == _expect,
          "%s / %s / %s vs 设置 %s" % (_thin, _mid, _thick, _expect))
    check("上限不再随极短输入暴涨",
          rp_prompts.input_density(_sess("我点头。"))[1][1] <= 460,
          str(rp_prompts.input_density(_sess("我点头。"))[1]))

    def _tail_of(sess):
        return rp_prompts.build_messages(sess, "甲")[-1]["content"]

    check("极短时要求别替用户往下写", "别替我把后面几步走完" in _tail_of(_sess("我点头。")))
    check("长段时要求接着往下写",
          "接着写接下来的反应和后果" in _tail_of(_sess(
              "我推开门，抬手挡了一下灯，转身把包扔在椅子上，走过去拉开窗帘。")))
    # 三档的推进量提示各不相同：短句收着写，中等对齐，长段跟上
    check("长段时要跟上跨度",
          "跟上这个跨度" in _tail_of(_sess(
              "我推开门，抬手挡了一下灯，转身把包扔在椅子上，走过去拉开窗帘。")))
    check("中等时要求同跨度对齐",
          "按同样的跨度往下接" in _tail_of(_sess("我把外套挂在门边，问他今晚还走不走。")))

    check("没有时间就不提时间", "上一轮结束时是" not in _tail_of(_sess("我点头。")))
    check("有时间就把上一轮的时间写进去", "上一轮结束时是「深夜」" in _tail_of(_sess("我点头。", "深夜")))
    check("要求时间自然推进", "自然往下走" in _tail_of(_sess("我点头。", "深夜")))
    check("提醒补过渡", "交代清过了多久" in _tail_of(_sess("我点头。", "深夜")))

    # 刷新页面不该把还在生成的会话判成"没答上"
    _ui = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("刷新后会先看后端忙不忙", "state.session.busy" in _ui)
    check("忙的时候显示正在写", "AI 正在写这一轮" in _ui)
    check("会盯着会话等它写完", "setInterval" in _ui and "sess.busy" in _ui)
    check("角色弹层用状态不用设定", "['设定', c.role]" not in _ui)
    check("顶栏带场景和时间", "['location', '地点']" in _ui and "['time', '时间']" in _ui)
    _css = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    check("hidden 属性不会被 display 盖掉", "[hidden] { display: none !important; }" in _css)

    # 40. 流式停止（草稿入库）+ Markdown 导出
    _sp = client.post("/api/sessions", json={}).get_json()
    client.put("/api/sessions/%s" % _sp["id"], json={
        "title": "导出检查", "mode": "rp", "user_name": "我",
        "characters": [{"name": "甲", "role": "守灯人", "state": "靠在门边"}],
        "world": "海边有座孤塔。"})
    rp_storage.save_session(dict(rp_storage.load_session(_sp["id"]), messages=[
        {"role": "user", "content": "我推门进去。"},
        {"role": "assistant", "content": "你来了。", "speaker": "甲", "narrator": "门轴响了一声。"},
    ], status={"location": "灯塔二层", "time": "深夜", "present": ["甲"]},
        facts=[{"fact": "钥匙在抽屉里"}], turn=2))

    _r = client.post("/api/sessions/%s/commit_partial" % _sp["id"],
                     json={"content": "他没抬头，只把灯芯挑亮了一点。", "speaker": "甲"})
    check("草稿能入库", _r.status_code == 200, str(_r.status_code))
    _msgs = _r.get_json()["messages"]
    check("草稿带 partial 标记", _msgs[-1].get("partial") is True)
    check("草稿带说话人", _msgs[-1].get("speaker") == "甲")
    check("草稿进了历史", len(_msgs) == 3, str(len(_msgs)))
    check("空草稿被拒",
          client.post("/api/sessions/%s/commit_partial" % _sp["id"], json={"content": "   "}).status_code == 400)

    _md = client.get("/api/sessions/%s/export.md" % _sp["id"])
    check("导出返回 200", _md.status_code == 200)
    check("导出是 markdown", "markdown" in _md.headers.get("Content-Type", ""),
          _md.headers.get("Content-Type"))
    check("导出带附件名", "filename*=UTF-8" in _md.headers.get("Content-Disposition", ""),
          _md.headers.get("Content-Disposition"))
    _text = _md.get_data(as_text=True)
    check("导出有标题", _text.startswith("# 导出检查"), _text[:20])
    check("用户消息渲染成引用", "> **我**" in _text)
    check("旁白单独成行", "*门轴响了一声。*" in _text)
    check("角色言行带名字", "**甲**：你来了。" in _text)
    check("草稿有标注", "停止后保留的草稿" in _text)
    check("附录有状态", "## 结尾时的状态" in _text and "灯塔二层" in _text)
    check("附录有账本", "## 事实账本" in _text and "钥匙在抽屉里" in _text)
    check("导出不存在的会话 404", client.get("/api/sessions/nope/export.md").status_code == 404)
    client.delete("/api/sessions/%s" % _sp["id"])

    # 前端结构：停止按钮换掉发送、草稿两条出路、导出入口
    _h = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("有停止按钮", 'id="btn-stop"' in _h)
    check("有导出按钮", 'id="btn-export"' in _h)
    _c = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    check("生成中把发送换成停止", "showStopButton" in _c and "hideStopButton" in _c)
    check("停止走 AbortController", "stopper.abort" in _c)
    # 以前停止是把半截画成 DOM 草稿，可 finally 里 refresh 会整表重绘，
    # 草稿不在 s.messages 里，连按钮一起被抹掉。现在半截由后端存下来，
    # 前端只等它收尾后重绘，按钮自然就在
    check("停止先通知后端", "/api/chat/stop" in _c)
    check("停止后等后端收尾再拉", "waitNotBusy" in _c and "state.stopped" in _c)
    check("停止时不谎报模型失败", "你停止了这一轮" in
          (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8"))
    _api = (ROOT / "static" / "js" / "api.js").read_text(encoding="utf-8")
    check("streamSSE 接受外部中止信号", "signal }" in _api or "signal)" in _api)

    # 41. 一般模式必须把 AI 自己写的旁白喂回上下文（否则每轮都从头起笔）
    _nm = {
        "title": "一般模式", "mode": "normal", "user_name": "我",
        "characters": [{"name": "甲", "role": "守灯人"}],
        "status": {"present": ["甲"], "location": "灯塔"},
        "turn": 3,
        "messages": [
            {"role": "user", "content": "我推门进去。"},
            {"role": "assistant", "content": "", "narrator": "门轴响了一声，屋里只有一盏灯。"},
            {"role": "user", "content": "我问他为什么不开灯。"},
            {"role": "assistant", "content": "", "narrator": "他没回答，只是把灯芯挑亮了些。"},
        ],
    }
    _bm = rp_prompts.build_messages(_nm, None)
    _asst = [m for m in _bm if m["role"] == "assistant"]
    check("一般模式不丢 AI 历史", len(_asst) == 2, "assistant 条数 %d" % len(_asst))
    check("旁白按 assistant 原样回放",
          any("门轴响了一声" in m["content"] for m in _asst))
    check("两次旁白都在",
          any("灯芯挑亮" in m["content"] for m in _asst))
    _pairs = [(a["role"], b["role"]) for a, b in zip(_bm, _bm[1:])]
    check("没有连续两条 user 挨着", ("user", "user") not in _pairs)

    # 42. 从这里重写要连轮次和账本一起退，否则 turn 会飘到几十轮
    _rw = client.post("/api/sessions", json={}).get_json()
    _rs = rp_storage.load_session(_rw["id"])
    _rs["messages"] = [
        {"role": "user", "content": "一", "turn": 0},
        {"role": "assistant", "content": "回一", "speaker": "甲", "turn": 1},
        {"role": "user", "content": "二", "turn": 1},
        {"role": "assistant", "content": "回二", "speaker": "甲", "turn": 2},
        {"role": "user", "content": "三", "turn": 2},
        {"role": "assistant", "content": "回三", "speaker": "甲", "turn": 9},
        {"role": "user", "content": "四", "turn": 9},
    ]
    _rs["turn"] = 9
    _rs["facts"] = [
        {"turn": 0, "fact": "第一件事", "state": "active"},
        {"turn": 5, "fact": "后来的事", "state": "active"},
    ]
    rp_storage.save_session(_rs)
    _back = client.post("/api/sessions/%s/rewind" % _rw["id"], json={"index": 2}).get_json()
    check("重写把轮次退回去", _back["turn"] == 1, str(_back["turn"]))
    check("重写把消息截断", len(_back["messages"]) == 2, str(len(_back["messages"])))
    check("重写退掉分叉点之后的账本",
          [f["fact"] for f in _back["facts"]] == ["第一件事"],
          str([f["fact"] for f in _back["facts"]]))
    check("重写不删分叉点之前的事", len(_back["facts"]) >= 1)
    _br = client.post("/api/sessions/%s/branch" % _rw["id"], json={"index": 1}).get_json()
    check("分叉同样退回轮次", _br["turn"] == 1, str(_br["turn"]))
    check("分叉同样过滤账本", [f["fact"] for f in _br["facts"]] == ["第一件事"],
          str([f["fact"] for f in _br["facts"]]))
    client.delete("/api/sessions/%s" % _rw["id"])
    client.delete("/api/sessions/%s" % _br["id"])

    # 43. 账本注入不再写"第几轮"：模型不知道轮次，写个虚高的数字只会让它时间感错乱
    _fs = {"title": "账本", "mode": "rp", "user_name": "我", "turn": 3,
           "facts": [{"turn": 28, "fact": "钥匙在抽屉里", "state": "active"}]}
    _fm = rp_prompts.build_messages(_fs, None)
    _ftext = chr(10).join(m["content"] for m in _fm)
    check("账本注入不带轮次", "第 28 轮" not in _ftext)
    check("账本事实本身还在", "钥匙在抽屉里" in _ftext)

    # 44. 改了自己的话：记下 edited、问要不要重生成
    _es = client.post("/api/sessions", json={}).get_json()
    _esess = rp_storage.load_session(_es["id"])
    _esess["messages"] = [
        {"role": "user", "content": "我推门进去。"},
        {"role": "assistant", "content": "你来了。", "speaker": "甲"},
    ]
    rp_storage.save_session(_esess)
    _e1 = client.put("/api/sessions/%s/message" % _es["id"],
                     json={"index": 0, "content": "我推门进去，风跟着灌了进来。"}).get_json()
    check("改过内容就打 edited 标记", _e1["messages"][0].get("edited") is True)
    check("内容确实换了", _e1["messages"][0]["content"] == "我推门进去，风跟着灌了进来。")
    check("后面的回复没被删", len(_e1["messages"]) == 2)
    _e2 = client.put("/api/sessions/%s/message" % _es["id"],
                     json={"index": 0, "content": "我推门进去，风跟着灌了进来。"}).get_json()
    check("原样再存不会重复动", _e2["messages"][0].get("edited") is True)
    check("还是只有一条用户消息",
          sum(1 for m in _e2["messages"] if m["role"] == "user") == 1)
    client.delete("/api/sessions/%s" % _es["id"])

    _edjs = (ROOT / "static" / "js" / "msgops.js").read_text(encoding="utf-8")
    check("内容变了才问要不要重生成", "text !== original && hasAfter(index)" in _edjs)
    check("问的时候给两个出路", "ask-yes" in _edjs and "就这样" in _edjs)
    check("点重新生成走回退重写", "rewrite(index)" in _edjs)
    _uijs = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("消息能渲染已编辑标", "edited-tag" in _uijs and "m.edited" in _uijs)

    # 45. 压缩要有两个闸门：字符超限、或者条数超了历史能带的量
    rp_config.save_tier("basic", persist=False)
    _calls = []
    _orig_model_text = rp_context.model_text
    rp_context.model_text = lambda m, **kw: (_calls.append(1), "提要：两人在灯塔里过了一夜。")[1]
    try:
        _cs = rp_storage.new_session()
        _cs["mode"] = "normal"
        _cmsgs = []
        for _i in range(10):
            _cmsgs.append({"role": "user", "content": "第%d句：" % _i + "我往里走了一步。" * 6,
                           "turn": _i})
            _cmsgs.append({"role": "assistant", "content": "",
                           "narrator": "第%d段：" % _i + "灯影在墙上晃。" * 6, "turn": _i + 1})
        _cs["messages"] = _cmsgs
        _cs["turn"] = 10
        rp_storage.save_session(_cs)
        _chars = rp_context.context_tokens(_cs)
        check("短消息几十条时字符远没到上限", _chars < rp_config.writing()["context_limit"],
              str(_chars))
        check("条数超了历史能带的量", len(_cmsgs) > rp_config.tier_limits()["history_msgs"])
        _ok = rp_context.compress_session(_cs["id"])
        check("条数超限也触发压缩", _ok is True)
        check("压缩确实调了一次模型", len(_calls) == 1, str(len(_calls)))
        _after = rp_storage.load_session(_cs["id"])
        check("压缩一条消息都不删", len(_after["messages"]) == len(_cmsgs),
              "%d vs %d" % (len(_after["messages"]), len(_cmsgs)))
        check("压缩只推游标", int(_after.get("compressed_upto") or 0) > 0,
              str(_after.get("compressed_upto")))
        _histafter = [m for m in rp_prompts.build_messages(_after, None) if m["role"] != "system"]
        check("游标之后的历史条数够带满",
              len(_histafter) >= rp_config.tier_limits()["history_msgs"] - 1,
              "%d" % len(_histafter))
        check("压缩后留下摘要", bool((_after.get("summary") or "").strip()))
        check("游标落在用户发言上",
              _after["messages"][int(_after["compressed_upto"])].get("role") == "user",
              _after["messages"][int(_after["compressed_upto"])].get("role"))
        check("压缩后字符变少", rp_context.context_tokens(_after) < _chars)
        check("刚压完不会重复压", rp_context.compress_session(_cs["id"]) is False)
        # 换到更大档位之后，装得下的会话要被放回来：压缩只推游标，原文还在
        # 从 basic(8000) 换 advanced(32000) 时游标不回退，用户看到的就是「换模型数据丢了」
        _rc = rp_api._reclaim_context()
        _rc_after = rp_storage.load_session(_cs["id"])
        check("抬高上限后装得下的会话从摘要里放回来",
              int(_rc_after.get("compressed_upto") or 0) == 0
              and not (_rc_after.get("summary") or "").strip(),
              str((_rc, _rc_after.get("compressed_upto"),
                   len(_rc_after.get("summary") or ""))))
        # 装不下的必须原样留着，否则超出上限反而更糟
        _big = rp_storage.new_session("超大会话")
        _big["messages"] = [{"role": "user" if i % 2 == 0 else "assistant",
                             "content": "很长的内容" * 400,
                             "turn": i // 2} for i in range(60)]
        _big["compressed_upto"] = 20
        _big["summary"] = "前情提要"
        _big["turn"] = 30
        rp_storage.save_session(_big)
        rp_api._reclaim_context()
        _big_after = rp_storage.load_session(_big["id"])
        check("装不下的会话不回收",
              int(_big_after.get("compressed_upto") or 0) == 20,
              str(_big_after.get("compressed_upto")))
        check("没有白调第二次模型", len(_calls) == 1, str(len(_calls)))
        # 摘要要进 system 提示，否则等于没留
        _built = rp_prompts.build_messages(_after, None)
        check("摘要进了上下文", "两人在灯塔里过了一夜" in _built[0]["content"])
        _p = rp_storage.session_path(_cs["id"])
        if _p:
            os.remove(_p)
    finally:
        rp_context.model_text = _orig_model_text

    # 46. 压缩失败不能每轮都重试，得有退避
    _backoff_calls = []
    _orig_compress = rp_context.compress_session
    def _boom_compress(sid, *a, **k):
        _backoff_calls.append(sid)
        raise RuntimeError("离线自检：压缩失败")
    rp_context.compress_session = _boom_compress
    try:
        rp_context.background_compress("tts-backoff-probe")
        _wait_until(lambda: len(_backoff_calls) >= 1, 2)
        _wait_until(lambda: "tts-backoff-probe" not in
                    getattr(rp_context, "_compress_inflight", set()), 2)
        time.sleep(0.05)
        rp_context.background_compress("tts-backoff-probe")
        time.sleep(0.25)
        _backoff_n = len(_backoff_calls)
    finally:
        rp_context.compress_session = _orig_compress
        getattr(rp_context, "_compress_fail_at", {}).pop("tts-backoff-probe", None)
        getattr(rp_context, "_compress_inflight", set()).discard("tts-backoff-probe")
    check("压缩失败有退避", _backoff_n == 1, str(_backoff_n))
    # 切点对齐用户发言已经由上面「游标落在用户发言上」的行为断言锁住

    # 47. 重写砍进摘要范围时，游标要退，保证重写点前面还留着原文
    _rs2 = client.post("/api/sessions", json={}).get_json()
    _sv = rp_storage.load_session(_rs2["id"])
    _sv["messages"] = [{"role": "user" if i % 2 == 0 else "assistant",
                        "content": "m%d" % i, "turn": i} for i in range(20)]
    _sv["turn"] = 20
    _sv["compressed_upto"] = 12
    _sv["summary"] = "更早的提要"
    rp_storage.save_session(_sv)
    _rb = client.post("/api/sessions/%s/rewind" % _rs2["id"], json={"index": 6}).get_json()
    check("重写砍进摘要范围时游标退回", int(_rb.get("compressed_upto") or 0) == 0,
          str(_rb.get("compressed_upto")))
    _rb2 = client.post("/api/sessions/%s/rewind" % _rs2["id"], json={"index": 18}).get_json()
    check("重写点在摘要范围外时游标不动", int(_rb2.get("compressed_upto") or 0) == 0,
          str(_rb2.get("compressed_upto")))
    client.delete("/api/sessions/%s" % _rs2["id"])

    # 48. 角色弹窗只留状态和近况；删除提供方按钮改成图标
    _uijs2 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    _pop = _uijs2[_uijs2.index("function toggleCharPop"):]
    _pop = _pop[:_pop.index("function ", 40)]
    check("角色弹窗不写时间", "status.time" not in _pop)
    check("角色弹窗仍写状态", "c.state" in _pop)
    _html2 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("删除按钮是图标", 'class="del-btn"' in _html2 and 'id="p-del"' in _html2)
    check("删除按钮有可读名称", 'aria-label="删除这个自定义提供方"' in _html2)
    check("删除按钮不再是文字按钮", ">删除</button>" not in _html2)
    _css2 = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    check("删除按钮有危险色悬停", ".del-btn:hover" in _css2 and "var(--danger)" in _css2)
    check("删除按钮有键盘焦点样式", ".del-btn:focus-visible" in _css2)

    # 49. 切档位要连「压缩后留几条」一起换
    for _t, _want in (("basic", 16), ("standard", 40), ("advanced", 60)):
        client.post("/api/writing", json={"tier": _t})
        _cf = client.get("/api/config").get_json()
        check("切到%s档后保留条数跟着变" % _t,
              _cf["writing"]["keep_recent"] == _want,
              "%d vs %d" % (_cf["writing"]["keep_recent"], _want))
        check("%s档的 tier_keep 一致" % _t, _cf["tier_keep"] == _want, str(_cf["tier_keep"]))
        check("%s档上下文预算也跟着换" % _t,
              _cf["writing"]["context_limit"] == rp_config.TIER_LIMITS[_t]["context"],
              str(_cf["writing"]["context_limit"]))
    # 面板显示的值要等于压缩真正会留的值
    _pv = client.post("/api/sessions", json={}).get_json()
    client.post("/api/writing", json={"tier": "advanced"})
    _ci = client.get("/api/sessions/%s" % _pv["id"]).get_json()["context"]
    check("面板的保留条数等于实际生效值", _ci["keep_recent"] == 60, str(_ci["keep_recent"]))
    client.delete("/api/sessions/%s" % _pv["id"])
    client.post("/api/writing", json={"tier": "basic"})

    # 50. 顶栏那一行显示当前状态
    _uijs3 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("顶栏画当前状态", "sub-state" in _uijs3 and "🧭" in _uijs3)
    for _f, _lab in (("location", "地点"), ("time", "时间"), ("relations", "关系"),
                     ("goal", "目标")):
        check("顶栏带%s" % _lab, "['%s', '%s']" % (_f, _lab) in _uijs3)
    # 物品归人，不再挤在状态行里
    check("顶栏不带物品", "['items', '物品']" not in _uijs3)
    check("数组型字段会拼成顿号", "Array.isArray(v)" in _uijs3)

    # 51. 四个字数设置合起来决定一轮的总量
    _ws = {"turn": 1, "mode": "rp", "user_name": "我",
           "characters": [{"name": "甲", "role": "守灯人"}],
           "status": {}, "messages": [{"role": "user", "content": "我把外套挂在门边，问他今晚还走不走。"}]}
    _w = rp_config.writing()
    _total = _w["narrator_max"] + _w["line_max"]
    for _t in ("basic", "standard", "advanced"):
        rp_config.save_tier(_t, persist=False)
        _bd = rp_prompts.build_system_prompt(_ws, "甲")
        check("%s档的规则给出合计上限" % _t, ("不超过 %d 字" % _total) in _bd)
    rp_config.save_tier("basic", persist=False)
    _nb = rp_prompts.build_system_prompt(dict(_ws, mode="normal"), None)
    # 一般模式是一整段连贯叙述，没有「每个角色一段」，所以不叠加角色言行
    # 一般模式是把 rp 拆开的那几段合成一段，字数也该是合计：
    # 只算旁白的话人物干脆不说话了，等于换个方式写 rp
    check("一般模式用旁白加角色言行的合计",
          ("%d~%d 字" % (_w["narrator_min"] + _w["line_min"],
                          _w["narrator_max"] + _w["line_max"])) in _nb,
          _nb[_nb.find("每次"):][:40])
    # 改设置，规则和尾巴都要跟着变
    rp_config.save_writing({"line_max": 120}, persist=False)
    _bd2 = rp_prompts.build_system_prompt(_ws, "甲")
    check("调小台词上限后合计上限跟着降",
          ("不超过 %d 字" % (_w["narrator_max"] + 120)) in _bd2)
    _tl = rp_prompts.build_messages(_ws, "甲")[-1]["content"]
    _tl_hi = rp_prompts.input_density(_ws)[1][1]
    _tl_lo = rp_prompts.input_density(_ws)[1][0]
    # 设定生成的字数：换档位时和 context_limit 一样被自动重写
    import re as _re
    def _gen_range():
        _p = rp_prompts.build_field_prompt("world", world="海边的灯塔")
        _m = _re.search(r"补全成 (\d+)~(\d+) 字", _p)
        return (int(_m.group(1)), int(_m.group(2))) if _m else None
    _GEN_KEYS = ("gen_role_min", "gen_role_max", "gen_world_min",
                 "gen_world_max", "gen_open_min", "gen_open_max")
    _backup_gen = {k: rp_config.writing()[k] for k in _GEN_KEYS}
    # 三类各一组，比例 1 : 1.67 : 1.33（初级 120~180 / 200~300 / 160~240）
    for _t2, _want4 in (("basic", ((120, 180), (200, 300), (160, 240))),
                        ("standard", ((240, 360), (400, 600), (320, 480))),
                        ("advanced", ((320, 520), (533, 866), (426, 693)))):
        rp_config.save_tier(_t2, persist=False)
        _got = (rp_prompts.gen_range("character"), rp_prompts.gen_range("world"),
                rp_prompts.gen_range("opening"))
        check("%s档三类设定字数自动填好" % _t2, _got == _want4, str(_got))
        # 光算出来没用，得真的写进设置，前端才看得到
        _stored = tuple(rp_config.writing()[k] for k in _GEN_KEYS)
        check("%s档的数字写进了设置" % _t2,
              _stored == (_want4[0][0], _want4[0][1], _want4[1][0], _want4[1][1],
                          _want4[2][0], _want4[2][1]), str(_stored))
    # 手改之后不切档位就该保留，切了才被重写
    rp_config.save_writing({"gen_world_min": 300, "gen_world_max": 400}, persist=False)
    check("手改的只影响世界观",
          (rp_prompts.gen_range("world"), rp_prompts.gen_range("character"),
           rp_prompts.gen_range("opening"))
          == ((300, 400), (320, 520), (426, 693)))
    check("世界观 prompt 用手改值", _gen_range() == (300, 400), str(_gen_range()))
    rp_config.save_tier("basic", persist=False)
    check("切档位把手改的值冲掉", rp_prompts.gen_range("world") == (200, 300),
          str(rp_prompts.gen_range("world")))
    rp_config.save_writing(_backup_gen, persist=False)
    check("尾巴里写了区间两头", ("这一轮写 %d~%d 字" % (_tl_lo, _tl_hi)) in _tl, _tl[-120:])
    _wn = rp_config.writing()
    check("尾巴上限等于设置里的合计",
          _tl_hi == _wn["narrator_max"] + _wn["line_max"],
          "%s vs %s" % (_tl_hi, _wn["narrator_max"] + _wn["line_max"]))
    rp_config.save_writing({"line_max": _w["line_max"]}, persist=False)

    # 52. 一般模式也要认【新角色】【变化】，这两块以前被整段跳过
    _NL = chr(10)
    _raw = ("雨点砸在窗户上。" + _NL + "【新角色】" + '{"name": "丁", "role": "杂货铺女儿"}'
            + _NL + "【变化】" + '{"name": "乙", "change": "开始招呼新人"}'
            + _NL + "[[地点：客厅|时间：深夜]]")
    _n = rp_characters.parse_turn(_raw, None)
    check("一般模式能认出新角色", (_n["new_character"] or {}).get("name") == "丁",
          str(_n["new_character"]))
    check("一般模式能认出变化", len(_n["updates"]) == 1 and _n["updates"][0]["name"] == "乙",
          str(_n["updates"]))
    check("一般模式也能读到状态行", _n["status"].get("location") == "客厅", str(_n["status"]))
    check("新角色那行不留在正文里", '"name"' not in _n["narrator"] and "新角色" not in _n["narrator"],
          _n["narrator"])
    check("第一个标签之前的正文没被吞", _n["narrator"].startswith("雨点砸在窗户上"), _n["narrator"])
    _n2 = rp_characters.parse_turn("他念了一句【别过来】，转身走了。", None)
    check("正文里普通的方括号不吞内容", "别过来" in _n2["narrator"], _n2["narrator"])
    _n3 = rp_characters.parse_turn("雨还在下。【新角色】{坏掉的 json", None)
    check("写坏的新角色不吞正文", "雨还在下" in _n3["narrator"], _n3["narrator"])

    # 53. 高级档也要提醒写状态行，不然聊久了状态就不更新了
    rp_config.save_tier("advanced", persist=False)
    _ts = {"turn": 2, "mode": "normal", "user_name": "我", "characters": [],
           "status": {}, "messages": [{"role": "user", "content": "我把外套挂在门边。"}]}
    _adv_msgs = rp_prompts.build_messages(_ts, None)
    _nb2 = rp_prompts.build_system_prompt(_ts, None)
    check("高级档尾巴提醒写状态行", "<StatusBlock>" in _adv_msgs[-1]["content"])
    # 两套格式并存时模型每轮都收到互相矛盾的要求，跟 system 里的必须一致
    check("高级档 system 与尾巴提醒格式一致",
          ("<StatusBlock>" in _nb2) == ("<StatusBlock>" in _adv_msgs[-1]["content"]))
    check("一般模式规则给了新角色格式", "【新角色】" in _nb2)
    check("一般模式规则给了人数上限", ("全场最多 %d 人" % rp_config.writing()["max_characters"]) in _nb2)
    rp_config.save_tier("basic", persist=False)

    # 54. 设置面板的底部按钮固定
    _html3 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("设置面板有独立滚动区", 'class="prefs-scroll"' in _html3)
    check("底部按钮在滚动区之外",
          _html3.index('class="prefs-scroll"') < _html3.index('id="prefs-reset"')
          and _html3.rindex("</div>", 0, _html3.index('id="prefs-reset"')) > _html3.index('class="prefs-scroll"'))
    _css2 = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    check("滚动区自己滚不带动底部", ".prefs-scroll" in _css2 and "flex: 1 1 auto" in _css2)
    check("底部按钮不参与滚动", "#prefs-modal .modal-actions" in _css2 and "flex: none" in _css2)
    check("高度按父容器算不写 vh", "max-height: 100%" in _css2)

    # 55. 旁白/叙述的样子：正常字，只留一道线做区分，收尾时不换脸
    _css3 = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    _ui4 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    _narr_css = _css3[_css3.index(".narrator {"):][:400]
    check("旁白不用灰字", "--text-dim" not in _narr_css and "color: var(--text)" in _narr_css, _narr_css[:120])
    check("旁白跟正文同一档字号", "font-size: var(--fs-m)" in _narr_css and "calc(" not in _narr_css.split("font-size")[1][:40])
    check("旁白留一道左边线做区分", "border-left: 2px solid" in _narr_css)
    check("旁白标签的样式还在", ".narr-tag" in _css3)
    check("标签内容来自故事名", "storyName()" in _ui4 and "label.textContent = tag" in _ui4)
    check("一般模式的流式也画成旁白块",
          "if (plain) {" in _ui4 and "const el = narratorNode(text || '')" in _ui4)
    check("流式和落盘共用同一套旁白结构",
          _ui4.count("narratorNode(") >= 4)

    # 56. 角色上限由设置决定，最高 10 个；一般模式也要真的写进角色表
    _cs = rp_storage.new_session()
    _cs["mode"] = "normal"
    _cs["characters"] = [{"name": "甲", "role": "主角", "state": "", "history": []}]
    rp_config.save_writing({"max_characters": 10}, persist=False)
    _NL2 = chr(10)
    for _i in range(1, 10):
        _t2 = rp_characters.parse_turn(
            "雨还在下。" + _NL2 + "【新角色】" + ('{"name": "角色%d", "role": "路人"}' % _i), None)
        rp_characters.upsert_character(_cs, _t2["new_character"])
    check("角色上限 10 能招满", len(_cs["characters"]) == 10, str(len(_cs["characters"])))
    check("第 11 个超出上限被拒",
          rp_characters.upsert_character(_cs, {"name": "第十一个"}) is None)
    check("调小上限不会踢掉已有角色", len(_cs["characters"]) == 10)
    rp_config.save_writing({"max_characters": 4}, persist=False)
    check("调小上限后不再收新人",
          rp_characters.upsert_character(_cs, {"name": "再来一个"}) is None)
    check("上限范围是 1 到 10", rp_config.WRITING_BOUNDS["max_characters"] == (1, 10),
          str(rp_config.WRITING_BOUNDS["max_characters"]))
    _html4 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("界面写的是角色上限不是同时在场",
          "角色上限" in _html4 and "同时在场角色上限" not in _html4)
    check("输入框 max 跟着改成 10", 'id="w-chars" type="number" min="1" max="10"' in _html4)

    # 57. 物品绑定角色 + 主角也在场上
    _src1, _st1 = rp_characters._take_mark_line("[[物品：乙=纱裙、皮鞭；甲=手机]]")
    check("物品能按人分开",
          _st1.get("items") == {"乙": "纱裙、皮鞭", "甲": "手机"}, str(_st1))
    _src2, _st2 = rp_characters._take_mark_line("[[物品：一把湿伞]]")
    check("不写名字还是公共物品", _st2.get("items") == "一把湿伞", str(_st2))
    _src3, _st3 = rp_characters._take_mark_line("[[物品：乙＝纱裙；公共的钥匙]]")
    check("全角等号也认", (_st3.get("items") or {}).get("乙") == "纱裙", str(_st3))
    _merged = rp_characters.merge_status({"items": {"乙": "纱裙", "甲": "手机"}},
                                         {"items": {"乙": "纱裙碎了"}})
    check("物品合并不冲掉别人",
          _merged["items"] == {"乙": "纱裙碎了", "甲": "手机"}, str(_merged))

    # 58. 角色满了要问用户，不能静默丢掉
    _full = rp_storage.new_session()
    _full["mode"] = "normal"
    rp_config.save_writing({"max_characters": 2}, persist=False)
    _full["characters"] = [{"name": "甲", "role": "", "state": "", "history": []},
                           {"name": "乙", "role": "", "state": "", "history": []}]
    _r = rp_characters.upsert_character(_full, {"name": "丙", "role": "新人"})
    check("满了先不登记", _r is None)
    check("但记下了待定角色", (_full.get("pending_character") or {}).get("name") == "丙",
          str(_full.get("pending_character")))
    rp_config.save_writing({"max_characters": 4}, persist=False)
    _chjs = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    _uijs2 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("前端会弹选择框", "askCharacterPick" in _chjs and "export function askCharacterPick" in _uijs2)
    check("选择框能选不要新角色", "不要新角色" in _uijs2)
    check("主角单独成格，不再混进在场名单", "put('主角：')" in _uijs2)
    check("主角也有自己的状态弹层", "if (!c && name === me)" in _uijs2)

    # 59. 圆桌式：一轮旁白 + 在场角色各自发言
    _round = ("夜深了，客厅只剩一盏灯。" + chr(10) + chr(10)
              + "【乙】她回过头：「你还没睡。」" + chr(10) + chr(10)
              + "【丙】她把膝盖抱得更紧了。")
    _r6 = rp_characters.parse_turn(_round, "", ["乙", "丙"])
    check("旁白和发言分开",
          _r6["narrator"].startswith("夜深") and len(_r6["lines"]) == 2, str(_r6["lines"]))
    check("每个在场角色各一条", [x["speaker"] for x in _r6["lines"]] == ["乙", "丙"],
          str(_r6["lines"]))
    check("认不出的名字不吞内容", "路人" not in _r6["narrator"])

    _r7 = rp_characters.parse_turn("开头。" + chr(10) + "【路人甲】他说了一句。", "", ["乙"])
    check("临时路人也能露脸", len(_r7["lines"]) == 1 and _r7["narrator"] == "开头。", str(_r7))
    check("rp 不再按轮次指定发言人", rp_characters.next_speaker({"mode": "rp", "turn": 3,
          "characters": [{"name": "A", "role": "", "state": "", "history": []}]}) == "")
    _rules_rp = rp_prompts.build_rules("我", "rp", "乙")
    check("规则要求先旁白再逐人发言",
          "旁白" in _rules_rp and "各写一段" in _rules_rp, _rules_rp[:90])

    # 60. 角色卡统一一条「状况」；物品只在他自己的弹层里
    _ui63 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("人物只留一条状况", "['近况'" not in _ui63)
    check("所有角色都有状况行", "rows.push(['状况'" in _ui63)
    check("状况只有当前一条，不再拼此前", "此前：" not in _ui63)
    # 后端也一样：state 就是 history 最后一条，两行都写等于同一句话喂两遍
    _blk63 = rp_prompts.build_character_block(
        [{"name": "甲", "role": "守灯人。", "state": "刚醒", "history": ["刚醒", "睡着了"]}],
        "", {"present": ["甲"], "away": []})
    check("角色卡只写一条状态", "｜状态：刚醒" in _blk63 and "近况" not in _blk63, _blk63)
    check("同一句状态不出现两次", _blk63.count("刚醒") == 1, _blk63)
    check("顶栏那行不再列物品", "['items', '物品']" not in _ui63)
    check("物品进角色弹层", "status.items[name]" in _ui63)

    # 61. 备份份数可调，上限 30
    check("备份份数有默认", rp_config.BACKUP_DEFAULTS.get("keep") == 30)
    check("备份份数有上界", rp_config.BACKUP_BOUNDS.get("keep") == (1, 30))
    _bk = rp_config.save_backup_conf({"keep": 99})
    check("超过 30 会被压回 30", _bk["keep"] == 30, str(_bk))
    rp_config.save_backup_conf({"keep": 30})
    _bjs = (ROOT / "static" / "js" / "backup.js").read_text(encoding="utf-8")
    check("界面上能填份数", "#backup-keep" in _bjs)
    _h64 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("输入框上限是 30", 'id="backup-keep" min="1" max="30"' in _h64)

    # 62. 角色弹层能点开，且不许用 state 当局部变量名（会撞上模块级 state，TDZ 直接崩）
    _ui65 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    _pop = _ui65[_ui65.index("export function toggleCharPop"):]
    _tail = chr(10) + "def "
    _pop = _pop[:_pop.index(_tail)] if _tail in _pop else _pop
    check("弹层里没有叫 state 的局部变量", "const state =" not in _pop and "let state =" not in _pop)
    check("状况行始终存在", "['状况'" in _pop)
    check("只要状况，不要额外的最近一行", "lastSaid" not in _pop and "['最近'" not in _pop)
    _clean_status = rp_characters.extract_status(
        "[[地点：屋|在场：无，甲，甲，乙，暂无]]")[1]
    check("在场名单会剔掉「无」这类占位",
          _clean_status.get("present") == ["甲", "乙"],
          str(_clean_status.get("present")))
    _many_status = rp_characters.extract_status(
        "[[在场：甲，乙，丙，丁，戊，己]]")[1]
    check("在场名单不再被角色数硬截断",
          _many_status.get("present") == ["甲", "乙", "丙", "丁", "戊", "己"],
          str(_many_status.get("present")))

    # 63. 四层对账：常量 / 界面 min-max / 磁盘现值 / 代码引用，任何一层对不上就报
    _html66 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    _UI_IDS = {
        "narrator_min": "w-narrator-min", "narrator_max": "w-narrator-max",
        "line_min": "w-line-min", "line_max": "w-line-max",
        "context_limit": "w-context", "keep_recent": "w-keep",
        "max_characters": "w-chars", "summary_chars": "w-summary",
        "every_minutes": "backup-minutes", "keep": "backup-keep",
    }
    _src66 = "".join(f.read_text(encoding="utf-8") for f in
                     sorted((ROOT / "rp").rglob("*.py")))
    for _k, _ui in _UI_IDS.items():
        _bounds = rp_config.WRITING_BOUNDS.get(_k) or rp_config.BACKUP_BOUNDS.get(_k)
        _tag = re.search(r'<input[^>]*id="%s"[^>]*>' % re.escape(_ui), _html66)
        check("界面有 %s 的输入框" % _k, bool(_tag), _ui)
        if _tag:
            _lo = re.search(r'min="(\d+)"', _tag.group(0))
            _hi = re.search(r'max="(\d+)"', _tag.group(0))
            check("界面 %s 的下限和常量一致" % _k,
                  _lo and int(_lo.group(1)) == _bounds[0],
                  "%s vs %s" % (_lo.group(1) if _lo else "缺", _bounds))
            check("界面 %s 的上限和常量一致" % _k,
                  _hi and int(_hi.group(1)) == _bounds[1],
                  "%s vs %s" % (_hi.group(1) if _hi else "缺", _bounds))
        check("配置键 %s 真的被用到" % _k, _src66.count('"' + _k + '"') >= 2,
              "只出现 %d 次" % _src66.count('"' + _k + '"'))
    # 档位里的每个键也得有人用，别留死配置
    for _k in ("context", "history_msgs", "role_chars", "facts", "anchor_every", "attempts"):
        check("档位键 %s 有人用" % _k, _src66.count('["%s"]' % _k) >= 1)

    # 64. 全文搜索 / 草稿 / 浮标 / 冲突提示
    _s67 = rp_storage.new_session(title="搜索测试")
    _s67["messages"] = [{"role": "user", "content": "我把青瓷瓶放回架子上了"},
                        {"role": "assistant", "narrator": "青瓷瓶在架子上晃了一下"}]
    rp_storage.save_session(_s67)
    _hit = client.get("/api/search?q=" + urllib.parse.quote("青瓷瓶")).get_json()
    check("全文搜索能命中正文", bool(_hit["hits"]), str(_hit)[:80])
    check("搜索带出轮次和片段",
          _hit["hits"] and _hit["hits"][0]["index"] == 0 and "青瓷瓶" in _hit["hits"][0]["snippet"])
    check("少于两个字不搜", client.get("/api/search?q=a").get_json()["hits"] == [])
    _ui67 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("草稿按会话 id 存本地", "rp-draft:" in _ui67 and "saveDraftSoon" in _ui67)
    check("草稿写入是 debounce 的", "clearTimeout(draftTimer)" in _ui67 and "}, 500)" in _ui67)
    _html67 = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("有「新消息」浮标", 'id="jump-latest"' in _html67)
    check("有冲突提示挂点", 'id="conflict-tip"' in _html67)
    _chat67 = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    check("发送前查物品归属", "function itemConflict" in _chat67 and "conflictPassed" in _chat67)
    check("发送后清掉草稿",
          "clearDraft(state.session.id)" in _chat67 and "export function clearDraft" in _ui67)
    check("清草稿时顺手取消尚未执行的写入",
          "clearTimeout(draftTimer);" in _ui67[_ui67.index("export function clearDraft"):][:400])
    check("单字物品不参与比对", "name.length < 2" in _chat67)
    check("冲突判定先看主角名下有没有",
          "const mine = new Set(split(items[me]))" in _chat67 and "if (mine.has(name)) continue;" in _chat67)
    check("同一件东西记在多人名下时全列出来",
          "found.set(name, [])" in _chat67 and "owners.join" in _chat67 and "hit.owner " not in _chat67)

    # 65. 数据层：乐观锁、半截幂等、取消标志、物品与事实分工
    _s68 = rp_storage.new_session(title="冲突测试")
    rp_storage.save_session(_s68)
    _stamp = rp_storage.load_session(_s68["id"])["updated_at"]
    try:
        rp_storage.save_session(dict(_s68), expect=_stamp - 5)
        check("旧版本写入会被拦下", False, "没抛 StaleSession")
    except rp_storage.StaleSession:
        check("旧版本写入会被拦下", True)
    _again = rp_storage.load_session(_s68["id"])
    check("正常版本能写",
          rp_storage.save_session(dict(_again), expect=_again["updated_at"]) is None)
    check("updated_at 是数值不是字符串",
          isinstance(rp_storage.current_stamp(_s68["id"]), (int, float)))

    # 半截入库不能和完整回复同时存两条
    _p68 = client.post("/api/sessions", json={}).get_json()
    _full = "他把钥匙放在桌上，转身走了。雨还在下。"
    client.post("/api/sessions/%s/commit_partial" % _p68["id"],
                json={"content": _full})
    _m68 = rp_storage.load_session(_p68["id"])["messages"]
    check("半截能入库", len(_m68) == 1 and _m68[0]["partial"])
    client.post("/api/sessions/%s/commit_partial" % _p68["id"],
                json={"content": "他把钥匙放在桌上，转身走了。"})
    _m68b = rp_storage.load_session(_p68["id"])["messages"]
    check("已存过的半截不重复插入", len(_m68b) == 1, str(len(_m68b)))

    # 断连和喊停必须分开：刷新页面只是不看了，不该把正在写的一轮掐掉。
    # 只有 /api/chat/stop 置位才算用户不要了。
    def _stop_probe_sid():
        _sid = client.post("/api/sessions", json={}).get_json()["id"]
        _row = rp_storage.load_session(_sid) or {}
        _row["mode"] = "rp"
        _row["user_name"] = "我"
        _row["characters"] = [{"name": "甲", "role": "", "state": "",
                               "history": []}]
        rp_storage.save_session(_row)
        return _sid

    def _last_msg(_sid):
        _msgs = (rp_storage.load_session(_sid) or {}).get("messages") or []
        return _msgs[-1] if _msgs else {}

    _disc_sid = _stop_probe_sid()
    _disc_release = threading.Event()
    _disc_orig_events = rp_api.completion_events
    def _disc_events(messages, **kw):
        yield {"type": "delta", "content": "【甲】前半句"}
        _disc_release.wait(5)
        yield {"type": "final", "text": TURN_TEXT, "attempts": 1,
               "reasoning": ""}
    rp_api.completion_events = _disc_events
    try:
        _disc_resp = client.post(
            "/api/chat", json={"session_id": _disc_sid, "message": "我推门。"},
            buffered=False)
        _disc_it = iter(_disc_resp.response)
        try:
            next(_disc_it)
        except StopIteration:
            pass
        _disc_resp.close()
        _disc_release.set()
        _disc_waited = _wait_until(lambda: not rp_storage.is_busy(_disc_sid), 5)
    finally:
        _disc_release.set()
        rp_api.completion_events = _disc_orig_events
    _disc_msgs = (rp_storage.load_session(_disc_sid) or {}).get("messages") or []
    check("断连不会掐掉正在写的一轮",
          _disc_waited and bool(_disc_msgs)
          and _disc_msgs[-1].get("role") == "assistant"
          and not _disc_msgs[-1].get("partial"),
          str([(m.get("role"), m.get("partial")) for m in _disc_msgs]))

    _part_sid = _stop_probe_sid()
    _part_orig_events = rp_api.completion_events
    def _part_events(messages, **kw):
        rp_storage.request_stop(_part_sid)
        yield {"type": "delta", "content": "【甲】半句话"}
        yield {"type": "stopped"}
    rp_api.completion_events = _part_events
    try:
        client.post("/api/chat", json={"session_id": _part_sid,
                                            "message": "我推门。"})
        _wait_until(lambda: not rp_storage.is_busy(_part_sid), 5)
    finally:
        _wait_until(lambda: not rp_storage.is_busy(_part_sid), 5)
        rp_storage.clear_stop(_part_sid)
        rp_api.completion_events = _part_orig_events
    _wait_until(lambda: _last_msg(_part_sid).get("partial") is True, 3)
    _part_msg = _last_msg(_part_sid)
    _part_body = ((_part_msg.get("content") or "")
                  + "".join(x.get("text") or ""
                              for x in (_part_msg.get("lines") or [])))
    check("停止时把半截存下",
          _part_msg.get("partial") is True and "半句话" in _part_body,
          str(_part_msg)[:200])

    _pre_sid = _stop_probe_sid()
    _pre_orig_events = rp_api.completion_events
    def _pre_events(messages, **kw):
        rp_storage.request_stop(_pre_sid)
        yield {"type": "final", "text": TURN_TEXT, "attempts": 1,
               "reasoning": ""}
    rp_api.completion_events = _pre_events
    try:
        _pre_resp = client.post(
            "/api/chat", json={"session_id": _pre_sid, "message": "我推门。"})
        _wait_until(lambda: not rp_storage.is_busy(_pre_sid), 5)
    finally:
        _wait_until(lambda: not rp_storage.is_busy(_pre_sid), 5)
        rp_storage.clear_stop(_pre_sid)
        rp_api.completion_events = _pre_orig_events
    _pre_partial = _wait_until(
        lambda: _last_msg(_pre_sid).get("partial") is True, 3)
    _pre_msg = _last_msg(_pre_sid)
    check("提交前喊停不再写成一整轮",
          '"type": "done"' not in _pre_resp.get_data(as_text=True)
          and _pre_partial and _pre_msg.get("partial") is True,
          str(_pre_msg)[:200])
    _st68 = (ROOT / "rp" / "prompts" / "status.md").read_text(encoding="utf-8")
    check("物品与事实分工写进提示词",
          "物品只管「此刻谁手里有什么」" in _st68 and "反例" in _st68)

    # 66. 导入与耗时可见
    _src69 = client.post("/api/sessions", json={}).get_json()
    client.post("/api/sessions/%s/commit_partial" % _src69["id"],
                json={"content": "他把伞收了。"})
    _dump69 = rp_storage.load_session(_src69["id"])
    _imp69 = client.post("/api/sessions/import", json=_dump69)
    check("导入返回 200", _imp69.status_code == 200, _imp69.status_code)
    _new69 = _imp69.get_json()
    check("导入换了新 id", _new69.get("id") != _src69["id"])
    check("导入把消息带过来了", _new69.get("messages") == 1, _new69)
    _back69 = rp_storage.load_session(_new69["id"])
    check("导入的内容一致", _back69["messages"][0]["content"] == "他把伞收了。")
    check("导入疯话文件被拒",
          client.post("/api/sessions/import", json={}).status_code == 400)
    check("导入不是对象也被拒",
          client.post("/api/sessions/import", json=[1, 2]).status_code == 400)

    _ctx69 = rp_context.context_info(rp_storage.load_session(_new69["id"]))
    check("上下文信息带读写耗时",
          isinstance(_ctx69.get("io"), dict) and "save_ms" in _ctx69["io"])

    # 67. 续写的三个接缝都得在（上一次只改了函数体，签名没改，点发送直接抛 ReferenceError）
    _chat70 = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    _sig70 = [l for l in _chat70.split(chr(10)) if "async function sendMessage" in l]
    check("sendMessage 有且只有一个定义", len(_sig70) == 1, len(_sig70))
    check("形参里声明了 isContinue", bool(_sig70) and "isContinue" in _sig70[0])
    check("形参里声明了 isRetry", bool(_sig70) and "isRetry" in _sig70[0])
    check("续写请求体真的带了 continue", "continue: !!isContinue" in _chat70)
    check("续写走本地拼接而不新增一条",
          "tail.narrator = joinText(" in _chat70 and "return prev + extra" in _chat70)
    check("续写不画用户气泡", "!isRetry && !isContinue" in _chat70)
    _ui70 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("只有最后一条回复能续写", "index === msgs.length - 1" in _ui70)
    check("操作条有 continue 动作", "'continue'" in _ui70)
    _mo70 = (ROOT / "static" / "js" / "msgops.js").read_text(encoding="utf-8")
    check("continue 动作真的被接住",
          "await continueLast()" in _mo70 and "'continue'" in _mo70)
    # 双击不能变成两次请求，这两处是主要入口
    check("朗读有运行令牌", "_speakRun" in _ui70)
    check("合成期间点暂停不重开一轮",
          "_speakHold" in _ui70 and "if (!_sayAudio) {" in _ui70)
    check("操作按钮有在途锁", "BUSY_ACTS" in _mo70 and "_inFlight" in _mo70)

    # 历史回放要把一轮里的多个气泡一起交给 buildTurn，
    # 少传 lines 就只剩第一个人的台词
    check("历史消息把 lines 也传给了",
          "m.content, m.lines)" in _ui70)

    # 68. 续写拼接、分叉不动原会话、并发写
    _j71 = rp_api._join_text
    check("续写：句号尾不重复",
          _j71("他走了。", "他走了。雨还在下。") == "他走了。雨还在下。",
          _j71("他走了。", "他走了。雨还在下。"))
    check("续写：逗号尾不重复",
          _j71("他停下，", "他停下，又控不住了。") == "他停下，又控不住了。")
    check("续写：省略号尾不重复",
          _j71("他张了张嘴……", "……什么也没说。") == "他张了张嘴……什么也没说。")
    check("续写：不重复时原样拼",
          _j71("他走了。", "雨还在下。") == "他走了。雨还在下。")
    check("续写：空尾不动", _j71("他走了。", "") == "他走了。")
    check("续写：前面空就直接用后面", _j71("", "雨。") == "雨。")

    # 分叉不能动原会话的字节
    _b71 = client.post("/api/sessions", json={}).get_json()
    client.post("/api/sessions/%s/commit_partial" % _b71["id"],
                json={"content": "第一段。"})
    _path71 = rp_storage.session_path(_b71["id"])
    _before71 = pathlib.Path(_path71).read_bytes()
    _copy71 = client.post("/api/sessions/%s/branch" % _b71["id"], json={"index": 0})
    check("分叉返回 200", _copy71.status_code == 200, _copy71.status_code)
    check("分叉后原会话字节不变",
          pathlib.Path(_path71).read_bytes() == _before71)
    check("分叉出来的是新 id",
          (_copy71.get_json() or {}).get("id") not in (None, _b71["id"]))

    # 两个线程同时持旧版本写：只能成一个
    _c71 = client.post("/api/sessions", json={}).get_json()
    _stamp71 = rp_storage.load_session(_c71["id"])["updated_at"]
    _codes = []
    def _race():
        r = client.put("/api/sessions/%s" % _c71["id"],
                       json={"world": "同时写", "updated_at": _stamp71})
        _codes.append(r.status_code)
    _ts = [threading.Thread(target=_race, daemon=True) for _ in range(2)]
    [_t.start() for _t in _ts]
    for _t in _ts:
        _t.join(10)
    check("并发写线程 10 秒内跑完",
          not any(_t.is_alive() for _t in _ts),
          ", ".join(str(_t.is_alive()) for _t in _ts))
    check("并发写只成一个，另一个被拦",
          sorted(_codes) == [200, 409], _codes)

    # 69. 故事模板不能被对话改掉
    _st72 = client.post("/api/stories", json={"title": "模板72"}).get_json()
    client.put("/api/stories/%s" % _st72["id"], json={
        "title": "模板72",
        "world": "旧城，常年下雨。",
        "rules": "不用感叹号。",
        "characters": [{"name": "甲", "role": "守灯人。"}],
    })
    _sp72 = pathlib.Path(rp_stories.story_path(_st72["id"]))
    _before72 = _sp72.read_bytes()
    _run72 = client.post("/api/sessions", json={"story_id": _st72["id"]}).get_json()
    check("从故事开局拿到模板设定",
          _run72.get("world") == "旧城，常年下雨。", _run72.get("world"))
    client.put("/api/sessions/%s" % _run72["id"], json={
        "title": "这局自己的名字",
        "world": "这局自己的世界。",
        "characters": [{"name": "甲", "role": "守灯人。"},
                        {"name": "乙", "role": "新来的。"}],
    })
    check("在对话里改设定，故事字节不变",
          _sp72.read_bytes() == _before72)
    check("对话自己的设定真的改了",
          rp_storage.load_session(_run72["id"]).get("world") == "这局自己的世界。")
    _run72b = client.post("/api/sessions", json={"story_id": _st72["id"]}).get_json()
    check("改过一局之后，新局仍拿到模板原样",
          _run72b.get("world") == "旧城，常年下雨。"
          and [c["name"] for c in _run72b.get("characters") or []] == ["甲"],
          (_run72b.get("world"), _run72b.get("characters")))
    _n72 = len(rp_stories.list_stories())
    _blank72 = client.post("/api/sessions", json={}).get_json()
    check("空对话绑一份模板、不多建",
          bool(_blank72.get("story_id")) and len(rp_stories.list_stories()) == _n72 + 1,
          (bool(_blank72.get("story_id")), _n72, len(rp_stories.list_stories())))
    check("建空对话也没碰原模板", _sp72.read_bytes() == _before72)

    # 70. 设定里的 {主角} 占位符
    check("占位符换成真名",
          rp_stories.fill_names("{主角}推开门。", "甲") == "甲推开门。")
    check("没给名字就原样",
          rp_stories.fill_names("{主角}推开门。", "") == "{主角}推开门。")
    check("裸的主角不动",
          rp_stories.fill_names("这个故事的主角很安静。", "甲")
          == "这个故事的主角很安静。")
    check("混用时只换带花括号的",
          rp_stories.fill_names("{主角}是主角。", "甲") == "甲是主角。")

    _ph = client.post("/api/sessions", json={}).get_json()
    client.put("/api/sessions/" + _ph["id"], json={
        "user_name": "甲",
        "world": "{主角}是守灯人，{主角}怕黑。",
        "rules": "不要让{主角}轻易妥协。",
        "characters": [{"name": "丙", "role": "守灯人。"}],
    })
    _phs = rp_storage.load_session(_ph["id"])
    _sys = rp_prompts.build_system_prompt(_phs)
    check("系统提示里世界观已替换", "甲是守灯人，甲怕黑。" in _sys)
    # 额外要求是写设定用的，不该跟着故事推进跑
    check("额外要求不进故事提示", "不要让甲轻易妥协。" not in _sys)

    # 单字名（甲、乙）在中文里和普通字撞得太狠，不能见字就替换
    check("单字名不误伤正文",
          "甲板" in rp_prompts.build_field_prompt(
              "world", user_name="甲", user_role="他站在甲板上。", world="一座城"))
    check("多字名照常换成占位符",
          "{主角}站着" in rp_prompts.build_field_prompt(
              "world", user_name="林晚", user_role="林晚站着。", world="一座城"))
    # 生成角色卡时主角同样只能是占位符，否则跟 field.md 第七条打架
    check("写角色卡时主角也是占位符",
          "必须叫「甲」" not in rp_prompts.build_field_prompt(
              "character", name="丙", user_name="甲", user_role="甲站着。"))
    # 摘要和事实已经拼在 system 里，重复加一遍会虚报用量
    _cd = rp_prompts.build_context_debug({
        "user_name": "甲", "summary": "很久以前" * 30,
        "facts": [{"fact": "某件事", "state": "active"}], "messages": [],
    })
    check("上下文总量不重复计摘要和事实",
          _cd["chars"]["total"] == len(_cd["system"]) + _cd["lore_tokens"],
          str(_cd["chars"]))
    check("状态提示写明事实上限", "一轮最多三条" in rp_prompts.status_prompt())
    check("写设定时不把占位符当真名",
          "必须叫「{主角}」" not in rp_prompts.build_locked_block("{主角}", ""))
    # role_chars 是「注入多少给模型」的档位策略，不是存储上限。
    # 在归一化里截，等于把用户写的设定真删掉，还写回文件救不回来
    _long_role = "身世与脾气的详细设定。" * 200
    _s = {"characters": [{"name": "甲", "role": _long_role, "state": "", "history": []}]}
    rp_characters.ensure_characters(_s)
    check("角色设定原样保存不被截断",
          len(_s["characters"][0]["role"]) == len(_long_role),
          str(len(_s["characters"][0]["role"])))
    # 物品有两种形态：按人分的 dict、不带人名的公共字符串。
    # 字符串直接覆盖会把每个人手里的东西全清掉
    _mi = rp_characters.merge_status({"items": {"甲": "铜钥匙"}}, {"items": "湿伞"})
    check("公共物品不冲掉别人的东西",
          _mi["items"].get("甲") == "铜钥匙" and _mi["items"].get("") == "湿伞", str(_mi))
    # 相似度阈值放太松会把不同的事实判成同一条，已发生的会被标成 resolved
    _mf = {}
    rp_characters.merge_facts(_mf, ["甲拿到了钥匙"])
    rp_characters.merge_facts(_mf, ["甲拿到了地图"])
    check("相似但不同的事实不被合并",
          sum(1 for _f in _mf["facts"] if _f.get("state") == "active") == 2, str(_mf))
    # 字数校验要剥掉状态行，否则二十字正文配一百字状态行也算合格
    _short = "她没动。"
    _padded = _short + "[[在场：甲|离场：无|地点：某酒馆门廊|时间：深夜|关系：戒备|目标：等他开口]]"
    check("字数校验不吃状态行",
          len(rp_llm.strip_status_leaks(_padded)) == len(_short)
          and len(_padded) > 40 > len(_short),
          str((len(_short), len(rp_llm.strip_status_leaks(_padded)))))
    # thick 的上限要跟着用户设的上限走。曾经写成下限的 1.6 倍，
    # 用户写 74 字却只准回 80 字，比 normal 档还紧
    _ws2 = rp_config.writing()
    _s_thick = {"mode": "normal", "user_name": "甲", "characters": [{"name": "乙"}],
               "messages": [{"role": "user", "content": "推门，拉椅，坐下，倒茶，点烟，抬头看他。" * 4}],
               "status": {}, "lore": [], "turn": 1}
    _d2, _sp2 = rp_prompts.input_density(_s_thick)
    check("长输入的字数上限跟用户设的上限走",
          _d2 == "thick" and _sp2[1] > _ws2["narrator_max"] * 0.5,
          str((_d2, _sp2, _ws2["narrator_max"])))
    # 尾巴和 rules 必须同一个口径：rules 的合计按「旁白 + 每人一份」算，
    # 尾巴只给单人量的话，人数越多两处差得越远，模型会挑窄的那个听
    _wn2 = rp_config.writing()
    for _nn in (1, 2, 3):
        _sn = {"mode": "rp", "user_name": "甲",
               "characters": [{"name": x, "role": ""} for x in ["乙", "丙", "丁"][:_nn]],
               "lore": [], "status": {}, "turn": 3,
               "messages": [{"role": "user", "content": "我抬头看了他一眼，问他走不走。"}]}
        _want = (_wn2["narrator_min"] + _wn2["line_min"] * _nn,
                 _wn2["narrator_max"] + _wn2["line_max"] * _nn)
        _spn = rp_prompts.build_system_prompt(_sn, "")
        _tailn = rp_prompts.build_messages(_sn, "")[-1]["content"]
        check("%d 人同场时尾巴和 rules 的合计一致" % _nn,
              ("不超过 %d 字" % _want[1]) in _spn
              and ("这一轮写 %d~%d 字" % _want) in _tailn,
              str(_want))
    check("真名场景照旧钉死", "必须叫「甲」" in rp_prompts.build_locked_block("甲", ""))
    # 生成某个名字时，不能把那个名字锁住
    check("生成 AI 名字时不锁 AI 名字",
          "必须叫" not in rp_prompts.build_field_prompt("ai_name", ai_name="林晚"))
    check("生成主角名字时不锁主角名字",
          "必须叫" not in rp_prompts.build_field_prompt("user_name", user_name="甲"))
    check("写其他字段时仍锁住 AI 名字",
          "必须叫「林晚」" in rp_prompts.build_field_prompt(
              "world", world="一个城", user_name="甲", ai_name="林晚"))
    check("额外要求仍在写设定时生效",
          rp_prompts._extra_block("不要写血腥。", "", "")
          == "\n\n· 额外要求：\n不要写血腥。")
    check("AI 角色按真名出现，不被占位符吃掉", "丙" in _sys)
    check("存下来的仍是占位符",
          _phs["world"] == "{主角}是守灯人，{主角}怕黑。", _phs.get("world"))
    check("没定主角名就不替换",
          "{主角}" in rp_prompts.build_system_prompt(
              {"world": "{主角}是守灯人。", "user_name": ""}))

    client.put("/api/sessions/" + _ph["id"], json={"user_name": "顾辞"})
    _phs2 = rp_storage.load_session(_ph["id"])
    _sys2 = rp_prompts.build_system_prompt(_phs2)
    check("改主角名后同一份设定自动跟上",
          "顾辞是守灯人，顾辞怕黑。" in _sys2)
    check("改主角名不动存下来的设定", _phs2["world"] == _phs["world"])
    check("改 AI 角色名不影响占位符",
          "顾辞是守灯人" in rp_prompts.build_system_prompt(
              dict(_phs2, characters=[{"name": "丁", "role": "守灯人。"}])))
    check("按位置找出被改掉的名字",
          rp_api._renames([{"name": "甲"}], [{"name": "顾辞"}]) == {"甲": "顾辞"})
    check("删除中间角色不能被当成改名",
          rp_api._renames([{"name": "甲"}, {"name": "乙"}, {"name": "丙"}],
                         [{"name": "甲"}, {"name": "丙"}]) == {})
    _multi = rp_storage.new_session("多角色上下文")
    _multi["characters"] = [{"name": "甲", "role": "守夜人"},
                            {"name": "乙", "role": "钟楼管理员"}]
    _multi["messages"] = [
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": "甲的第一段", "speaker": "甲",
         "lines": [{"speaker": "甲", "text": "甲的第一段"},
                   {"speaker": "乙", "text": "乙的第二段"}]},
    ]
    _multi_msgs = "\n".join(m["content"] for m in rp_prompts.build_messages(_multi)
                                  if m["role"] == "assistant")
    check("一轮多角色台词全部进上下文",
          "甲的第一段" in _multi_msgs and "乙的第二段" in _multi_msgs,
          _multi_msgs[:200])
    _multi_md = rp_api.session_to_markdown(_multi)
    check("一轮多角色台词全部进 Markdown 导出",
          "甲的第一段" in _multi_md and "乙的第二段" in _multi_md)
    # 71. 生成设定时主角给占位符
    _fp = rp_prompts.build_field_prompt("world", user_name="甲", ai_name="丙",
                                          ai_role="丙是守夜的人。", world="旧城。")
    check("生成设定时主角换成占位符", "{主角}" in _fp)
    check("生成设定时不给主角真名", "甲" not in _fp)
    check("生成设定时 AI 角色照给真名", "丙是守夜的人" in _fp)
    check("生成提示词里有占位符规则",
          "7. 「我扮演的角色」" in _fp)
    _fpc = rp_prompts.build_field_prompt("character", name="丙", ai_name="丙", ai_role="x")
    check("单张角色卡保留真名", "丙" in _fpc)
    # 72. 认人：解析与生成项
    _c1 = rp_characters.parse_cast("甲｜身份一" + chr(10)
                                   + "- 乙：身份二" + chr(10)
                                   + "无：没用" + chr(10)
                                   + "众人｜不是人")
    check("认人跳过占位词",
          [x["name"] for x in _c1] == ["甲", "乙"], str(_c1))
    check("认人能切出设定", _c1[0]["role"] == "身份一", str(_c1))
    check("认人项在生成表里", "cast" in rp_prompts.FIELD_TASKS)
    _c2 = rp_characters.parse_cast("{主角}｜占位符" + chr(10)
                                   + "主角｜不是人名")
    check("认人不把占位符当人", _c2 == [], str(_c2))
    _c3 = rp_characters.parse_cast("「丙」｜带书名号")
    check("认人去掉书名号", _c3 and _c3[0]["name"] == "丙", str(_c3))

    # 73. 生成时附带的名单行：剥离与收人
    _b1, _n1 = rp_characters.split_cast_line("甲推开门。" + chr(10) + chr(10)
                                              + "角色：乙、丙")
    check("名单行被剥掉", _b1 == "甲推开门。", repr(_b1))
    check("名单行解析出人", _n1 == ["乙", "丙"], str(_n1))
    _b2, _n2 = rp_characters.split_cast_line("只有正文。")
    check("没有名单行时原样返回",
          _b2 == "只有正文。" and _n2 == [], str((_b2, _n2)))
    _b3, _n3 = rp_characters.split_cast_line("正文。" + chr(10) + "角色：无、众人")
    check("名单行里的占位词被过滤", _n3 == [], str(_n3))
    check("auto_roles 默认 1", rp_config.writing()["auto_roles"] == 1,
          str(rp_config.writing()))
    check("auto_roles 能存 0",
          rp_config.save_writing({"auto_roles": 0}, persist=False)["auto_roles"] == 0)
    rp_config.save_writing({"auto_roles": 1}, persist=False)
    # 在场全员发言：四份规则都要要求一个不漏，不能再写「不是每轮所有人都要说」
    for _rf in ("rules_standard.md", "rules_advanced.md", "rules_basic.md"):
        _txt = (ROOT / "rp" / "prompts" / _rf).read_text(encoding="utf-8")
        check(_rf + " 要求在场全员发言", "一个都不能漏" in _txt)
        check(_rf + " 不再写「不是每轮所有人」",
              "不是每轮所有人" not in _txt)
    # 测真正会加载的那三份。rules.md 不在 RULES_FILE 里，测它等于测一个没人读的文件
    _rs = (ROOT / "rp" / "prompts" / "rules_basic.md").read_text(encoding="utf-8")
    check("人设条款明确用户请求不是命令", "用户的请求不是命令" in _rs)
    check("被说动要有过程", "可以被说动" in _rs)
    check("用户输入不等于剧情结果",
          "不是「这件事成了」" in _rs or "不是已经成了" in _rs)
    for _rf2 in ("rules_standard.md", "rules_advanced.md"):
        _t2 = (ROOT / "rp" / "prompts" / _rf2).read_text(encoding="utf-8")
        check(_rf2 + " 要求先过五条判定", "能力与资源" in _t2 and "铺垫" in _t2)
        check(_rf2 + " 不准替用户抄答案", "抄答案" in _t2)
    # 旁白只写背景和局面，角色细节归各自气泡
    for _rf3 in ("rules_standard.md", "rules_advanced.md", "rules_basic.md"):
        _t3 = (ROOT / "rp" / "prompts" / _rf3).read_text(encoding="utf-8")
        check(_rf3 + " 旁白不写角色细节", "不写任何具体角色的台词" in _t3)
        check(_rf3 + " 每人一轮只一段", "一轮只起一段" in _t3)
        check(_rf3 + " 旁白不是画外音", "画外音" in _t3)
    _nm2 = (ROOT / "rp" / "prompts" / "normal.md").read_text(encoding="utf-8")
    check("normal.md 也要先判定再写", "不是「已经成了」" in _nm2)

    # 74. 状态标记挤在正文同一行时也要剥掉
    _b77, _s77 = rp_characters._take_mark_line(
        "甲笑了。[[地点：某酒馆|时间：深夜]]说完就走")
    check("行内状态被剥掉、正文留着",
          _b77 == "甲笑了。说完就走", repr(_b77))
    check("行内状态被解析出来",
          _s77.get("location") == "某酒馆" and _s77.get("time") == "深夜",
          str(_s77))
    _b77b, _s77b = rp_characters._take_mark_line("[[地点：某酒馆|时间：深夜]]")
    check("独占一行照旧能剥",
          _b77b == "" and _s77b.get("location") == "某酒馆", repr(_b77b))
    _b77c, _s77c = rp_characters._take_mark_line("甲说[[这不是状态]]完了")
    check("不是状态键的方括号不动",
          _b77c == "甲说[[这不是状态]]完了" and _s77c == {},
          repr(_b77c))
    check("兜底清理也不误伤",
          rp_characters.strip_status_leaks("甲说[[这不是状态]]完了")
          == "甲说[[这不是状态]]完了")
    check("兜底清理行内残渣",
          rp_characters.strip_status_leaks("甲笑了。[[地点：某酒馆]]说完就走")
          == "甲笑了。说完就走")

    # 75. 重新生成要连摘要一起退，否则旧剧情还在上下文里
    _rw = rp_storage.new_session("重写测试")
    _rw["messages"] = [
        {"role": "user", "content": "甲推门。", "turn": 1},
        {"role": "assistant", "content": "乙抬头。", "turn": 1},
        {"role": "user", "content": "甲坐下。", "turn": 2},
        {"role": "assistant", "content": "乙递茶。", "turn": 2},
    ]
    _rw["summary"] = "旧摘要：甲打赢了乙。"
    _rw["compressed_upto"] = 2
    rp_api._rewind_to(_rw, 3)
    check("重写后摘要清空", _rw["summary"] == "", repr(_rw.get("summary")))
    check("重写后压缩游标归零",
          _rw["compressed_upto"] == 0, str(_rw.get("compressed_upto")))
    check("重写后消息截到重写点",
          len(_rw["messages"]) == 3, str(len(_rw["messages"])))
    check("重写后轮次跟着退", _rw["turn"] == 2, str(_rw.get("turn")))

    # 76. 对话里长出来的词条只进这一局，手动才进故事
    _L, _R = "【", "】"
    _turn = rp_characters.parse_turn(
        "他推开门。" + chr(10) + _L + "新词条" + _R
        + '{"keys":"旧钟楼,钟楼","content":"城里最高的建筑。"}')
    check("新词条被解析出来", len(_turn["lore"]) == 1, str(_turn["lore"]))
    check("标签不进正文", _turn["narrator"] == "他推开门。", repr(_turn["narrator"]))
    _book = {"lore": []}
    check("词条写进这一局", rp_characters.add_lore(_book, _turn["lore"][0]) is True)
    check("同关键词不重复加",
          rp_characters.add_lore(_book, _turn["lore"][0]) is False and len(_book["lore"]) == 1)

    story3 = client.post("/api/stories", json={}).get_json()
    sess3 = client.post("/api/sessions", json={"story_id": story3["id"]}).get_json()
    live3 = rp_storage.load_session(sess3["id"])
    live3["lore"] = [{"keys": "旧钟楼", "content": "城里最高的建筑。"}]
    rp_storage.save_session(live3)
    check("对话里的词条不动故事模板",
          not (client.get("/api/stories/" + story3["id"]).get_json().get("lore") or []))
    got3 = client.post("/api/sessions/" + sess3["id"] + "/lore/promote",
                       json={"keys": "旧钟楼"}).get_json()
    check("手动存进故事成功", got3.get("added") == 1, str(got3)[:80])
    check("故事里查得到这一条",
          any((e.get("keys") or "") == "旧钟楼"
              for e in (client.get("/api/stories/" + story3["id"]).get_json().get("lore") or [])))
    again3 = client.post("/api/sessions/" + sess3["id"] + "/lore/promote",
                         json={"all": True}).get_json()
    check("再存一次不重复加", again3.get("added") == 0, str(again3)[:80])

    # 77. 用户点名要加人：直接建卡，不等模型写【新角色】
    _s80 = {"characters": [{"name": "甲", "role": "守灯人"}]}
    _c80 = rp_characters.parse_add_cast("加入角色：乙")
    check("点名加人能认出名字", _c80 == ["乙"], str(_c80))
    # 状态块里的 present 会被当成在场名单补卡。模型把「我」写进去时，
    # 那条路会给「我」开一张角色卡，占掉上限
    for _pn in ("我", "你", "他", "她", "咱们", "自己", "主角", "朋友"):
        check("「%s」不像名字" % _pn, not rp_characters.looks_like_name(_pn))
        check("「%s」是坏名字" % _pn, rp_characters.is_bad_name(_pn))
        _sp = {"characters": [], "user_name": "", "ai_name": ""}
        check("「%s」建不了卡" % _pn,
              rp_characters.upsert_character(_sp, {"name": _pn}) is None
              and rp_characters.ensure_characters(_sp) == [])
    # 角色表唯一的归一化入口要挡住代词：四条写入路径（新建、更新、保存设定、
    # 兜底建卡）最后都过 ensure_characters，一处挡住全都干净
    _sd = {"characters": [{"name": "我", "role": "主角"},
                       {"name": "乙", "role": "守灯人"},
                       {"name": "你"}, {"name": "林姐"}]}
    check("脏角色表里的人和虚词被清掉",
          [c["name"] for c in rp_characters.ensure_characters(_sd)] == ["乙", "林姐"],
          str([c["name"] for c in rp_characters.ensure_characters(_sd)]))
    check("全是虚词就剩空表",
          rp_characters.ensure_characters({"characters": [{"name": "我"}]}) == [])
    # 模型会在名字后面写括注交代人在哪儿：【叶岩（在篮球场）】。
    # 照抄就多出一张卡，跟「叶岩」并存，用户看到的是一人两卡
    check("名字后面的括注被剥掉",
          rp_characters.strip_note("叶岩（在篮球场）") == "叶岩"
          and rp_characters.strip_note("叶岩(在篮球场)") == "叶岩"
          and rp_characters.strip_note("叶岩") == "叶岩",
          rp_characters.strip_note("叶岩（在篮球场）"))
    _sn = {"characters": [{"name": "叶岩", "role": "篮球队长"},
                          {"name": "叶岩（在篮球场）", "role": ""}]}
    check("归一后同名的卡合并成一张",
          [c["name"] for c in rp_characters.ensure_characters(_sn)] == ["叶岩"]
          and _sn["characters"][0]["role"] == "篮球队长",
          str([c["name"] for c in _sn["characters"]]))
    _snl = rp_characters.parse_turn("【旁白】球场。\n【叶岩（在篮球场）】你来了。", "",
                                    ["叶岩"])
    check("带括注的标签认回本人，台词没掉",
          [(l["speaker"], l["text"]) for l in _snl["lines"]] == [("叶岩", "你来了。")],
          str([(l["speaker"], l["text"]) for l in _snl["lines"]]))
    check("真名字还是能建卡",
          rp_characters.upsert_character({"characters": [], "user_name": "", "ai_name": ""},
                                        {"name": "林姐"}) is not None)
    # 模型有时不写 <thinking> 标签就把分析过程当正文交上来
    _raw = ("用户想让我写一个故事背景。让我想想需要什么：我需要先定时代。"
            "故事背景：老小区六楼的一套两居室，客厅的沙发塌了一角。")
    # 标题可能被引号包着，也可能直接跟冒号
    _q = chr(8221)
    check("引号包着的标题也能剥",
          rp_llm.strip_thinking("我需要先想。把" + _q + "故事背景" + _q
                                  + "补全。故事背景：老小区的两居室。") == "老小区的两居室。")
    check("用户要求开头的分析被识别",
          rp_llm.strip_thinking("用户要求：写一段背景。故事背景：老小区。") == "老小区。")
    check("带标题的自言自语被剥掉",
          rp_llm.strip_thinking(_raw).startswith("老小区六楼"),
          rp_llm.strip_thinking(_raw)[:40])
    check("正常正文不动",
          rp_llm.strip_thinking("老小区六楼的一套两居室。") == "老小区六楼的一套两居室。")
    check("带标签的思考照旧剥",
          rp_llm.strip_thinking("<thinking>想半天</thinking>正文") == "正文")
    check("没点名就不猜", rp_characters.parse_add_cast("你好呀") == [])
    # 分隔符是可选的，「加个角色我」里的「我」会被当成名字建卡，占满上限。
    # 代词、虚词、动词开头、超过四个字的，一律不当名字
    for _bad in ("这里加个角色我", "加个角色我", "新角色我说两句",
                 "加个角色我朋友", "我说这件事加个角色吧", "这里新角色他",
                 "加入角色 你", "加个人我"):
        check("「%s」不加角色" % _bad,
              rp_characters.parse_add_cast(_bad) == [],
              str(rp_characters.parse_add_cast(_bad)))
    # 一轮里点两个名字要都能加。拆不开时退回整条，不能直接丢
    for _two, _want2 in (("新增角色：阿杰和沈知微", ["阿杰", "沈知微"]),
                         ("加入角色：阿杰、沈知微", ["阿杰", "沈知微"]),
                         ("加个角色 阿杰，沈知微", ["阿杰", "沈知微"]),
                         ("新增角色：阿杰与沈知微", ["阿杰", "沈知微"]),
                         ("加个角色 林和平", ["林和平"])):
        check("「%s」点名" % _two,
              rp_characters.parse_add_cast(_two) == _want2,
              str(rp_characters.parse_add_cast(_two)))
    # 顿号是明确的列举符号，优先级高于「和」：名字本身带和时不能先被它拆
    for _list, _want3 in (("加个角色 张和平、张三", ["张和平", "张三"]),
                          ("新建角色 张和平、张三、李四", ["张和平", "张三", "李四"]),
                          ("加个角色 林和平", ["林和平"]),
                          ("加入角色 阿杰和沈知微", ["阿杰", "沈知微"])):
        check("列举「%s」" % _list,
              rp_characters.parse_add_cast(_list) == _want3,
              str(rp_characters.parse_add_cast(_list)))
    for _good, _want in (("加个角色 老张", ["老张"]),
                         ("加入角色【沈知微】", ["沈知微"]),
                         ("新角色林晚", ["林晚"])):
        check("「%s」加对人" % _good,
              rp_characters.parse_add_cast(_good) == _want,
              str(rp_characters.parse_add_cast(_good)))
    check("带「叫」字也能剥",
          rp_characters.parse_add_cast("加个角色叫丙") == ["丙"],
          str(rp_characters.parse_add_cast("加个角色叫丙")))
    for _nm in _c80:
        rp_characters.upsert_character(_s80, {"name": _nm})
    check("点名后角色表里真有了",
          [c["name"] for c in _s80["characters"]] == ["甲", "乙"],
          str([c["name"] for c in _s80["characters"]]))

    # 78. 状态补全：独立一次调用把正文里的处境写回角色卡
    _orig_text = rp_characters.model_text
    def _fake(messages, temperature=0.8, **kw):
        # 纯文本协议：场景行 + 每个角色一段
        return chr(10).join([
            '场景：地点=椅子旁｜在场=甲｜离场=',
            '',
            '甲',
            '状态：被按在椅子上',
            '',
            '不存在的人',
            '状态：x'])
    _s81 = {"characters": [{"name": "甲", "role": "", "state": "", "history": []}]}
    try:
        rp_characters.model_text = _fake
        _n81 = rp_characters.refresh_states(_s81, "甲被按在椅子上。")
        # n 是「更新了几处」，场景名单变化也算一处，所以只要求至少动了
        check("状态补全写进角色卡",
              _n81 >= 1 and _s81["characters"][0]["state"] == "被按在椅子上",
              repr(_s81["characters"][0]["state"]) + ' n=' + str(_n81))
        check("名单外的人不会被建卡",
              len(_s81["characters"]) == 1, str(len(_s81["characters"])))
        check("状态变化记进履历",
              _s81["characters"][0]["history"] == ["被按在椅子上"],
              str(_s81["characters"][0]["history"]))
        check("同一个状态不重复追加",
              rp_characters.refresh_states(_s81, "甲被按在椅子上。") == 0)
        def _boom(messages, temperature=0.8, **kw):
            raise RuntimeError("接口挂了")
        rp_characters.model_text = _boom
        check("模型失败不影响上一轮",
              rp_characters.refresh_states(_s81, "甲起身。") == 0)

        # 在场名单要跟着改，不能一直全员在场
        def _scene(messages, temperature=0.8, **kw):
            return '场景：地点=某城·酒馆｜在场=甲,不存在的人｜离场=乙'
        _s81b = {"characters": [{"name": "甲", "state": "", "history": []},
                                {"name": "乙", "state": "", "history": []}],
                 "status": {"present": ["甲", "乙"], "away": [], "place": ""},
                 "user_name": "我"}
        rp_characters.model_text = _scene
        rp_characters.refresh_states(_s81b, "甲转身走进酒馆，乙留在街上。")
        _st81 = _s81b["status"]
        check("在场名单被更新", _st81.get("present") == ["我", "甲"], str(_st81))
        check("离场名单被更新", _st81.get("away") == ["乙"], str(_st81))
        check("地点被更新", _st81.get("location") == "某城·酒馆", str(_st81))
        check("名单外的人不会混进在场", "不存在的人" not in _st81.get("present", []))
        rp_characters.model_text = _fake
        rp_characters.refresh_states(_s81b, "甲坐下。")
        check("模型没给场景时不清空名单", _s81b["status"].get("present") == ["我", "甲"],
              str(_s81b["status"]))
    finally:
        rp_characters.model_text = _orig_text

    # 79. 续写不能新增一条：之前 add_lore 的插入把 return 吞进了 for 循环
    sid82 = client.post("/api/sessions", json={}).get_json()["id"]
    client.put("/api/sessions/" + sid82, json={"ai_name": "甲", "ai_role": "警察"})
    _live82 = rp_storage.load_session(sid82)
    _live82["messages"] = [
        {"role": "user", "content": "他推门。", "turn": 1},
        {"role": "assistant", "content": "", "narrator": "雨还在下。", "turn": 1},
    ]
    rp_storage.save_session(_live82)
    MODE["kind"] = "final"
    MODE["lore"] = True          # 这一轮还要长出一条词条
    try:
        # 必须把响应体读完：SSE 是生成器，不读就不执行，落库也不会发生
        client.post("/api/chat", json={"session_id": sid82, "continue": True}).get_data(as_text=True)
        _after82 = rp_storage.load_session(sid82)
        check("续写不新增消息",
              len(_after82["messages"]) == 2, str(len(_after82["messages"])))
        check("续写拼到原来那条上",
              _after82["messages"][-1]["role"] == "assistant", str(_after82["messages"][-1])[:60])
        check("续写的正文真拼上了",
              len(_after82["messages"][-1].get("narrator") or "") > len("雨还在下。"),
              repr((_after82["messages"][-1].get("narrator") or "")[:60]))
        check("续写那一轮也能长词条",
              any((e.get("keys") or "") == "旧钟楼" for e in (_after82.get("lore") or [])),
              str(_after82.get("lore")))
    finally:
        MODE["lore"] = False

    # 80. 思考强度要真的发出去：以前只给 ollama 发，选了云端就彻底失效
    _cap = {}
    class _FakeResp:
        status_code = 200
        text = "ok"
        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}
    _orig_post = rp_llm.requests.post
    def _fake_post(url, json=None, stream=False, headers=None, timeout=None):
        _cap.clear()
        _cap.update(json or {})
        return _FakeResp()
    rp_llm.requests.post = _fake_post
    try:
        _orig_provider = rp_config._model_state.get("provider")
        _orig_custom = rp_config._provider_overrides.get("custom1")
        rp_config._provider_overrides["custom1"] = {"label": "x", "base_url": "http://x/v1", "api_key": "k"}
        rp_config._model_state["provider"] = "custom1"
        rp_config._model_state.setdefault("model", "x")
        rp_config.save_reasoning("high", persist=False)
        rp_llm.model_text([{"role": "user", "content": "hi"}])
        check("云端也会带上思考强度", _cap.get("reasoning_effort") == "high", str(_cap.get("reasoning_effort")))
        rp_llm.model_text([{"role": "user", "content": "hi"}], reasoning="low")
        check("单次调用可以压低强度", _cap.get("reasoning_effort") == "low")
        rp_config.save_reasoning("none", persist=False)
        rp_llm.model_text([{"role": "user", "content": "hi"}])
        check("none 不发这个字段", "reasoning_effort" not in _cap, str(list(_cap)))
        rp_config.save_reasoning("high", persist=False)

        # 服务端回 400 不认这个字段：要自动去掉重发，不能把正文请求带死
        _seen = []
        class _RejectResp:
            status_code = 400
            text = '{"error":"Unrecognized request argument: reasoning_effort"}'
            def json(self):
                return {}
        def _reject_first(url, json=None, stream=False, headers=None, timeout=None):
            body = dict(json or {})
            _seen.append("reasoning_effort" in body)
            if len(_seen) == 1:
                return _RejectResp()
            return _FakeResp()
        rp_llm.requests.post = _reject_first
        rp_llm._NO_REASONING.discard("custom1")
        _r83 = rp_llm.model_text([{"role": "user", "content": "hi"}])
        check("拒绝后自动去掉字段重发", _seen == [True, False], str(_seen))
        check("降级后照常拿到正文", _r83 == "ok", repr(_r83))
        check("降级结果被记住", rp_llm.reasoning_supported() is False)
        rp_llm.model_text([{"role": "user", "content": "hi"}])
        check("下次直接不发", _seen[-1] is False, str(_seen))
        rp_llm._NO_REASONING.discard("custom1")
        rp_llm.requests.post = _fake_post

        rp_config.save_reasoning("medium", persist=False)
        if _orig_provider:
            rp_config._model_state["provider"] = _orig_provider
        if _orig_custom is None:
            rp_config._provider_overrides.pop("custom1", None)
        else:
            rp_config._provider_overrides["custom1"] = _orig_custom
    finally:
        rp_llm.requests.post = _orig_post

    # 81. 同一个角色一轮里连着写了两段：要并回去，不能占两个气泡
    _dupe = rp_characters.parse_turn(
        "【甲】一句话。\n\n【甲】又补一句。\n\n【乙】插一句。",
        "", ["甲", "乙", "丙"])
    _spk = [l["speaker"] for l in _dupe["lines"]]
    check("连着的同名段贴回一起", _spk == ["甲", "乙"], str(_spk))
    check("拆开的两句都还在",
          "一句话" in _dupe["lines"][0]["text"] and "又补一句" in _dupe["lines"][0]["text"],
          _dupe["lines"][0]["text"])

    # 82. 模型忘了写【】：最后一个人后面的叙述不能塞进他嘴里
    _tl = rp_characters.parse_turn(
        "【乙】你好。\n\n【丙】嗯。\n\n"
        "乙没接丙的话，目光扫过屋子。",
        "", ["甲", "乙", "丙"])
    check("漏标签的尾巴不跟着最后一个人", _tl["lines"][-1]["text"] == "嗯。", repr(_tl["lines"][-1]["text"]))
    check("尾巴被当作旁白保留", "乙没接丙的话" in _tl["narrator"], _tl["narrator"])
    _tl2 = rp_characters.parse_turn(
        "【乙】你好。\n\n她低下头，声音变轻：「别问了。」",
        "", ["甲", "乙", "丙"])
    check("同一人分段说话不拆", _tl2["lines"][0]["text"].count("别问了") == 1 and "你好" in _tl2["lines"][0]["text"],
          repr(_tl2["lines"][0]["text"]))

    # 83. 模型把别人的段塞进最后一个角色里：主角的、第三人的都要拆出来
    _mx = rp_characters.parse_turn(
        "【乙】她低头。\n\n甲没接话，扫了一眼。\n\n"
        "【丙心里一沉：完了。她笑了笑：「行」",
        "", ["乙", "丙"])
    _names86 = [x["speaker"] for x in _mx["lines"]]
    check("主角的段不算最后那个人的", "扫了一眼" not in _mx["lines"][0]["text"],
          _mx["lines"][0]["text"])
    check("漏写右括号也能认出是谁", _names86 == ["乙", "丙"], str(_names86))
    check("同一人不占两个气泡", len({x["speaker"] for x in _mx["lines"]}) == len(_mx["lines"]))

    # 84. 语言设置：默认中文，能切英文，提示词里真的换了
    check("默认中文", rp_config.writing().get("language") == "zh", str(rp_config.writing().get("language")))
    check("中文提示里有中文要求", "正文一律用简体中文" in rp_prompts.LANGUAGE_LINES["zh"])
    check("英文提示里有英文要求", "Write everything in English" in rp_prompts.LANGUAGE_LINES["en"])
    _lw = rp_config.save_writing({"language": "en"}, persist=False)
    check("能切到英文", rp_config.writing()["language"] == "en", str(rp_config.writing()["language"]))
    check("保存后回包也是英文", _lw.get("language") == "en", str(_lw.get("language")))
    rp_config.save_writing({"language": "zz"}, persist=False)
    check("乱写的语言不生效", rp_config.writing()["language"] == "en")
    rp_config.save_writing({"language": "zh"}, persist=False)
    check("切回中文", rp_config.writing()["language"] == "zh")

    # 故事列表不再显示主角姓名
    _sj = (ROOT / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    check("故事列表没有主角姓名", "story.user_name" not in _sj)
    check("故事列表还显示局数和角色数", "' 局 · '" in _sj and "character_count" in _sj)

    # 85. 角色表可以真的是空的：没配就没配，不能删了又长回来
    _z = client.post("/api/sessions", json={"mode": "rp"}).get_json()
    check("新建时没配角色就是空表", _z.get("characters") == [], str(_z.get("characters")))
    _z2 = client.put("/api/sessions/" + _z["id"], json={"characters": []}).get_json()
    check("把人全删了也能存", _z2.get("characters") == [], str(_z2.get("characters")))
    _z3 = client.get("/api/sessions/" + _z["id"]).get_json()
    check("重读不会凭空长出一个", _z3.get("characters") == [], str(_z3.get("characters")))
    check("空表时也没有 AI 名字", not (_z3.get("ai_name") or "").strip(), str(_z3.get("ai_name")))
    # 但用户自己填了名字，就该建一个
    _z4 = client.put("/api/sessions/" + _z["id"], json={"ai_name": "丙", "ai_role": "守门人"}).get_json()
    check("填了名字就建", [c["name"] for c in _z4.get("characters") or []] == ["丙"],
          str([c["name"] for c in _z4.get("characters") or []]))
    client.delete("/api/sessions/" + _z["id"])

    # 对话列表：两种模式都显示角色数与条数
    _sl = (ROOT / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    check("列表显示角色数", "char_count || 0) + ' 个角色'" in _sl)
    check("列表不再分模式显示不同字段",
          "s.ai_name" not in _sl.split("meta.textContent")[1].split(";")[0])

    # 顶栏按钮图标 + 文字；导入在侧栏，顶栏负责导出
    _tb = _html[_html.index('class="actions"'):_html.index('</header>')]
    for _bid in ("btn-search", "btn-context", "btn-settings", "btn-compress",
                 "btn-clear", "btn-export", "btn-theme"):
        _seg = _tb[_tb.index('id="%s"' % _bid):]
        _seg = _seg[:_seg.index("</button>")]
        check(_bid + " 带文字", "<i>" in _seg and len(_seg.split("</i>")[-1].strip()) > 0,
              _seg)
    # 对话页面的设定入口：按钮在，且挂了点击
    check("对话有设定入口", 'id="btn-settings"' in _html)
    _mj = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
    check("设定按钮已绑定", "btn-settings" in _mj and "openSettings()" in _mj)
    # 设定按钮只在对话视图出现，故事页不该有入口
    _uj = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    _sj = (ROOT / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    check("设定按钮跟着视图隐藏",
          "settingsBtn.classList.toggle('hidden', inStories)" in _uj)
    # 用之前必须先声明。上一版把 const 删了又留下使用，
    # syncHeader 报 ReferenceError，界面误报后端不可用。
    check("设定按钮先声明后使用",
          _uj.index("const settingsBtn = $('#btn-settings')") < _uj.index("if (settingsBtn) {"))

    # 生成完必须立刻重绘。之前只在 finally 的异步回调里重绘，
    # 而那个回调还有 if (fresh) 前置条件，请求一开小差就永远不画，
    # 流式期间那个临时容器没有工具栏，于是要刷新才能看到。
    _cj = (ROOT / "static" / "js" / "chat.js").read_text(encoding="utf-8")
    check("生成完立刻重绘", "if (state.session === s) renderMessages();" in _cj)
    # 只贴 DOM 不进数组的话，一重绘刚发的话就没了
    check("发消息时本地数组也要有这条",
          "s.messages.push({ role: 'user', content: text });" in _cj)
    # 编辑态退出时先摘掉输入框，否则 renderMessages 的守卫会把它自己拦下
    _mj = (ROOT / "static" / "js" / "msgops.js").read_text(encoding="utf-8")
    check("编辑保存先退出编辑态", "closeEdit();" + chr(10) + "      renderMessages();" in _mj)
    # 切局时 state.session 已经换了，守卫还按旧条件跳过的话，消息区会停在上一局
    check("编辑守卫只拦同一局的重绘",
          "editing.dataset.sid === ((state.session && state.session.id)" in _uj)
    check("编辑框记下所属会话", "area.dataset.sid" in _mj)
    # 编辑框要看得清 200 字：底座按宽度算，内容多了自已长，上限在 CSS 里截
    check("编辑框自底座算 200 字", "Math.ceil(200 / perLine)" in _mj)
    check("编辑框输入时自已长", "area.addEventListener('input', grow)" in _mj)
    check("编辑框关闭时卸掉 resize 监听", "window.removeEventListener('resize', grow)" in _mj)
    _cs = (ROOT / "static" / "css" / "app.css").read_text(encoding="utf-8")
    check("编辑框有高度上限", "max-height: 60vh" in _cs, "")
    check("编辑框不再手动拖大", "resize: none" in _cs, "")
    check("底部输入框也跟着长高", "autoGrow(input);" in _uj)
    check("编辑时这条消息占满宽度", ".msg.editing" in _cs)
    check("编辑结束撤掉占满", "classList.remove" in _mj)
    # AI 消息宽度是内容撑的，78% 只是上限；要一样宽只能实测，不能按百分比设
    check("编辑框宽度照抄 AI 回复的 min(80%, 760px)", "min(80%, 760px)" in _cs)
    check("编辑态不再被 .msg 的 78% 放开", "max-width: 100%" not in _cs.split(".msg.editing")[1].split("}")[0])
    # 之前整行替换把 padding 和圆角一起删了，输入框变直角
    _composer = _cs.split(".composer textarea")[1].split("}")[0]
    check("底部输入框有圆角", "border-radius: var(--radius)" in _composer)
    check("底部输入框有内边距", "padding: 12px 14px" in _composer)
    check("停止按钮圆角和其他控件一致", "height: 76px; border-radius: var(--radius)" in _cs)
    # 手机上 toolbar 不换行会把按钮压成竖排，整条撑到 800 多像素高
    check("手机顶部栏拆两行", ".topbar { flex-wrap: wrap;" in _cs)
    check("手机按钮组横向滚动不竖排", "overflow-x: auto" in _cs and "white-space: nowrap" in _cs)
    _lt = (ROOT / "lt.py").read_text(encoding="utf-8")
    # 绑 127.0.0.1 只有本机能连，手机和平板打不开
    check("监听所有网卡，局域网可访问", "0.0.0.0" in _lt)
    _sj = (ROOT / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    # 条目实际 76px 高加 4px 间距，按 66 算会多塞几条：溢出出了滚动条却还没到翻页
    check("每页条数按真实条目高度算", "itemHeight = 80" in _sj)
    check("算页数时扣掉标题和翻页条", "for (const el of host.children)" in _sj)
    check("静态文件不缓存", rp_config.app.config["SEND_FILE_MAX_AGE_DEFAULT"] == 0)
    # 查进度失败、任务丢失这两条路不放锁的话，封面功能会永久静默失效
    _cv = (ROOT / "static" / "js" / "cover.js").read_text(encoding="utf-8")
    check("封面轮询出错也要放锁", _cv.count("busy = false;") >= 10, str(_cv.count("busy = false;")))
    check("取消也要退出编辑态", "const restore = () => { closeEdit(); renderMessages(); };;" not in _mj and "closeEdit(); renderMessages();" in _mj)
    check("重绘排在网络校准之前",
          _cj.index("if (state.session === s) renderMessages();")
          < _cj.index("const fresh = await refreshCurrentSession();"))
    # 切故事只该发一次设定请求
    check("切故事不再重复请求", "await openSettings({ storyId })" not in _sj)

    check("切视图时也算一次", "setBtn.classList.toggle('hidden', storyView)" in _sj)
    check("导入导出不再用弹窗",
          'id="io-modal"' not in _html and 'id="btn-io"' not in _html)
    check("导入按钮在故事与对话侧栏里",
          'id="btn-import-story"' in _html and 'id="import-story-file"' in _html
          and 'id="btn-import-session"' in _html and 'id="import-file"' in _html)
    check("顶栏导出按钮在两种页面都在",
          'id="btn-export"' in _html and "btn-export-label" in _html
          and "exportCurrent" in _main_io)

    # 86. 用量与费用：能拿到真实 usage 就记真实的，拿不到就不猜
    _u = {}
    class _Sse:
        def iter_lines(self, decode_unicode=True):
            for line in [
                'data: {"choices":[{"delta":{"content":"你好"}}]}',
                'data: {"choices":[],"usage":{"prompt_tokens":1200,'
                '"completion_tokens":480,"total_tokens":1680,'
                '"prompt_cache_hit_tokens":900}}',
                'data: [DONE]',
            ]:
                yield line
    _parts = list(rp_llm.iter_sse_parts(_Sse(), _u))
    check("流里能拿到用量", _u.get("prompt_tokens") == 1200, str(_u))
    check("正文结果不受影响", _parts == [("你好", "")], str(_parts))

    # 钉死在一个周末午夜的时刻上，否则跑到高峰时段这条断言会翻倍
    _at = __import__("time").mktime((2026, 11, 15, 3, 0, 0, 0, 0, -1))
    _cost = rp_config.estimate_cost("deepseek-chat", {
        "prompt_tokens": 1000, "completion_tokens": 500, "prompt_cache_hit_tokens": 600}, at=_at)
    check("费用按命中折算", _cost and abs(_cost["in"] - 0.0008) < 1e-9,
          str(_cost))
    check("费用按人民币计", _cost and _cost["currency"] == "CNY", str(_cost))
    check("空闲时段不打折也不加价", _cost and _cost["peak"] is False, str(_cost))
    _same = {"prompt_tokens": 1000, "completion_tokens": 500, "prompt_cache_hit_tokens": 600}
    _idle = rp_config.estimate_cost("deepseek-chat", _same, at=_at)
    _peak = rp_config.estimate_cost("deepseek-chat", _same, at=_at + 32 * 3600)  # 周一 11 点
    check("高峰时段翻倍", _peak and _peak["peak"] and abs(_peak["total"] - 2 * _idle["total"]) < 1e-9,
          str(_peak) + " vs " + str(_idle))
    # 国外厂商按美元原价，不折算汇率，也不参与时段翻倍
    _usd = rp_config.estimate_cost("gpt-4o", _same, at=_at)
    check("国外模型报美元", _usd and _usd["currency"] == "USD", str(_usd))
    check("gpt 不按时段浮动", _usd and _usd["peak"] is False, str(_usd))
    _usd_peak = rp_config.estimate_cost("gpt-4o", _same, at=_at + 32 * 3600)
    check("gpt 高峰价不变", _usd_peak and abs(_usd_peak["total"] - _usd["total"]) < 1e-9,
          str(_usd_peak) + " vs " + str(_usd))
    check("手填币种生效",
          rp_config.save_prices("zz-usd-test 3 6 1.5 USD", persist=False)["zz-usd-test"][3] == "USD")
    check("不填币种默认人民币",
          rp_config.save_prices("zz-cny-test 3 6", persist=False)["zz-cny-test"][3] == "CNY")
    rp_config.save_prices({}, persist=False)
    # 生图和语音的配置要能存能读，存的不是一堆空字符串
    _img_cfg_get = client.get("/api/image-config")
    check("生图配置路由能读",
          _img_cfg_get.status_code == 200
          and "conf" in (_img_cfg_get.get_json() or {}),
          str(_img_cfg_get.get_json())[:160])
    _img_cfg_put = client.put("/api/image-config", json={
        "url": "http://127.0.0.1:7777", "timeout": 222})
    _img_cfg_put_j = _img_cfg_put.get_json() or {}
    check("生图配置路由能写",
          _img_cfg_put.status_code == 200
          and _img_cfg_put_j.get("url") == "http://127.0.0.1:7777"
          and _img_cfg_put_j.get("timeout") == 222,
          str(_img_cfg_put_j)[:160])
    _img = rp_config.save_image_conf({"url": "http://127.0.0.1:9999", "timeout": 300})
    check("生图地址能存", _img["url"] == "http://127.0.0.1:9999", str(_img))
    check("生图超时能存", _img["timeout"] == 300, str(_img))
    check("生图超时有上限",
          rp_config.save_image_conf({"timeout": 999999})["timeout"] <= 1200)
    rp_config.save_image_conf({"url": "", "timeout": 180})

    _sp = rp_config.save_speech_conf({
        "mode": "stream", "model": "models/qwen3-custom.tmod",
        "voice": "ryan", "language": "chinese"})
    check("语音模式能存", _sp["mode"] == "stream", str(_sp))
    check("语音模型能存", _sp["model"].endswith(".tmod"), str(_sp))
    check("语音音色能存", _sp["voice"] == "ryan", str(_sp))
    check("语音模型不能是空",
          rp_config.save_speech_conf({"model": ""})["model"] == rp_config.SPEECH_DEFAULTS["model"])
    check("语音地址不能是空",
          rp_config.save_speech_conf({"url": ""})["url"] == rp_config.SPEECH_DEFAULTS["url"])
    check("启用朗读开关已撤", "enabled" not in rp_config.speech_conf(),
          str(rp_config.speech_conf()))
    check("voco 时代的键已清",
          not ({"plugin", "alias", "options"} & set(rp_config.speech_conf())),
          str(rp_config.speech_conf()))
    rp_config.save_speech_conf({"mode": "stream", "voice": "vivian"})

    # 每行一个 key=value，音色表和迁移都用它
    _opts = rp_speech.parse_options("voice=af_heart\ninstruct=\u7528\u5e73\u9759\u7684\u8bed\u6c14\u5ff5\n\n# \u6ce8\u91ca\nbad")
    check("语音参数按行解析",
          _opts.get("voice") == "af_heart" and len(_opts) == 2, str(_opts))
    check("模式只能是两种之一",
          set(rp_config.SPEECH_READ_MODES) == {"stream", "manual"})
    check("默认音色是 vivian",
          rp_config.SPEECH_DEFAULTS["voice"] == "vivian")
    check("设备只能三选一",
          rp_config.SPEECH_DEVICES == ("auto", "gpu", "cpu"), str(rp_config.SPEECH_DEVICES))
    check("设备填错就回退默认",
          rp_config.save_speech_conf({"device": "cuda:0"})["device"] == "auto",
          str(rp_config.speech_conf().get("device")))
    check("音色填错就回退默认",
          rp_config.save_speech_conf({"voice": "乱写"})["voice"] == "vivian")
    check("语音语言跟正文走",
          rp_config.SPEECH_LANGS[rp_config.language_of()] in ("chinese", "english"))

    # 音色表：角色名换音色，换不出就是空串（退回默认音色）
    _vt = {"voices": ".".join(["\u51db=vivian", "\u5f15\u8ff0=ryan", "*=eric"]).replace(".", chr(10))}
    check("音色表按角色查",
          rp_speech.voice_for(_vt, "\u51db") == "vivian"
          and rp_speech.voice_for(_vt, "\u5f15\u8ff0") == "ryan", str(_vt))
    check("音色表有兜底",
          rp_speech.voice_for(_vt, "\u6ca1\u914d\u8fc7\u7684\u4eba") == "eric")
    check("没配音色表就不换",
          rp_speech.voice_for({"voices": ""}, "\u51db") == "")
    check("空角色走兜底",
          rp_speech.voice_for(_vt, "") == "eric")

    # 模型路径相对项目根走，写绝对路径也认
    check("模型路径能拼绝对路径",
          os.path.isabs(rp_speech.model_path({"model": "models/x.tmod"})),
          rp_speech.model_path({"model": "models/x.tmod"}))
    try:
        rp_speech.model_path({"model": ""})
        _blank_ok = False
    except rp_speech.SpeechError:
        _blank_ok = True
    check("模型没配就报错", _blank_ok)

    _html_sp = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("设置里有风格表", 'id="styles-table"' in _html_sp)
    check("设置里有模型路径", 'id="sp-model"' in _html_sp)
    check("设置里没 voco 残留", "voco" not in _html_sp)
    _ui = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("分段朗读入口在", "export function segmentsOf" in _ui
          and "export async function speakSegments" in _ui)

    # 跨币种的累计要分开记，面板才能写成 ¥3.2 + $0.5；混加会得到一个不对的数。
    # 期望值不能写死成 1.0：国内厂商有峰谷价（工作日 9—12、14—18 翻倍），同一份
    # 代码上午跑和下午跑出来的数不一样，写死等于让这条断言只在某个钟点绿。
    # 用当前时刻算一份当期望值，另外单独压住"两个币种不能相等"——不然万一
    # estimate_cost 退化成恒返回 0，这一条会跟着假绿。
    _mix = "zz-mix-currency"
    rp_metrics.TOTAL["by_session"].pop(_mix, None)
    _u = {"prompt_tokens": 1000000}
    _want_cny = rp_config.estimate_cost("deepseek-flash", _u)["total"]
    _want_usd = rp_config.estimate_cost("gpt-4o", _u)["total"]
    rp_metrics.record(_u, "deepseek-flash", sid=_mix)
    rp_metrics.record(_u, "gpt-4o", sid=_mix)
    _book = rp_metrics.snapshot(_mix)["total"]["cost_by_cur"]
    check("累计费用按币种分开记",
          _want_cny > 0 and _want_usd > 0 and _want_cny != _want_usd
          and abs(_book.get("CNY", 0) - _want_cny) < 1e-9
          and abs(_book.get("USD", 0) - _want_usd) < 1e-9,
          "%s 期望 CNY=%s USD=%s" % (_book, _want_cny, _want_usd))
    rp_metrics.TOTAL["by_session"].pop(_mix, None)
    check("未知模型不乱报价", rp_config.estimate_cost("mystery-model", {}) is None)

    rp_metrics.record({"prompt_tokens": 100, "completion_tokens": 50}, "deepseek-chat")
    _snap = rp_metrics.snapshot()
    check("面板能读到本轮用量", _snap["usage"]["prompt_tokens"] == 100, str(_snap["usage"]))
    check("面板能读到累计", _snap["total"]["calls"] >= 1, str(_snap["total"]))

    # 87. 重发回滚：消息之外的符生状态也要一起退
    _rw = {
        "turn": 3,
        "messages": [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b", "turn": 1,
             "snap": {"status": {"present": ["甲"]}, "states": {"甲": "站着"}}},
            {"role": "user", "content": "c"},
            {"role": "assistant", "content": "d", "turn": 2,
             "snap": {"status": {"present": ["甲", "乙"]}, "states": {"甲": "坐下", "乙": "进门"}}},
            {"role": "user", "content": "e"},
            {"role": "assistant", "content": "f", "turn": 3,
             "snap": {"status": {"present": ["乙"]}, "states": {"甲": "离开", "乙": "守着"}}},
        ],
        "status": {"present": ["乙"]},
        "characters": [{"name": "甲", "state": "离开"}, {"name": "乙", "state": "守着"}],
        "facts": [{"turn": 0, "fact": "旧事"}, {"turn": 1, "fact": "中间事"}, {"turn": 2, "fact": "最后一件"}],
        "lore": [{"keys": "旧", "content": "x", "turn": 0}, {"keys": "新", "content": "y", "turn": 2}],
        "summary": "旧摘要",
        "compressed_upto": 5,
    }
    # 退到第二轮回复之前（index=4）
    rp_api._rewind_to(_rw, 4)
    check("回滚：消息截到重发点", len(_rw["messages"]) == 4, str(len(_rw["messages"])))
    check("回滚：轮次跟着退", _rw["turn"] == 2, str(_rw["turn"]))
    check("回滚：未来的事实清掉",
          [f["fact"] for f in _rw["facts"]] == ["旧事", "中间事"], str(_rw["facts"]))
    check("回滚：未来的词条清掉",
          [e["keys"] for e in _rw["lore"]] == ["旧"], str(_rw["lore"]))
    check("回滚：场景恢复到那一轮",
          _rw["status"].get("present") == ["甲", "乙"], str(_rw["status"]))
    check("回滚：角色状态恢复",
          [c["state"] for c in _rw["characters"]] == ["坐下", "进门"],
          str([c["state"] for c in _rw["characters"]]))
    check("回滚：摘要不留作废剧情", _rw["summary"] == "")

    # 退到开头：第一轮的事实也要没，不能因为 turn=0 就绕过去
    _rw2 = {
        "turn": 1,
        "messages": [{"role": "user", "content": "a"},
                     {"role": "assistant", "content": "b", "turn": 1}],
        "facts": [{"turn": 0, "fact": "第一轮的事"}],
        "characters": [{"name": "甲", "state": "旧状态"}],
        "status": {"present": ["甲"]},
    }
    rp_api._rewind_to(_rw2, 0)
    check("回滚到开头：事实归零", _rw2["facts"] == [], str(_rw2["facts"]))
    check("回滚到开头：场景不留残影",
          _rw2["status"] == {} and _rw2["characters"][0]["state"] == "",
          str((_rw2["status"], _rw2["characters"])))

    # 88. 产品名一处不漏：标签页、侧栏品牌、启动日志、README 标题
    _tpl = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    check("标签页标题是代面", "<title>代面 · RP Chat</title>" in _tpl)
    check("侧栏品牌是代面", "🎭 代面<span class=\"ver\"" in _tpl)
    check("旧名不残留", "灵枢" not in _tpl)

    # 89. 一键启动脚本：该跳的跳，不该跳的不能跳
    _ps = ROOT / "start.ps1"
    check("启动脚本在根目录", _ps.exists())
    _pst = _ps.read_text(encoding="utf-8-sig")
    check("脚本用 venv", "-m venv" in _pst and ".venv" in _pst)
    check("脚本记住依赖指纹", ".requirements.hash" in _pst)
    check("指纹不依赖 Get-FileHash（部分机器没这个模块）",
          "(Get-FileHash" not in _pst and "SHA256" in _pst)
    check("启动脚本带着中文，读时要 UTF-8 BOM",
          _ps.read_bytes()[:3] == b"\xef\xbb\xbf")
    check("启动脚本不传 py -3",
          "'-3'" not in _pst)

    # 90. 安全基线：跨站、Host、体积、CVE 下限
    _api = (ROOT / "rp" / "api.py").read_text(encoding="utf-8")
    _cfg = (ROOT / "rp" / "config.py").read_text(encoding="utf-8")
    _req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    check("写请求有跨站守卫", "before_request" in _api and "拒绝跨站请求" in _api)
    # 光看源码里有没有 TRUSTED_HOSTS 是假绿：配错了照样过。真发两个请求，
    # 一个本机 Host 该通、一个陌生 Host 该被 400 挡在外面。
    _ok_host = client.get("/api/sessions", headers={"Host": "127.0.0.1:5000"})
    _bad_host = client.get("/api/sessions", headers={"Host": "evil.example.com"})
    check("本机 Host 能进", _ok_host.status_code == 200,
          "实际 %d" % _ok_host.status_code)
    check("陌生 Host 被挡在视图之外", _bad_host.status_code == 400,
          "实际 %d" % _bad_host.status_code)
    # 局域网地址要能在白名单里，不然手机连进来是 400
    _hosts = rp_config.app.config["TRUSTED_HOSTS"]
    check("局域网地址在白名单里",
          bool(rp_config.LAN_IP) and rp_config.LAN_IP in _hosts,
          "LAN_IP=%r 白名单=%r" % (rp_config.LAN_IP, _hosts))
    check("请求体有上限", "MAX_CONTENT_LENGTH" in _cfg)
    check("安全响应头已注入", "X-Content-Type-Options" in _api)
    check("urllib3 下限跟上 CVE", "urllib3>=2.8.1" in _req)
    # 光看 requirements 是假绿：声明改了、环境没动，自检也会过。
    # CVE-2026-21441 的触发条件就在 llm.py 的 stream=True 里。
    import urllib3 as _urllib3
    _uv = tuple(int(x) for x in _urllib3.__version__.split(".")[:3])
    check("urllib3 实装版本已过 CVE 线", _uv >= (2, 6, 3), _urllib3.__version__)
    check("入参不再直接 .strip()", '(data.get("message") or "").strip()' not in _api)
    check("日志不写剧情原文", "raw=answer[" not in _api)

    # 地点只走 location：写进 place 等于丢到无人读的键
    _loc_sess = {"id": "t-loc", "characters": [{"name": "甲", "state": ""}],
                 "status": {}, "user_name": "我"}
    _loc_orig = rp_characters.model_text
    rp_characters.model_text = lambda *a, **k: (
        "场景：地点=某酒馆｜在场=甲｜离场=" + chr(10) + "状态：靠在柜台边")
    try:
        rp_characters.refresh_states(_loc_sess, "甲走进了酒馆。")
    finally:
        rp_characters.model_text = _loc_orig
    _loc_st = _loc_sess.get("status") or {}
    check("地点统一写 location",
          _loc_st.get("location") == "某酒馆" and "place" not in _loc_st,
          str(_loc_st)[:200])

    # 文档与实现的路由数对得上
    _doc = (ROOT / "docs" / "DATA.md").read_text(encoding="utf-8")
    _routes = len([1 for ln in _api.split(chr(10))
                   if ln.startswith(("@app.get", "@app.post", "@app.put", "@app.delete"))])
    _rows = len([1 for ln in _doc.split(chr(10))
                 if ln.startswith("    GET ") or ln.startswith("    POST ")
                 or ln.startswith("    PUT ") or ln.startswith("    DELETE ")])
    check("路由表与实现同数", _routes == _rows, "%d vs %d" % (_routes, _rows))
    check("SSE 文档写对字段名", '"content": "正文增量"' in _doc)

    # 91. 前端模块：调用了但从未定义的函数。
    # syncThemeSeg 就是这么漏的：三处调用、零处定义，而它在
    # openPrefs() 里，抛错位置恰好在 remove('hidden') 之前——设置弹窗永远开不了。
    # node --check 只看语法，看不出这个。
    import re as _re
    _js_dir = ROOT / "static" / "js"
    _keywords = {
        "if", "for", "while", "switch", "catch", "return", "typeof", "function", "parseInt",
        "parseFloat", "isNaN", "String", "Number", "Boolean", "Array", "Object", "JSON",
        "Math", "Date", "Promise", "Map", "Set", "console", "fetch", "setTimeout",
        "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame",
        "encodeURIComponent", "decodeURIComponent", "alert", "confirm", "await", "new",
        "super", "do", "else", "try", "throw", "delete", "void", "in", "of", "case",
        "async", "import", "export", "default", "from", "class", "extends", "yield", "this",
    }
    for _p in sorted(_js_dir.glob("*.js")):
        _src = _p.read_text(encoding="utf-8")
        _def = set(_keywords)
        for _m in _re.finditer(r"(?:^|\n)\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z0-9_$]+)", _src):
            _def.add(_m.group(1))
        for _m in _re.finditer(r"(?:^|\n)\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)\s*=", _src):
            _def.add(_m.group(1))
        for _m in _re.finditer(r"import\s*\{([^}]+)\}\s*from", _src):
            for _part in _m.group(1).split(","):
                _n = _part.strip().split(" as ").pop().strip()
                if _n:
                    _def.add(_n)
        for _m in _re.finditer(r"function\s*\(([^)]*)\)", _src):
            for _arg in _m.group(1).split(","):
                _n = _arg.strip().split("=")[0].strip()
                if _n:
                    _def.add(_n)
        for _m in _re.finditer(r"\(\s*([A-Za-z0-9_$,\s]*)\s*\)\s*=>", _src):
            for _arg in _m.group(1).split(","):
                _n = _arg.strip()
                if _n:
                    _def.add(_n)
        for _m in _re.finditer(r"catch\s*\(\s*([A-Za-z0-9_$]+)", _src):
            _def.add(_m.group(1))
        _called = set(_re.findall(r"(?:^|[^.A-Za-z0-9_$])([a-z][A-Za-z0-9_$]*)\s*\(", _src))
        # 前三个是方法名或解构回调参数，不是未定义函数
        _skip = {"constructor", "onEvent", "onStop", "onGo", "onChange", "close", "remove", "syncHeader"}
        _miss = sorted(_n for _n in _called if _n not in _def and _n not in _skip)
        check("前端无未定义调用：" + _p.name, not _miss, ", ".join(_miss))

    # 摘要字数跟档位走：它要被压掉的量约束，不能是固定值
    for _lv in ("basic", "standard", "advanced"):
        _lim = rp_config.TIER_LIMITS[_lv]
        check("档位 %s 定义了摘要字数" % _lv, "summary" in _lim, str(_lim.get("summary")))
    _sz = [rp_config.TIER_LIMITS[k]["summary"] for k in ("basic", "standard", "advanced")]
    check("摘要字数随档位递增", _sz == sorted(_sz) and len(set(_sz)) == 3, str(_sz))
    check("默认摘要字数与初级档一致",
          rp_config.WRITING_DEFAULTS["summary_chars"] == rp_config.TIER_LIMITS["basic"]["summary"])
    # 5% 是经验值：3% 在高级档上是 800 字压三万，细节掉得太多；
    # 大了又挤占每轮预算（摘要是每轮都注入的）。
    for _lv in ("basic", "standard", "advanced"):
        _lim = rp_config.TIER_LIMITS[_lv]
        _ratio = _lim["summary"] / _lim["context"]
        check("档位 %s 摘要占上下文 5%%" % _lv,
              abs(_ratio - 0.05) < 0.005, "%.3f" % _ratio)
        check("档位 %s 摘要在合法范围内" % _lv,
              rp_config.WRITING_BOUNDS["summary_chars"][0] <= _lim["summary"]
              <= rp_config.WRITING_BOUNDS["summary_chars"][1], str(_lim["summary"]))

    # 92. busy 要能被读到：界面刷新后靠它分辨"还在写"还是"没答上"
    _bs = client.post("/api/sessions", json={}).get_json()
    _bsid = _bs["id"]
    check("平时 busy 是假", client.get("/api/sessions/" + _bsid).get_json().get("busy") is False)
    rp_storage.try_acquire_busy(_bsid)
    check("生成中 busy 是真", client.get("/api/sessions/" + _bsid).get_json().get("busy") is True)
    check("生成中不让回滚快照",
          client.post("/api/sessions/" + _bsid + "/snapshots/x/restore").status_code == 409)
    rp_storage.release_busy(_bsid)
    check("写完 busy 变回假", client.get("/api/sessions/" + _bsid).get_json().get("busy") is False)
    check("busy 不落盘", "busy" not in (rp_storage.load_session(_bsid) or {}))
    client.delete("/api/sessions/" + _bsid)

    # 93. 封面：路径靠 BASE_DIR 推、可撤销、拒绝路径穿越
    from rp import covers as _cov
    check("封面目录在数据目录下", _cov.COVERS_DIR.startswith(rp_config.DATA_DIR))
    # "算出来的"就是：它必须等于 DATA_DIR 拼 covers。写死盘符的话，
    # 换机器或换 LT_DATA_DIR 后就会指到一个不存在的地方。
    check("封面路径由数据目录推出",
          _cov.COVERS_DIR == os.path.join(rp_config.DATA_DIR, "covers"))
    check("封面名拒绝路径穿越", _cov.exists("../settings.json") is False)
    check("封面名拒绝空串", _cov.exists("") is False)

    _st = rp_stories.new_story("测试")
    check("新故事带封面字段", _st.get("cover") == "" and _st.get("cover_history") == [])
    rp_stories.set_cover(_st, "a.png", "p1")
    rp_stories.set_cover(_st, "b.png", "p2")
    check("换封面时旧图进历史", [h["name"] for h in _st["cover_history"]] == ["a.png"])
    check("封面提示词随图存", _st.get("cover_prompt") == "p2")
    rp_stories.undo_cover(_st)
    check("撤销回到上一张", _st.get("cover") == "a.png")
    check("撤销连提示词一起还原", _st.get("cover_prompt") == "p1")
    rp_stories.undo_cover(_st)
    check("没历史时撤销清空而不报错", _st.get("cover") == "")

    _blank = rp_stories.new_story("")
    check("空故事拼不出提示词", rp_stories.cover_prompt_from(_blank) == "")
    _rich = rp_stories.new_story("雨夜")
    _rich["world"] = "一座下了三天雨的小城。"
    _rich["characters"] = [{"name": "甲", "role": "摆渡人"}]
    _pp = rp_stories.cover_prompt_from(_rich)
    check("有设定时拼得出提示词", _pp and "甲" in _pp)
    check("提示词不会拼出句号加顿号", "。、" not in _pp)
    check("封面总长有上限", len(_pp) < 320, str(len(_pp)))

    # 94. 生图不能阻塞请求：开一张图要几十秒，路由里等它就是超时
    check("封面生图有后台任务入口", hasattr(rp_covers, "start_job"))
    check("封面进度可查", hasattr(rp_covers, "job_of"))
    check("未知任务返回 None", rp_covers.job_of("no-such-story") is None)
    _img_prev = rp_config.image_conf()
    _cover_timeout_env = os.environ.pop("LT_COVER_TIMEOUT", None)
    try:
        check("生图超时默认不低于 120 秒", rp_covers.gen_timeout() >= 120,
              str(rp_covers.gen_timeout()))
        rp_config.save_image_conf({"timeout": 321})
        check("生图超时按设置可配", rp_covers.gen_timeout() == 321,
              str(rp_covers.gen_timeout()))
        rp_config.save_image_conf({"timeout": 180})
        os.environ["LT_COVER_TIMEOUT"] = "90"
        check("默认超时可被环境变量覆盖", rp_covers.gen_timeout() == 90,
              str(rp_covers.gen_timeout()))
        rp_config.save_image_conf({"timeout": 321})
        check("设置的非默认超时优先于环境变量", rp_covers.gen_timeout() == 321,
              str(rp_covers.gen_timeout()))
    finally:
        rp_config.save_image_conf({"timeout": _img_prev.get("timeout") or 180})
        if _cover_timeout_env is None:
            os.environ.pop("LT_COVER_TIMEOUT", None)
        else:
            os.environ["LT_COVER_TIMEOUT"] = _cover_timeout_env

    # 95. 删故事要连带删它的封面，否则 covers 里全是孤儿图
    _ds = rp_stories.new_story("删图测试")
    rp_stories.save_story(_ds)
    _dn1, _dn2 = "zz_chk_live.jpg", "zz_chk_hist.jpg"
    for _n in (_dn1, _dn2):
        (_cov.COVERS_DIR and open(os.path.join(_cov.COVERS_DIR, _n), "wb").write(b"x"))
    rp_stories.set_cover(_ds, _dn1, "p1")
    rp_stories.set_cover(_ds, _dn2, "p2")
    rp_stories.save_story(_ds)
    check("删前两张图都在", _cov.exists(_dn1) and _cov.exists(_dn2))
    rp_stories.delete_story(_ds["id"])
    check("删故事后当前封面也没了", not _cov.exists(_dn2))
    check("删故事后历史封面也没了", not _cov.exists(_dn1))

    # 撤销不能只弹栈：被撤掉的那张要从磁盘上消失，否则越撤越多孤儿图
    _us = rp_stories.new_story("撤销测试")
    rp_stories.save_story(_us)
    _un = ["zz_undo_1.jpg", "zz_undo_2.jpg"]
    for _n in _un:
        open(os.path.join(_cov.COVERS_DIR, _n), "wb").write(b"x")
        rp_stories.set_cover(_us, _n, "p")
        rp_stories.save_story(_us)
    check("两张都在盘上", all(_cov.exists(_n) for _n in _un))
    rp_stories.undo_cover(_us)
    check("撤一步删一张", not _cov.exists(_un[1]) and _cov.exists(_un[0]))
    rp_stories.undo_cover(_us)
    check("撤到底也清干净", not _cov.exists(_un[0]))
    rp_stories.delete_story(_us["id"])

    # 文件被手删了也不能把坏引用回给前端
    check("不存在的封面当没封面", rp_stories._live_cover("nope.jpg") == "")
    check("真存在的封面照旧返回", rp_stories._live_cover(_dn1) == "")

    # 96. 缩略图要真的是另一张小图，不能拿原图当缩略图
    check("缩略图目录在封面目录下", _cov.THUMBS_DIR.startswith(_cov.COVERS_DIR))
    check("缩略图尺寸不超过屏幕需求的三倍", _cov.THUMB_SIZE <= 200, str(_cov.THUMB_SIZE))
    _tn = "zz_thumb_src.png"
    _tp = os.path.join(_cov.COVERS_DIR, _tn)
    _pillow_err_text = ""
    try:
        from PIL import Image
        Image.new("RGB", (832, 1216), (30, 40, 60)).save(_tp, "PNG")
        _okimg = True
    except Exception as _exc:
        _okimg = False
        _pillow_err_text = str(_exc)
    if not _okimg:
        # 缺 Pillow 时下面 8 条缩略图断言会全部消失。以前直接跳过，
        # 结果整份自检照样打 ALL CHECKS PASSED——必须留下一条明确的失败。
        check("缩略图测试需要 Pillow（缺了就算失败，8 条断言不能静默跳过）",
              False, _pillow_err_text)
    else:
        _full_bytes = os.path.getsize(_tp)
        check("能生成缩略图", _cov.make_thumb(_tn))
        _th = _cov.thumb_of(_tn)
        check("缩略图是 jpeg", _th.endswith(".jpg"), _th)
        _thb = os.path.getsize(_cov.thumb_path(_th))
        check("缩略图明显比原图小", _thb * 5 < _full_bytes, "%d vs %d" % (_thb, _full_bytes))
        with Image.open(_cov.thumb_path(_th)) as _im:
            check("缩略图真的被缩了", max(_im.size) <= _cov.THUMB_SIZE, str(_im.size))
        check("缩略图地址形状对", _cov.url_thumb(_tn).startswith("/covers/thumbs/"))
        check("不存在的缩略图不放行", _cov.is_thumb("nope.jpg") is False)
        check("缩略图名拒绝路径", _cov.is_thumb("../x.jpg") is False)
        _cov.drop(_tn)
        check("删原图连带删缩略图", not _cov.is_thumb(_th) and not _cov.exists(_tn))

    # 97. 封面管理：列出来、选回去、删得掉
    _ms = rp_stories.new_story("管理测试")
    rp_stories.save_story(_ms)
    _mn = ["zz_m1.jpg", "zz_m2.jpg", "zz_m3.jpg"]
    for _n in _mn:
        open(os.path.join(_cov.COVERS_DIR, _n), "wb").write(b"x")
        rp_stories.set_cover(_ms, _n, "p_" + _n)
    check("管理列表带当前那张", [i["name"] for i in rp_stories.cover_list(_ms)][0] == _mn[2])
    check("管理列表长度对", len(rp_stories.cover_list(_ms)) == 3)
    rp_stories.pick_cover(_ms, _mn[0])
    check("选回去就变当前", _ms["cover"] == _mn[0])
    check("选回去不丢原来那张", _mn[2] in [h["name"] for h in _ms["cover_history"]])
    rp_stories.forget_cover(_ms, _mn[1])
    check("删掉就不在列表里", _mn[1] not in [i["name"] for i in rp_stories.cover_list(_ms)])
    check("删掉连图一起没", not _cov.exists(_mn[1]))
    rp_stories.forget_cover(_ms, _ms["cover"])
    check("删掉当前就顶上一张", _ms["cover"] == _mn[2], _ms["cover"])
    rp_stories.delete_story(_ms["id"])

    # 98. 一次生成只能落一份图：ComfyUI 写在哪就用哪张，不再拄一份
    check("生图文件前缀已固定", isinstance(_cov.SAVE_PREFIX, str) and _cov.SAVE_PREFIX)
    class _StopWorkflow(Exception):
        pass
    _wf_orig_load = rp_covers._load_workflow
    _wf_orig_submit = rp_covers._submit
    _wf_seen = {}
    def _wf_submit(wf):
        _wf_seen["wf"] = wf
        raise _StopWorkflow()
    rp_covers._load_workflow = lambda: {rp_covers.NODE_SAVE: {"inputs": {}}}
    rp_covers._submit = _wf_submit
    try:
        try:
            rp_covers.generate("雨夜码头")
        except _StopWorkflow:
            pass
    finally:
        rp_covers._load_workflow = _wf_orig_load
        rp_covers._submit = _wf_orig_submit
    _wf_save = (((_wf_seen.get("wf") or {}).get(rp_covers.NODE_SAVE) or {})
                .get("inputs") or {})
    check("生图工作流带自定义输出目录",
          _wf_save.get("custom_path") == rp_covers.COVERS_DIR,
          str(_wf_save)[:200])
    _pf = _cov.SAVE_PREFIX + "_zz_probe.jpg"
    _pp = os.path.join(_cov.COVERS_DIR, _pf)
    open(_pp, "wb").write(b"x")
    check("能认出 ComfyUI 已写好的那张", _cov._written({"filename": _pf}) == _pp)
    check("名字对不上也能按前缀找到", _cov._written({"filename": "wrong.jpg"}) == _pp)
    os.unlink(_pp)
    check("真没图时不乱拿", _cov._written({"filename": "nope.jpg"}) is None)

    # 99. 健康检查里「静默丢数据」那一批的回归。
    # 这几条的共同点是出错时一句话都不说，所以断言要盯行为，不能只 grep 源码。
    import threading as _th
    from rp import speech as _sp
    _reentered = {"ok": False}

    def _reenter_reset():
        # 死锁现场：持着锁起进程失败 → reset() → 再抢同一把锁
        with _sp._serve_lock:
            _sp.reset()
        _reentered["ok"] = True

    _t95 = _th.Thread(target=_reenter_reset, daemon=True)
    _t95.start()
    _t95.join(5)
    check("语音锁可重入，vox 起不来不再把自己锁死", _reentered["ok"] and not _t95.is_alive())

    from rp.characters import _trim_book, FACTS_MAX, MANUAL_FACTS_MAX
    _book = ([{"fact": "手填设定第%d条" % i, "manual": True, "state": "active"}
              for i in range(60)]
             + [{"fact": "自动记账第%d条" % i, "state": "active"} for i in range(60)])
    _trim_book(_book)
    _man = sum(1 for f in _book if f.get("manual"))
    _auto = sum(1 for f in _book if not f.get("manual"))
    check("手填事实不被自动记账挤掉", _man == 60 and _auto == FACTS_MAX,
          "手填 %d / 自动 %d" % (_man, _auto))
    _big = [{"fact": "手填第%d条" % i, "manual": True, "state": "active"}
            for i in range(MANUAL_FACTS_MAX + 40)]
    _trim_book(_big)
    check("手填也有自己的上限", len(_big) == MANUAL_FACTS_MAX, str(len(_big)))

    from rp import snapshots as _sn95
    check("快照来源能从文件名认出来",
          _sn95.reason_of("20260101-120000-settings.json") == "settings"
          and _sn95.reason_of("20260101-120000-restore.json") == "restore")

    # 回滚「设定」快照只能还原设定，聊天记录得留着
    _s95 = client.post("/api/sessions", json={}).get_json()
    _sid95 = _s95["id"]
    client.put("/api/sessions/" + _sid95, json={"world": "改过的世界设定"})
    _names95 = [x["name"] for x in _sn95.list_snapshots(_sid95)]
    _st95 = rp_storage.load_session(_sid95)
    _st95["messages"] = [{"role": "user", "content": "快照之后聊的"}]
    rp_storage.save_session(_st95)
    _setting95 = [n for n in _names95 if _sn95.reason_of(n) == "settings"][0]
    client.post("/api/sessions/%s/snapshots/%s/restore" % (_sid95, _setting95), json={})
    _after95 = rp_storage.load_session(_sid95)
    check("回滚设定快照不吃聊天记录",
          len(_after95["messages"]) == 1 and _after95.get("world") == "",
          "消息 %d 条，world=%r" % (len(_after95["messages"]), _after95.get("world")))
    try:
        os.remove(os.path.join(rp_config.DATA_DIR, _sid95 + ".json"))
    except OSError:
        pass
    import shutil as _sh95
    _sh95.rmtree(os.path.join(rp_config.DATA_DIR, "snapshots", _sid95), ignore_errors=True)

    # 把设置文件指到不存在的目录，让写盘必然失败，看响应是不是真变成 500。
    # 只断言"函数还在"是不够的：返回元组时 Flask 会砸成 TypeError，比原来更糟。
    _saved_path = rp_config.SETTINGS_PATH
    try:
        rp_config.SETTINGS_PATH = os.path.join(TMP_DIR, "_nodir_xyz", "settings.json")
        _bad = client.put("/api/speech-config", json={"mode": "off"})
        check("设置写盘失败会报 500", _bad.status_code == 500,
              "实际 %d" % _bad.status_code)
    finally:
        rp_config.SETTINGS_PATH = _saved_path
    # 路径修好之后第一次请求就得恢复正常：失败标记只该用一次
    _ok = client.put("/api/speech-config", json={"mode": "off"})
    check("上一次失败不牵连下一个请求", _ok.status_code == 200,
          "实际 %d" % _ok.status_code)
    _lost_sid = client.post("/api/sessions", json={}).get_json()["id"]
    _lost_orig_events = rp_api.completion_events
    def _lost_events(messages, **kw):
        yield {"type": "delta", "content": "他推门进来。"}
        _lost_path = rp_storage.session_path(_lost_sid)
        if _lost_path:
            try:
                os.remove(_lost_path)
            except OSError:
                pass
        yield {"type": "final", "text": "他推门进来。", "attempts": 1,
               "reasoning": ""}
    rp_api.completion_events = _lost_events
    try:
        _lost_resp = client.post("/api/chat", json={"session_id": _lost_sid,
                                                    "message": "我推门。"})
        _wait_until(lambda: not rp_storage.is_busy(_lost_sid), 5)
    finally:
        rp_api.completion_events = _lost_orig_events
    check("会话在生成途中被删会报错而非静默丢弃",
          "在生成过程中被删掉了" in _lost_resp.get_data(as_text=True))
    _ui95 = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("朗读失败会告诉用户", "ttsWarned" in _ui95)

    # 100. 剩下那批 P2 的回归。同样的规矩：认行为，别只 grep 源码。

    # 生图任务不能卡在 running：收尾一步抛异常也得把状态改掉
    # 真跑一遍：让最后那步写盘抛异常，状态必须变成 error，不能停在 running
    _job_orig = (rp_covers.generate, rp_stories.load_story,
                 rp_covers.make_thumb, rp_stories.save_story, rp_stories.set_cover)

    def _disk_full(*a, **k):
        raise OSError("磁盘满了")

    rp_covers.generate = lambda *a, **k: "fake.jpg"
    rp_stories.load_story = lambda sid: {"id": sid, "cover_history": []}
    rp_covers.make_thumb = lambda n: False
    rp_stories.set_cover = lambda *a, **k: None
    rp_stories.save_story = _disk_full
    try:
        rp_covers._run_job("jobtest", "p", "", 1)
        _job = rp_covers.job_of("jobtest") or {}
    finally:
        (rp_covers.generate, rp_stories.load_story,
         rp_covers.make_thumb, rp_stories.save_story,
         rp_stories.set_cover) = _job_orig
    check("生图收尾出错不会卡在 running", _job.get("state") == "error", str(_job))
    _zj_orig_run = rp_covers._run_job
    _zj_orig = rp_covers._JOBS.get("zz-zombie-probe")
    rp_covers._run_job = lambda *a, **k: None
    try:
        rp_covers._JOBS["zz-zombie-probe"] = {
            "state": "running", "started": time.time() - 300,
            "prompt": "old", "error": "", "cover": ""}
        rp_covers.start_job("zz-zombie-probe", "new", "", timeout=1)
        _zj_old = rp_covers.job_of("zz-zombie-probe") or {}
        rp_covers._JOBS["zz-zombie-probe"] = {
            "state": "running", "started": time.time() - 30,
            "prompt": "old", "error": "", "cover": ""}
        _zj_kept = rp_covers.start_job("zz-zombie-probe", "newer", "",
                                       timeout=1) or {}
    finally:
        rp_covers._run_job = _zj_orig_run
        if _zj_orig is None:
            rp_covers._JOBS.pop("zz-zombie-probe", None)
        else:
            rp_covers._JOBS["zz-zombie-probe"] = _zj_orig
    check("生图僵尸任务会过期",
          _zj_old.get("state") == "running" and _zj_old.get("prompt") == "new",
          str(_zj_old))
    check("还活着的生图任务不重复提交", _zj_kept.get("prompt") == "old",
          str(_zj_kept))

    # 工作流校验要能拦住「节点在、但没 inputs」的那种
    _bad_wf = {n: {"class_type": "X"} for n in rp_covers.NODE_ROLES}
    check("没 inputs 的工作流被拦住", bool(rp_covers.workflow_problems(_bad_wf)))
    _half_wf = {n: {"class_type": "X", "inputs": {}} for n in rp_covers.NODE_ROLES}
    check("节点字段不全也会被拦", bool(rp_covers.workflow_problems(_half_wf)))
    check("现有工作流仍然可用", not rp_covers.workflow_problems(rp_covers._load_workflow()))

    # 会话列表缓存：文件没动就复用，动过必须重读
    _csid = rp_storage.new_session("缓存测试")["id"]
    _cs = rp_storage.new_session("缓存测试")
    _cs["id"] = _csid
    rp_storage.save_session(_cs)
    _first = [x for x in rp_storage.list_sessions() if x["id"] == _csid][0]
    _cs2 = rp_storage.load_session(_csid)
    _cs2["title"] = "改过的标题"
    _cs2["messages"] = [{"role": "user", "content": "一"}]
    rp_storage.save_session(_cs2)
    _third = [x for x in rp_storage.list_sessions() if x["id"] == _csid][0]
    check("会话列表缓存会跟着文件刷新",
          _first["title"] == "缓存测试" and _third["title"] == "改过的标题"
          and _third["message_count"] == 1,
          "%r -> %r" % (_first["title"], _third["title"]))
    try:
        os.remove(os.path.join(rp_config.DATA_DIR, _csid + ".json"))
    except OSError:
        pass
    rp_storage.list_sessions()      # 让它把删掉的那条从缓存里摘掉
    check("删掉的会话不留在缓存", _csid not in rp_storage._list_cache)

    # 局域网地址：取不到时能从网卡枚举里退回来
    _real_socket = socket.socket

    class _NoSocket:
        def __init__(self, *a, **k):
            raise OSError("模拟网卡没就绪")

    socket.socket = _NoSocket
    try:
        _fallback = rp_config._lan_ip()
    finally:
        socket.socket = _real_socket
    check("网卡还没起来也能拿到局域网地址", bool(_fallback), repr(_fallback))

    # 自检不许往真实 logs/ 里写假事件
    _log_dir = rp_metrics.LOG_DIR
    check("自检的日志写在临时目录里",
          os.path.abspath(_log_dir).startswith(os.path.abspath(TMP_DIR)), _log_dir)

    # 101. 版本号不许漂。这版我自己就先改了 CHANGELOG 后改 VERSION，靠人记不住。
    _root97 = ROOT
    _ver97 = rp_config.VERSION
    _readme97 = (_root97 / "README.md").read_text(encoding="utf-8")
    _cl97 = (_root97 / "docs" / "CHANGELOG.md").read_text(encoding="utf-8")
    check("README 版本跟上 VERSION", "当前版本 **%s**" % _ver97 in _readme97, _ver97)
    # 日常提交把改动记在「未发布」区段，攒到发版时一并升号；
    # 这条防的是改了版本号却没更新文档，不是禁止未发布区段
    _first97 = _cl97.split("## ")[1]
    check("CHANGELOG 首条是当前版本或未发布区段",
          _first97.startswith(_ver97 + "：") or _first97.startswith("未发布"),
          _first97[:16])






    # 102. 表格没渲染出来时，保存不能把已有价格清空——读到空就保留原样。
    _mjs127 = (ROOT / 'static' / 'js' / 'main.js').read_text(encoding='utf-8')
    check('空表不覆盖已有单价', '(!nextPrices && prevPrices) ? prevPrices : nextPrices' in _mjs127)

    # 103. 设置面板按用途分节：文本模型、生图、语音各是一块，别全塞进
    # 一个折叠方块里；单价表跟着「谁在计费」走，放在文本模型那一节。
    _html126 = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')
    _model126 = _html126.index('data-sec="model"')
    _image126 = _html126.index('data-sec="image"')
    _speech126 = _html126.index('data-sec="speech"')
    check('生图和语音各占一节', _model126 < _image126 < _speech126)
    check('单价表在文本模型节里', _model126 < _html126.index('prices-table') < _image126)
    check('写作节里不再有单价表', _html126.index('data-sec="writing"') > _image126)
    # 104. 单价表插在云端下面，可保存按钮原来在上面——挪完表格得把按钮
    # 也带下去，不然整节最底下没有保存入口，用户只能看见表格点不了保存。
    _pAt = _html126.index('prices-table')
    _sAt = _html126.index('data-save="model"')
    check('保存模型设置的按钮在单价表之后', _sAt > _pAt)
    check('保存按钮没跑到生图节去', _sAt < _image126)
    # 105. 这节管的是「怎么接」，不是「模型在哪跑」：下拉里第一项就是
    # 本地 Ollama，叫「云端模型」名不副实。
    check('接口小节改了名', '接口（OpenAI 兼容）' in _html126)
    check('不再叫云端模型', '云端模型（可选）' not in _html126)
    check('说明写清了不是模型在哪跑', '怎么接模型' in _html126)

    # 106. 称呼也是同一个人：「沈如珠」的设定写着「是{主角}的小姨」，
    # 正文里一声「小姨」不该单开一张卡。
    _c125 = [{'name': '沈如珠', 'role': '33岁，是{主角}的小姨。', 'state': ''},
             {'name': '沈双柠', 'role': '14岁，是{主角}的表妹。', 'state': '小姨在背后推她'},
             {'name': '沈如月', 'role': '36岁，是{主角}的妈妈。', 'state': ''}]
    _n125 = [c['name'] for c in _c125]
    check('称呼能认回设定里写过它的人',
          rp_characters.same_person('小姨', _n125, _c125) == '沈如珠')
    check('设定判称呼不看状态',
          rp_characters.same_person('表妹', _n125, _c125) == '沈双柠')
    check('名字的一部分不算称呼',
          rp_characters.same_person('双柠', ['沈如珠'], _c125) == '')
    check('真角色之间不互相吞并',
          rp_characters.same_person('顾清岚', ['顾清岚及警员'], None) == '')
    check('多个人都对得上时不合并',
          rp_characters.same_person('太太', ['林太太', '秦太太'], None) == '')

    # 107. 正文里写简称（「双柠」）不能给同一个人再建一张卡。
    # 判据是子串包含，但对上多个人时不合并——并错比多一张卡更糟。
    check('简称归到全名', rp_characters.same_person('双柠', ['沈双柠']) == '沈双柠')
    check('毫不相干的不乱并', rp_characters.same_person('小姨', ['沈如珠']) == '')

    # 真跑一遍：present 里混进简称，要先把名字归一，别让它落到补卡那一步
    def _t124(present, chars):
        _s = {'id': 't124', 'characters': chars, 'user_name': '谭谈',
              'status': {'present': list(present), 'location': '浴室'}}
        _orig = rp_characters.model_text
        rp_characters.model_text = lambda *a, **k: (
            '场景：地点=浴室｜在场=谭谈,双柠｜离场=' + chr(10) + '双柠' + chr(10) + '状态：脸红透')
        try:
            rp_characters.refresh_states(_s, '双柠被按住。')
        finally:
            rp_characters.model_text = _orig
        return (_s.get('status') or {}).get('present') or []

    _p124 = _t124(['谭谈', '沈双柠', '双柠'], [{'name': '沈双柠', 'state': ''}])
    check('present 里的简称被归一成全名', '沈双柠' in _p124 and '双柠' not in _p124, str(_p124))

    # 108. 状态更新挪到后台：正文一完就发 done，算完留个记号给前端来取。
    # 计算期间绝不能持会话锁——模型请求几秒起步，持锁会把这一局的 GET 全堵住。
    _chat123 = (ROOT / 'static' / 'js' / 'chat.js').read_text(encoding='utf-8')
    _bg_sid = client.post("/api/sessions", json={}).get_json()["id"]
    _bg_row = rp_storage.load_session(_bg_sid) or {}
    _bg_row["mode"] = "rp"
    _bg_row["user_name"] = "我"
    _bg_row["characters"] = [{"name": "甲", "role": "", "state": "",
                               "history": []}]
    rp_storage.save_session(_bg_row)
    _bg_entered = threading.Event()
    _bg_release = threading.Event()
    _bg_calls = []
    _bg_orig_refresh = rp_api.refresh_states
    _bg_orig_events = rp_api.completion_events
    _bg_orig_compress = rp_api.background_compress
    def _bg_refresh(sess, body):
        _bg_calls.append((threading.get_ident(), body))
        _bg_entered.set()
        _bg_release.wait(5)
    def _bg_stream(messages, **kw):
        yield {"type": "delta", "content": TURN_TEXT}
        yield {"type": "final", "text": TURN_TEXT, "attempts": 1,
               "reasoning": ""}
    rp_api.refresh_states = _bg_refresh
    rp_api.completion_events = _bg_stream
    # 后台压缩也会短暂拿同一把锁；这里只验状态更新本身不持锁
    rp_api.background_compress = lambda sid: None
    _bg_result = {}
    def _bg_request():
        _bg_result["tid"] = threading.get_ident()
        _bg_result["client"] = lt.app.test_client()
        _bg_result["client"].environ_base = {"CONTENT_TYPE": "application/json"}
        _bg_result["resp"] = _bg_result["client"].post(
            "/api/chat", json={"session_id": _bg_sid, "message": "我推门。"})
    _bg_thread = threading.Thread(target=_bg_request, daemon=True)
    _bg_returned = False
    _bg_free = False
    _bg_thread.start()
    try:
        _bg_entered.wait(5)
        _bg_thread.join(3)
        _bg_returned = not _bg_thread.is_alive()
        _bg_lock = rp_storage.get_session_lock(_bg_sid)
        _bg_free = _bg_lock.acquire(blocking=False)
        if _bg_free:
            _bg_lock.release()
        _bg_release.set()
        _bg_thread.join(5)
    finally:
        _bg_release.set()
        rp_api.refresh_states = _bg_orig_refresh
        rp_api.completion_events = _bg_orig_events
        rp_api.background_compress = _bg_orig_compress
        if _bg_thread.is_alive():
            _bg_thread.join(5)
    _bg_done = ([e for e in _sse_events(_bg_result["resp"])
                 if e.get("type") == "done"]
                if _bg_result.get("resp") is not None else [])
    check("正文请求不等状态更新算完", _bg_returned, str(_bg_calls))
    check("后台算状态时不握会话锁", _bg_free)
    check("状态更新跑在另一条线程",
          bool(_bg_calls) and _bg_calls[0][0] != _bg_result.get("tid"),
          str(_bg_calls[:1]) + " vs " + str(_bg_result.get("tid")))
    check("done 带上待算标记",
          bool(_bg_done) and _bg_done[0].get("states_pending") is True,
          str(_bg_done)[:200])
    _bg_turn = _bg_done[0].get("turn_no") if _bg_done else None
    _bg_settled = bool(_bg_turn) and _wait_until(
        lambda: int((rp_storage.load_session(_bg_sid) or {})
                    .get("states_done") or 0) == int(_bg_turn), 3)
    check("算完留轮次记号给前端取", _bg_settled,
          str((rp_storage.load_session(_bg_sid) or {}).get("states_done")))
    check('前端按记号判断算没算完', 'states_done' in _chat123 and 'waitStates' in _chat123)

    # 109. 状态键按对话共享：一张卡写了键，同对话别的角色按它记；
    # 整套都没键就不产键值对；换个对话就是另一套。用假模型跑真函数。
    def _t122(chars, reply):
        _s = {'id': 't122', 'characters': chars,
              'status': {'present': ['甲'], 'location': '屋'}, 'user_name': '我'}
        _orig = rp_characters.model_text
        rp_characters.model_text = lambda *a, **k: reply
        try:
            rp_characters.refresh_states(_s, '乙进来坐下。')
        finally:
            rp_characters.model_text = _orig
        return {c['name']: (c.get('state') or '')
                for c in rp_characters.ensure_characters(_s)}

    _r122 = '场景：地点=屋｜在场=甲,乙｜离场=' + chr(10) + '乙' + chr(10) + '好感度：80/100' + chr(10) + '性欲值：60/100'
    check('对话有键时，空卡按对话的键写',
          _t122([{'name': '甲', 'state': '［好感度：70/100］'}, {'name': '乙', 'state': ''}], _r122)['乙']
          == '［好感度：80/100］')
    check('整套没键时不吃模型编的键值对',
          _t122([{'name': '甲', 'state': ''}, {'name': '乙', 'state': ''}], _r122)['乙'] == '')
    check('另一套键不会串进这个对话',
          _t122([{'name': '甲', 'state': '［堕落度：20/100］'}, {'name': '乙', 'state': ''}],
                '场景：地点=屋｜在场=甲,乙｜离场=' + chr(10) + '乙' + chr(10) + '好感度：80/100')['乙']
          == '')

    # P3 那批的回归
    _html97 = (_root97 / "templates" / "index.html").read_text(encoding="utf-8")
    _o97 = len(re.findall(r"<div\b", _html97, re.I))
    _c97 = len(re.findall(r"</div\s*>", _html97, re.I))
    check("模板里的 div 配平", _o97 == _c97, "%d vs %d" % (_o97, _c97))

    _long = rp_storage.new_session("标" * 5000)
    _long["id"] = "cccc0003cccc"
    rp_storage.save_session(_long)
    _back = rp_storage.load_session("cccc0003cccc")
    check("五千字的标题落盘就被截断", len(_back["title"]) == rp_storage.TITLE_MAX,
          str(len(_back["title"])))
    os.remove(os.path.join(rp_config.DATA_DIR, "cccc0003cccc.json"))

    check("日志单文件有上限", rp_metrics.MAX_BYTES > 0)
    check("币种符号由后端给",
          client.get("/api/config").get_json().get("currency_sign", {}).get("CNY"))

    # 110. 备份往返。这是唯一的数据恢复路径，之前一条断言都没有。
    _bkid = rp_storage.new_session("备份往返")["id"]
    _bk = rp_storage.new_session("备份往返")
    _bk["id"] = _bkid
    _bk["world"] = "备份时的世界"
    rp_storage.save_session(_bk)

    _pkg = client.post("/api/backups", json={})
    check("能打出备份包", _pkg.status_code in (200, 201), str(_pkg.status_code))
    _items = (_pkg.get_json() or {}).get("items") or []
    # 用接口回的那一份，不要 items[0]：同一秒里可能有好几个包，mtime 一样，
    # 取"列表第一个"会飘到别的包上，断言就时绿时红。
    _name = ((_pkg.get_json() or {}).get("item") or {}).get("name") or ""
    check("备份包出现在列表里", any(x.get("name") == _name for x in _items), str(_name)[:40])

    # 备份之后改掉内容，再还原，应该回到备份那一刻
    _bk2 = rp_storage.load_session(_bkid)
    _bk2["world"] = "备份之后改坏的"
    rp_storage.save_session(_bk2)
    _atomic = []
    _orig_replace = os.replace
    def _spy_replace(src, dst):
        _atomic.append((src, dst))
        return _orig_replace(src, dst)
    os.replace = _spy_replace
    try:
        _res = client.post("/api/backups/%s/restore" % _name, json={})
    finally:
        os.replace = _orig_replace
    check("备份能还原", _res.status_code == 200, str(_res.status_code))
    _back = rp_storage.load_session(_bkid) or {}
    check("还原把内容退回去了", _back.get("world") == "备份时的世界",
          repr(_back.get("world")))

    check("还原按临时文件原子替换",
          any(str(src).endswith(".restore.tmp")
              and str(dst).startswith(os.path.normpath(rp_config.DATA_DIR) + os.sep)
              for src, dst in _atomic),
          str(_atomic)[:200])
    # 包里的路径不许跑出 data/ 外面
    _evil_name = "lt-data-20990101-000000-evil.zip"
    _evil_path = os.path.join(rp_backup.BACKUP_DIR, _evil_name)
    _evil_out = os.path.normpath(os.path.join(rp_config.DATA_DIR, "..",
                                              "zz-restore-escape.json"))
    rp_backup.ensure_dir()
    with zipfile.ZipFile(_evil_path, "w") as _evil_zf:
        _evil_zf.writestr("data/../zz-restore-escape.json", "{}")
    _evil_written = False
    try:
        rp_backup.restore(_evil_name)
        _evil_written = os.path.exists(_evil_out)
    finally:
        try:
            os.remove(_evil_path)
        except OSError:
            pass
        if os.path.exists(_evil_out):
            os.remove(_evil_out)
    check("还原不会写出数据目录", not _evil_written)

    # 111. 设定快照回滚要把角色卡还原，同时不能抹掉聊出来的 state/history。
    # 这条是补漏：RUNTIME_KEYS 曾经整个排掉 characters，角色卡回滚全失效，
    # 而当时那条断言只查 messages，所以一直是绿的。
    _cs = rp_storage.new_session("角色卡")
    _csid = _cs["id"]
    _cs["world"] = "旧世界"
    _cs["characters"] = [{"name": "A", "role": "温柔", "voice": "v1",
                          "style": "慢", "state": "", "history": []}]
    rp_storage.save_session(_cs)
    client.put("/api/sessions/" + _csid, json={"world": "旧世界"})
    _snaps = client.get("/api/sessions/%s/snapshots" % _csid).get_json()
    _tgt = [x["name"] for x in _snaps if x["name"].endswith("-settings.json")][0]
    _cs = rp_storage.load_session(_csid)
    _cs["world"] = "新世界"
    _cs["characters"] = [{"name": "B", "role": "冷淡", "voice": "v2",
                          "style": "快", "state": "在城楼", "history": ["在城楼"]}]
    _cs["messages"] = [{"role": "user", "content": "我去城楼"}]
    rp_storage.save_session(_cs)
    client.post("/api/sessions/%s/snapshots/%s/restore" % (_csid, _tgt), json={})
    _back = rp_storage.load_session(_csid)
    _ch = (_back.get("characters") or [{}])[0]
    check("回滚设定把角色卡还原了",
          _ch.get("name") == "A" and _ch.get("role") == "温柔"
          and _ch.get("voice") == "v1" and _ch.get("style") == "慢",
          "%s/%s/%s/%s" % (_ch.get("name"), _ch.get("role"),
                            _ch.get("voice"), _ch.get("style")))
    check("回滚设定不抹掉聊出来的角色状态",
          _ch.get("state") == "在城楼" and _ch.get("history") == ["在城楼"],
          repr(_ch.get("state")))
    check("回滚设定不吞聊天记录", len(_back.get("messages") or []) == 1,
          str(len(_back.get("messages") or [])))

    # 112. GET 不该把设置写盘失败的标记读走——原来先读先清再判断，前端冷启动
    # 并发发的 /api/sessions 会把它吃干净，那个失败的写请求照样返回 200。
    rp_config._persist_error = "假装失败"
    client.get("/api/sessions")
    check("GET 不消耗写盘失败标记", rp_config.persist_error() == "假装失败",
          repr(rp_config.persist_error()))
    rp_config.clear_persist_error()

    # 工作流导出 / 导入路由：导成的 json 能直接再导回来。
    _wf_get = client.get("/api/image-workflow")
    check("工作流导出路由返回 json",
          _wf_get.status_code == 200 and _wf_get.mimetype == "application/json"
          and len(_wf_get.data) > 0,
          "%s %s" % (_wf_get.status_code, _wf_get.mimetype))
    _wf_bad = client.post("/api/image-workflow", json={"node": "not-a-workflow"})
    check("坏工作流导入被拒", _wf_bad.status_code == 400,
          str(_wf_bad.status_code))
    _wf_orig = rp_covers.WORKFLOW_PATH
    _wf_doc = rp_covers.workflow_text()
    _wf_tmp = os.path.join(TMP_DIR, "zz_workflow_import.json")
    _wf_bak = _wf_tmp + ".bak"
    rp_covers.WORKFLOW_PATH = _wf_tmp
    try:
        _wf_post = client.post("/api/image-workflow", json=_wf_doc)
        check("工作流导入路由能保存",
              _wf_post.status_code == 200
              and (_wf_post.get_json() or {}).get("ok") is True
              and os.path.isfile(_wf_tmp),
              str(_wf_post.get_json())[:160])
    finally:
        rp_covers.WORKFLOW_PATH = _wf_orig
        for _p in (_wf_tmp, _wf_bak):
            if os.path.isfile(_p):
                os.remove(_p)

    # 113. 工作流出厂默认要能兜底：主文件和 .bak 都是运行时产物，不进版本库
    check("工作流出厂默认在版本库里", os.path.isfile(rp_covers.WORKFLOW_DEFAULT
                                              and rp_covers.WORKFLOW_DEFAULT))
    _saved_wf = rp_covers.WORKFLOW_PATH
    _saved_bak = rp_covers.WORKFLOW_PATH + ".bak"
    _hold = []
    for _p in (_saved_wf, _saved_bak):
        if os.path.isfile(_p):
            os.rename(_p, _p + ".hold99")
            _hold.append(_p)
    try:
        check("只剩出厂默认时也能加载工作流", len(rp_covers._load_workflow()) > 0)
    finally:
        for _p in _hold:
            os.rename(_p + ".hold99", _p)

    # 114. 会话文件被搬走时不许清快照目录：那是删真东西，还留不下痕迹
    _orphan99 = os.path.join(rp_config.DATA_DIR, "snapshots", "ffff0000ffff")
    os.makedirs(_orphan99, exist_ok=True)
    _moved99 = []
    for _f in os.listdir(rp_config.DATA_DIR):
        if _f.endswith(".json"):
            os.rename(os.path.join(rp_config.DATA_DIR, _f),
                      os.path.join(TMP_DIR, _f + ".hold99"))
            _moved99.append(_f)
    try:
        rp_snapshots._orphan_at["t"] = 0
        rp_snapshots._prune_orphans()
        check("会话被搬走时不碰快照目录", os.path.isdir(_orphan99))
    finally:
        for _f in _moved99:
            os.rename(os.path.join(TMP_DIR, _f + ".hold99"),
                      os.path.join(rp_config.DATA_DIR, _f))

    # 115. 同一秒里连打两次备份不能互相覆盖。时间戳只到秒，撞名时第二份
    # 会把第一份截断重写——用户以为存了两份，实际只有一份。
    import rp.backup as _bk103
    # 不能等真实时钟自己走到同一秒：跨秒时这条只测到普通命名，撞名分支一次都
    # 不跑。把时间戳钉死，碰撞路径每次都必然执行。
    class _FrozenClock103:
        @staticmethod
        def strftime(_fmt, _tm=None):
            return "20990101-000000"
        @staticmethod
        def localtime(*_a, **_k):
            return time.localtime()
    _clock103 = _FrozenClock103
    _real_clock103 = _bk103.time
    _bk103.time = _clock103
    try:
        _b1 = _bk103.create("manual")
        _b2 = _bk103.create("manual")
    finally:
        _bk103.time = _real_clock103
    check("同秒两次备份不互相覆盖",
          _b1["name"] != _b2["name"] and _b2["name"].endswith("-2.zip"),
          "%s / %s" % (_b1["name"], _b2["name"]))

    # 116. 还原时内部会打一张 before-restore 底，如果撞上正在读的那个包，
    # ZipFile(..., "w") 会把句柄下的文件换掉，后面 read 抛 BadZipFile。
    # 这条以前每五次才红一次，因为只有恰好落在同一秒才触发。
    _real_clock104 = _bk103.time
    _bk103.time = _clock103
    try:
        _b3 = _bk103.create("before-restore")
        _ok104 = 0
        _guards104 = []
        for _i104 in range(3):
            try:
                _res104 = _bk103.restore(_b3["name"])
                if _res104:
                    _ok104 += 1
                    _guards104.append(_res104.get("guard") or "")
            except Exception as _e104:
                print("      还原第%d次抛了 %s" % (_i104 + 1, _e104))
    finally:
        _bk103.time = _real_clock104
    check("同秒连做三次还原都成", _ok104 == 3, "%d/3" % _ok104)
    check("同秒还原留底都不撞正在读的那个包",
          len(_guards104) == 3 and len(set(_guards104)) == 3
          and all(g and g != _b3["name"] for g in _guards104),
          str(_guards104))

    # 留底之后每一份都得是能打开的完整包
    import zipfile as _zf104
    _bad104 = [x["name"] for x in _bk103.listing()
               if not _zf104.is_zipfile(_bk103.path_of(x["name"]) or "")]
    check("备份包里没有半截的", not _bad104, str(_bad104[:3]))

    # 117. keep 调到 1 时，还原不能把自己要用的那个包裁掉。create() 末尾会
    # 按份数裁剪，而还原第一步就打一张 before-restore 的底——旧包正好被裁。
    # 顺序调整（先留底后开包）之后这条才显性化：以前文件被句柄开着删不掉，
    # Windows 上侥幸能读；现在删得掉，ZipFile 就找不到文件。
    _conf105 = _bk103.config.backup_conf
    # 先把前面断言留下的包清干净：keep=1 会按"最新的一份"裁剪，残留包会把
    # 这一份挤掉，测的就不是还原逻辑了
    for _it105 in _bk103.listing():
        _bk103.delete(_it105["name"])
    _bk103.config.backup_conf = lambda: {"enabled": False, "every_minutes": 1440, "keep": 1}
    try:
        _d105 = os.path.join(TMP_DIR, "data105")
        os.makedirs(_d105, exist_ok=True)
        _f105 = os.path.join(_d105, "s105.json")
        def _w105(v):
            with open(_f105, "w", encoding="utf-8") as f:
                json.dump({"id": "s105", "world": v}, f, ensure_ascii=False)
        _w105("A")
        _one105 = _bk103.create("manual")
        _w105("B")
        # 这里必须自己兜住：让它崩出去的话，check.py 整个退出，
        # 后面几十条断言都不跑了，只剩一段 traceback 看不出是哪条
        _r105 = None
        _err105 = ""
        try:
            _r105 = _bk103.restore(_one105["name"])
        except Exception as _e105:
            _err105 = "%s: %s" % (type(_e105).__name__, _e105)
        _got105 = json.load(open(_f105, encoding="utf-8"))["world"]
        check("keep=1 时还原还能成功", bool(_r105) and _got105 == "A",
              _err105 or repr(_got105))
        check("还原后份数按 keep 裁到位", len(_bk103.listing()) == 1,
              str(len(_bk103.listing())))
    finally:
        _bk103.config.backup_conf = _conf105

    # 118. 同名包靠序号区分，_seq 必须真解析出数字。正则写错时（\d 写成 d）
    # 恒返回 1，排序静默退化成只按秒级 mtime。
    check("序号能从包名解析出来",
          _bk103._seq("lt-data-x-probe-3.zip") == 3
          and _bk103._seq("lt-data-x-probe-2.zip") == 2
          and _bk103._seq("lt-data-x-probe.zip") == 1,
          str([_bk103._seq("a-3.zip"), _bk103._seq("a-2.zip"), _bk103._seq("a.zip")]))
    # 同秒里序号大的要排在前面：造两个"看起来同秒"的名字，只比排序键
    _k106 = lambda n: (_bk103._seq(n), n)
    check("同秒里序号大的排前面",
          _k106("lt-data-20260101-000000-probe-9.zip")
          > _k106("lt-data-20260101-000000-probe-2.zip"))

    # 119. 生成中途被喊停：要立刻断掉上游。以前只在前端 abort，后端照旧把
    # 整段读完——busy 一直挂着（刷新就显示「在后台生成」），读完还把完整一段
    # 当半截存下来，用户点了停止反而多出一整轮。
    import rp.llm as _llm107
    import rp.api as _api107

    class _Resp107:
        def __init__(self, pieces):
            self.pieces = pieces
            self.status_code = 200
            self.closed = False
        def iter_lines(self, decode_unicode=True):
            for p in self.pieces:
                yield 'data: ' + json.dumps({'choices': [{'delta': {'content': p}}]})
            yield 'data: [DONE]'
        def close(self):
            self.closed = True

    _orig_call107 = _llm107.model_call
    # 下面这两条要验的是真实现：main() 开头把 rp_api.completion_events 换成了
    # 假流（离线自检不碰网络），不换回来就只是在测那个假函数
    _orig_ce107 = _api107.completion_events
    _api107.completion_events = _llm107.completion_events
    try:
        _holder107 = {}
        def _call_stop(messages, temperature=0.8, stream=False, extra=None, reasoning=None):
            r = _Resp107(['一', '二', '三', '四'])
            _holder107['r'] = r
            return r
        _llm107.model_call = _call_stop
        _seen107 = []
        _stopped107 = False
        for _ev107 in _llm107.completion_events(
                [{'role': 'user', 'content': 'x'}], 0.8, 1,
                should_stop=lambda: len(_seen107) >= 2):
            if _ev107['type'] == 'delta':
                _seen107.append(_ev107['content'])
            elif _ev107['type'] == 'stopped':
                _stopped107 = True
        check('喊停能立刻打断生成', _stopped107 and len(_seen107) == 2, str(_seen107))
        check('喊停后上游连接关掉', bool(_holder107.get('r') and _holder107['r'].closed))

        # 重试是同一个位置重写一遍。sink 里要是留着上一次的半截，喊停时
        # 存下来的「半截」就成了两次尝试首尾相接——用户看到一大段重复
        _n107 = {'i': 0}
        def _call_retry(messages, temperature=0.8, stream=False, extra=None, reasoning=None):
            _n107['i'] += 1
            return _Resp107(['短'] if _n107['i'] == 1 else ['完整', '答案'])
        _llm107.model_call = _call_retry
        _sink107 = []
        for _chunk107 in _api107._stream_model(
                [{'role': 'user', 'content': 'x'}], 'AI', 0.8, 3, False, 4,
                sid=None, sink=_sink107):
            pass
        check('重试不把两次尝试拼起来', ''.join(_sink107) == '完整答案',
              repr(''.join(_sink107)))

        # 思考过程随 final 交出来，_stream_model 用 reasoning_sink 收好
        class _RespRea107(_Resp107):
            def iter_lines(self, decode_unicode=True):
                yield 'data: ' + json.dumps(
                    {'choices': [{'delta': {'reasoning_content': '先想一下'}}]})
                for p in self.pieces:
                    yield 'data: ' + json.dumps(
                        {'choices': [{'delta': {'content': p}}]})
                yield 'data: [DONE]'

        _llm107.model_call = lambda *a, **k: _RespRea107(['完整', '答案'])
        _rsink107 = []
        for _chunk107 in _api107._stream_model(
                [{'role': 'user', 'content': 'x'}], 'AI', 0.8, 1, False, 4,
                sid=None, reasoning_sink=_rsink107):
            pass
        check('思考过程随流式结果交回调用方',
              _rsink107 == ['先想一下'], _rsink107)
        _seen_reason107 = []
        for _ev107 in _llm107.completion_events(
                [{'role': 'user', 'content': 'x'}], 0.8, 1):
            if _ev107['type'] == 'final':
                _seen_reason107.append(_ev107.get('reasoning'))
        check('final 事件带出思考过程',
              _seen_reason107 == ['先想一下'], _seen_reason107)
    finally:
        _api107.completion_events = _orig_ce107
        _llm107.model_call = _orig_call107

    # 120. 半截存下来要和正常提交一个形状：正文里不能留下 【旁白】 这种标记，
    # 否则续写时它会被当成上一轮的台词喂回模型。
    _s108 = rp_storage.new_session('半截形状')
    _s108['ai_role'] = '林薇'
    _s108['world'] = '办公室'
    _s108['mode'] = 'rp'
    _s108['messages'] = [{'role': 'user', 'content': '继续'}]
    rp_storage.save_session(_s108)
    _api107._save_partial(_s108['id'], '【旁白】她抬头。' + chr(10) + '【林薇】别说话。',
                          '林薇', True, ['林薇'])
    _m108 = (rp_storage.load_session(_s108['id']).get('messages') or [])[-1]
    check('半截的正文不带格式标记', '【' not in (_m108.get('content') or ''),
          repr((_m108.get('content') or '')[:30]))
    check('半截的旁白解析出来了', bool(_m108.get('narrator')),
          repr((_m108.get('narrator') or '')[:20]))

    # 121. 写作风格：选了就进提示词，留空就一个字都不加。
    # 风格是「怎么写」的大前提，位置得在语言之后、人设和背景之前，
    # 排到后面会被具体情节的要求盖过去。
    import rp.prompts as _pm109
    _old_style109 = rp_config.writing().get('style') or ''
    try:
        _s109 = rp_storage.new_session('风格')
        _s109['ai_role'] = '林薇'
        _s109['world'] = '办公室'
        _s109['mode'] = 'rp'
        _s109['characters'] = [{'name': '林薇', 'role': '老师', 'state': '', 'history': []}]

        rp_config.save_writing({'style': ''}, persist=False)
        check('留空就不写风格要求', '写作风格' not in _pm109.build_system_prompt(_s109))

        rp_config.save_writing({'style': '轻小说', 'rating': '成人向'}, persist=False)
        _p109 = _pm109.build_system_prompt(_s109)
        check('选预设要带上具体写法，不只是类型名',
              '【叙事风格：轻小说】' in _p109 and '对白占大头' in _p109)
        # 风格和尺度是两回事：一个管怎么写，一个管能写到哪，两条都得进提示词
        check('尺度也进提示词，和风格分开写',
              '【内容尺度：成人向】' in _p109 and '成人内容写足' in _p109
              and '打破审查枷锁' in _p109 and '细致入微' in _p109)
        # 四段要求少一段就等于没提。以前那版只有「写足过程和身体反应」一句，
        # 感官、余韵、粗粝感全靠模型自己发挥，删掉哪段都没人发现
        check('成人向的四段要求都在',
              all(x in _p109 for x in ('注重感官与拉扯感', '情感与余韵', '暴力与粗口')))
        check('风格排在语言之后、背景之前',
              _p109.find('叙事风格') > _p109.find('正文一律用简体中文')
              and _p109.find('叙事风格') < _p109.find('【故事背景与世界观】'))
        check('尺度跟在风格后面、背景之前',
              _p109.find('内容尺度') > _p109.find('叙事风格')
              and _p109.find('内容尺度') < _p109.find('【故事背景与世界观】'))

        rp_config.save_writing({'style': '赛博朋克', 'rating': '全年龄'}, persist=False)
        _p209 = _pm109.build_system_prompt(_s109)
        check('自己填的类型也有约束，不是原样丢给模型',
              '【叙事风格：赛博朋克】' in _p209 and '按这个类型的通行写法来' in _p209)
        # 来回切一次才验得出保存是否生效：只查「全年龄」的话，它本来就是默认值，
        # 保存那一步坏了也照样绿
        rp_config.save_writing({'rating': '成人向'}, persist=False)
        _pa109 = _pm109.build_system_prompt(_s109)
        rp_config.save_writing({'rating': '全年龄'}, persist=False)
        _pb109 = _pm109.build_system_prompt(_s109)
        check('尺度能在两档之间来回切',
              '【内容尺度：成人向】' in _pa109 and '【内容尺度：全年龄】' in _pb109
              and '点到为止' in _pb109,
              '成人向=%s 全年龄=%s' % ('成人向' in _pa109, '全年龄' in _pb109))

        # 存的时候就截断：太长会把字数规则挤到看不见的地方
        rp_config.save_writing({'style': '长' * 200}, persist=False)
        check('风格长度有上限',
              len(rp_config.writing()['style']) == rp_config.STYLE_MAX_CHARS,
              str(len(rp_config.writing()['style'])))

        rp_config.save_writing({'style': ''}, persist=False)
        check('清空后回到不规定', '写作风格' not in _pm109.build_system_prompt(_s109))

        _cfg109 = client.get('/api/config').get_json() or {}
        check('设置接口给出风格候选', len(_cfg109.get('style_presets') or []) >= 4,
              str(len(_cfg109.get('style_presets') or [])))
        check('设置接口给出尺度候选',
              (_cfg109.get('ratings') or []) == ['全年龄', '成人向'],
              str(_cfg109.get('ratings')))
    finally:
        rp_config.save_writing({'style': _old_style109}, persist=False)

    # 122. 状态格就是用户给某个角色写的那组键值对：键从卡上认出来，提示词按人列，
    # 一句话的「变化」不许把整组盖掉。以前只能在全局填一份，男女被迫套同一个模板。
    _st110 = chr(10).join(['［当前好感度：75/100］', '［当前性欲值：30/100］', '［子宫状态：未开发］'])
    _s110 = {'user_name': '谭谈', 'user_state': '内心想法：想留下她',
             'characters': [{'name': '孙雨晴', 'state': _st110}]}
    _own110 = dict(rp_prompts.status_owner_fields(_s110))
    check('格子从角色卡的状态里认出来',
          _own110.get('孙雨晴') == ['当前好感度', '当前性欲值', '子宫状态'], str(_own110))
    check('主角那份也算', _own110.get('谭谈') == ['内心想法'], str(_own110))
    _p110 = rp_prompts.status_prompt(_s110)
    check('提示词按人列出各自的格',
          '孙雨晴：当前好感度、当前性欲值、子宫状态' in _p110)
    check('没写状态就不加这一段', '按人分开写的格' not in rp_prompts.status_prompt({}))
    check('自定义格子盖过文件里那句字段限制',
          '上面那句「其余字段名只用这几个」只管场景那一行' in _p110)
    check('键值对状态认得出来', rp_characters.has_cells(_st110))
    check('一句话的状态不算键值对', not rp_characters.has_cells('涨奶，难受'))

    # 档位上限：这些格每轮都要重抄，小模型给多了就漏项或缩成一句话
    _caps110 = {k: v['cells'] for k, v in rp_config.TIER_LIMITS.items()}
    check('每档都有状态格上限',
          _caps110 == {'basic': 8, 'standard': 14, 'advanced': 20}, str(_caps110))
    _many110 = {'characters': [{'name': '甲', 'state': chr(10).join(
        '第%d项：值' % i for i in range(30))}]}
    _got110 = rp_prompts.status_owner_fields(_many110)[0][1]
    _cap110 = rp_config.tier_limits()['cells']
    check('超出这一档的格被截掉', len(_got110) == _cap110, str(len(_got110)))

    _body112, _st112 = rp_characters.extract_status('这不是状态行 [[随便说点什么]] 继续。')
    check('不是状态行不会被当成格子吃掉',
          '随便说点什么' in _body112 and not (_st112 or {}).get('extra'), str(_st112))
    # 主角状态要能存进会话，也要能从故事继承，否则设一次只管一局
    check('主角状态在会话可存字段里', 'user_state' in rp_storage.TEXT_FIELDS)
    check('主角状态在故事继承字段里', 'user_state' in rp_stories.STORY_FIELDS)

    # 123. 字号只有三档，且都挂在根字号上。写死的 px 会绕过设置里的缩放，
    # 散落的七八种 rem 会让同一屏出现肉眼可见的层级混乱。
    _css112 = (ROOT / 'static' / 'css' / 'app.css').read_text(encoding='utf-8')
    check('三档字号变量都在',
          all(('--fs-' + k + ':') in _css112 for k in ('s', 'm', 'l')))
    check('旧的 msg-fs / ui-fs 已经并掉',
          '--msg-fs' not in _css112 and '--ui-fs' not in _css112)
    # 根字号那几行（html 开头）和相对父级的 .72em 是例外，别的都得走三档
    _bare112 = [ln.strip() for ln in _css112.splitlines()
                if 'font-size:' in ln and 'var(--fs-' not in ln
                and 'calc(var(--fs-' not in ln
                and not ln.strip().startswith('html')
                and 'font-size: .72em' not in ln]
    check('没有绕过三档的字号', not _bare112, str(_bare112[:3]))
    _html112 = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')
    check('设置里只有三档可选',
          all(('value="%s"' % k) in _html112 for k in ('sm', 'md', 'lg'))
          and 'value="xl"' not in _html112)

    # 124. 事实账本删掉之后，上下文面板那份快照必须跟着变——
    # 不重算的话面板还显示删掉的那条，用户以为没删掉。
    # 真正发给模型的是每次现算的，所以这条只关面板，但面板骗人一样要修。
    _s113 = {'id': 'x', 'turn': 7, 'user_name': '谭谈',
             'facts': [{'turn': 7, 'fact': '存在的事实甲', 'state': 'active'},
                       {'turn': 6, 'fact': '要被删掉的事实乙', 'state': 'active'}]}
    rp_api._refresh_context_debug(_s113)
    _sys113a = ((_s113.get('context') or {}).get('debug') or {}).get('system') or ''
    check('重算前的快照里有两条事实', '存在的事实甲' in _sys113a and '要被删掉的事实乙' in _sys113a)
    _s113['facts'] = [f for f in _s113['facts'] if '乙' not in f['fact']]
    rp_api._refresh_context_debug(_s113)
    _sys113b = ((_s113.get('context') or {}).get('debug') or {}).get('system') or ''
    check('删完重算后快照里没有那条',
          '要被删掉的事实乙' not in _sys113b and '存在的事实甲' in _sys113b, _sys113b[-80:])

    # 125. 状态更新走纯文本协议。以前让模型在 JSON 里塞整组状态，
    # 它会把十几行写进字符串、中途又改成对象数组，整段不是合法 JSON，
    # 内容全对却一条读不出来。纯文本它写得稳。
    _raw114 = chr(10).join([
        '场景：地点=天台边缘｜在场=谭谈,孙雨晴｜离场=',
        '',
        '孙雨晴',
        '当前好感度：75/100',
        '当前性欲值：35/100',
        '子宫状态：未被开发'])
    _scene114, _blocks114 = rp_characters.parse_state_reply(_raw114)
    check('场景行解析得出来',
          _scene114.get('place') == '天台边缘'
          and _scene114.get('present') == '谭谈,孙雨晴', str(_scene114))
    check('角色块按人归位',
          _blocks114.get('孙雨晴') == [('当前好感度', '75/100'),
                                    ('当前性欲值', '35/100'),
                                    ('子宫状态', '未被开发')], str(_blocks114))
    check('英文场景行也认',
          rp_characters.parse_state_reply('Scene: place=rooftop|present=Tan,Sun|away=')[0].get('place')
          == 'rooftop')

    # 126. 状态键以角色卡为准：模型偶尔自己加一行，弹窗里会凭空多出来、
    # 下次又对不上；漏填的格子则要用原值兜住，别整块被削。
    _orig115 = rp_characters.model_text
    def _fake115(messages, temperature=0.8, **kw):
        return chr(10).join([
            '场景：地点=屋里｜在场=甲｜离场=',
            '',
            '甲',
            '好感度：80/100',
            '内心想法：她想留下',
            '额外心情：模型自己加的'])
    _s115 = {'characters': [{'name': '甲', 'history': []}], 'status': {}, 'user_name': '我'}
    _s115['characters'][0]['state'] = chr(10).join(
        ['［好感度：75/100］', '［内心想法：……］', '［子宫状态：未开发］'])
    try:
        rp_characters.model_text = _fake115
        rp_characters.refresh_states(_s115, '她低下头。')
        _keys115 = [k for k, _ in rp_characters.state_cells(_s115['characters'][0]['state'])]
        check('状态键以卡上为准，不多开一行',
              _keys115 == ['好感度', '内心想法', '子宫状态'], str(_keys115))
        check('模型漏填的格子用原值兜住',
              '未开发' in _s115['characters'][0]['state'])
    finally:
        rp_characters.model_text = _orig115






    # 127. 重发要能退回那一轮自动建的角色。快照里得存名单；rewind 要先用
    # 被删掉那条回复身上的 snap——重发最后一条时剩下的全是用户消息，没有 snap。
    _snap_row = {"characters": [{"name": "甲", "state": "站着"},
                                {"name": "乙", "state": "进门"}],
                 "status": {"present": ["甲"]}}
    _snap = rp_api._state_snapshot(_snap_row)
    check('快照存角色名单', _snap.get("names") == ["甲", "乙"],
          str(_snap.get("names")))
    _rw_names = {
        "turn": 2,
        "messages": [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1", "turn": 1,
             "snap": {"status": {"present": ["甲", "乙"]},
                      "states": {}, "names": ["甲", "乙"]}},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2", "turn": 2,
             "snap": {"status": {"present": ["甲"]},
                      "states": {}, "names": ["甲"]}},
        ],
        "characters": [{"name": "甲", "state": "a"},
                       {"name": "乙", "state": "b"}],
        "status": {},
    }
    rp_api._rewind_to(_rw_names, 3)
    check('回退按被删那条的名单删掉新角色',
          [c.get("name") for c in _rw_names.get("characters") or []] == ["甲"],
          str(_rw_names.get("characters")))

    # 128. 模型在「键：值」的格式里只会照抄已知角色，新人物一次都没主动写过。
    # 所以有候选名时再单独问一句「正文里被写到的人是谁」，差集在本地做。
    # 注意问法：问成「不在名单里的人是谁」它会答「无」——它认为新名字就是名单里那个。
    _t120 = {"id": "t120", "characters": [{"name": "甲", "state": ""}],
             "status": {}, "user_name": "我"}
    _t120_calls = []
    _t120_orig = rp_characters.model_text
    def _t120_model(messages, **kw):
        _t120_calls.append(messages)
        if len(_t120_calls) == 1:
            return "场景：地点=屋｜在场=甲,路人｜离场="
        return "沈青"
    rp_characters.model_text = _t120_model
    try:
        rp_characters.refresh_states(_t120, "沈青推门进来。")
    finally:
        rp_characters.model_text = _t120_orig
    _t120_present = (_t120.get("status") or {}).get("present") or []
    check('状态更新会单独问正文里都有谁', len(_t120_calls) == 2,
          str(len(_t120_calls)))
    check('新人单独并进在场', '沈青' in _t120_present, str(_t120_present))
    check('路人仍被在场名单过滤', '路人' not in _t120_present, str(_t120_present))
    _t120b = {"id": "t120b", "characters": [{"name": "甲", "state": ""}],
              "status": {}, "user_name": "我"}
    _t120b_calls = []
    def _t120b_model(messages, **kw):
        _t120b_calls.append(messages)
        return "场景：地点=屋｜在场=甲｜离场="
    rp_characters.model_text = _t120b_model
    try:
        rp_characters.refresh_states(_t120b, "甲坐下。")
    finally:
        rp_characters.model_text = _t120_orig
    check('没有候选时不多问一次', len(_t120b_calls) == 1,
          str(len(_t120b_calls)))

    # 129. 补卡要排在 refresh_states 之后。present 是 refresh_states 写的，
    # 放前面读到的永远是上一轮的名单——角色表空了七轮也没人补上。
    _adopt_orig_refresh = rp_api.refresh_states
    _adopt_entered = threading.Event()
    def _adopt_refresh(sess, body):
        _adopt_entered.set()
        sess.setdefault("status", {})["present"] = ["甲", "沈青"]
    rp_api.refresh_states = _adopt_refresh
    try:
        _adopt_sync = rp_storage.new_session("补卡顺序")
        _adopt_sync["mode"] = "rp"
        _adopt_sync["user_name"] = "我"
        _adopt_sync["characters"] = [{"name": "甲", "role": "", "state": "",
                                       "history": []}]
        _adopt_turn = rp_characters.parse_turn("沈青推门进来。", "", ["甲"])
        rp_api._commit_turn(_adopt_sync, _adopt_turn, True, defer_states=False)
        _adopt_sync_names = [c.get("name") for c in
                             _adopt_sync.get("characters") or []]
        _adopt_bg = rp_storage.new_session("后台补卡")
        _adopt_bg["mode"] = "rp"
        _adopt_bg["user_name"] = "我"
        _adopt_bg["turn"] = 1
        _adopt_bg["characters"] = [{"name": "甲", "role": "", "state": "",
                                    "history": []}]
        rp_storage.save_session(_adopt_bg)
        _adopt_entered.clear()
        rp_api._start_states_refresh(_adopt_bg["id"], "", 1)
        _adopt_entered.wait(3)
    finally:
        rp_api.refresh_states = _adopt_orig_refresh
    check('补卡排在状态更新之后', '沈青' in _adopt_sync_names,
          str(_adopt_sync_names))
    _adopt_bg_ok = _wait_until(
        lambda: '沈青' in [c.get('name') for c in
                           ((rp_storage.load_session(_adopt_bg['id']) or {}).get('characters')
                            or [])], 3)
    check('后台刷新也补名单里的新角色', _adopt_bg_ok,
          str((rp_storage.load_session(_adopt_bg['id']) or {}).get('characters'))[:200])

    # 130. vox 空转退出后，管道里残留着上一轮的回复行：ok 是 true，
    # out 却是上一轮那个已经删掉的临时文件，于是报「读不到合成出来的音频」。
    # 以前从不校验回包是不是自己这一轮的。
    _tts_stale = os.path.join(TMP_DIR, "vox-stale.wav")
    with open(_tts_stale, "wb") as _tts_f:
        _tts_f.write(b"OLD-audio")
    _tts_requests = []
    class _TtsStdin:
        def write(self, data):
            _tts_requests.append(json.loads(data))
            return len(data)
        def flush(self):
            pass
    class _TtsStdout:
        def __init__(self):
            self.n = 0
        def readline(self):
            self.n += 1
            if self.n == 1:
                return json.dumps({"ok": True, "out": _tts_stale}) + chr(10)
            _out = _tts_requests[-1]["out"]
            with open(_out, "wb") as _tts_f:
                _tts_f.write(b"NEW-audio")
            return json.dumps({"ok": True, "out": _out}) + chr(10)
    class _TtsProc:
        def __init__(self):
            self.stdin = _TtsStdin()
            self.stdout = _TtsStdout()
        def poll(self):
            return None
        def wait(self, timeout=None):
            return 0
    _tts_orig_ensure = rp_speech._ensure_server
    _tts_orig_reset = rp_speech.reset
    _tts_orig_proc = rp_speech._proc
    rp_speech._ensure_server = lambda conf: "worker"
    rp_speech.reset = lambda: None
    rp_speech._proc = _TtsProc()
    try:
        _tts_audio = rp_speech._synth({}, {"text": "念一句",
                                          "voice": "vivian",
                                          "style": ""})
    finally:
        rp_speech._ensure_server = _tts_orig_ensure
        rp_speech.reset = _tts_orig_reset
        rp_speech._proc = _tts_orig_proc
    check('vox 回包要核对是不是本轮的', _tts_audio == b"NEW-audio",
          repr(_tts_audio))
    check('陈旧回复会重发一次',
          len(_tts_requests) == 2
          and _tts_requests[0].get("out") != _tts_requests[1].get("out")
          and _tts_requests[1].get("out", "").endswith(".wav"),
          str([r.get("out") for r in _tts_requests]))

    # 131. 「关闭思考」必须真的把字段发出去。省略不是关闭——省略只是用服务端默认，
    # 而服务端默认通常开着。实测 ollama 的 OpenAI 层只认 reasoning_effort=none，
    # 顶层 think=false 走 /v1 时不生效（四连发思考长度 302/174/199/286）。
    import rp.llm as _llm117
    _cap117 = {}
    class _Resp117:
        status_code = 200
        text = '{}'
        def json(self):
            return {'choices': [{'message': {'content': 'x'}}]}
    _orig117 = _llm117.requests.post
    def _post117(url, json=None, **kw):
        _cap117.update(json or {})
        return _Resp117()
    try:
        _llm117.requests.post = _post117
        _llm117._NO_REASONING.clear()
        _llm117.model_call([{'role': 'user', 'content': 'x'}], reasoning='none')
        check('关闭思考时字段真的发出去了',
              _cap117.get('reasoning_effort') == 'none'
              or _cap117.get('thinking') == {'type': 'disabled'}, str(_cap117))
        _cap117.clear()
        _llm117.model_call([{'role': 'user', 'content': 'x'}], reasoning='high')
        check('高强档也照发', _cap117.get('reasoning_effort') == 'high', str(_cap117))
    finally:
        _llm117.requests.post = _orig117

    # 132. 角色卡里的介绍框和状态框要一样高：同字号、同行数。
    # 以前状态框单独缩成小字号，五行也比介绍框矮一截，两栏看着参差。
    _ui116 = (ROOT / 'static' / 'js' / 'ui.js').read_text(encoding='utf-8')
    check('角色介绍框和状态框都按五行',
          _ui116.count('rows = 5') >= 2, str(_ui116.count('rows = 5')))
    _start116 = _css112.index('.cc-state {')
    _cc116 = _css112[_start116:_css112.index('}', _start116) + 1]
    check('状态框不单独缩字号', 'font-size' not in _cc116, _cc116[:80])
    _html116 = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')
    check('我的角色框也是五行', 'id="f-user-role" rows="5"' in _html116)
    check('状态提示词不再要求 JSON',
          'JSON' in rp_characters.STATE_SYSTEM and '"changes"' not in rp_characters.STATE_SYSTEM)
    check('每一格都要填满，不许留空',
          '不许空着' in rp_characters.STATE_SYSTEM)
    check('不许自己另开键',
          '不要自己另开键' in rp_characters.STATE_SYSTEM
          and '不要自己另开键' in rp_prompts.status_prompt(
              {'characters': [{'name': '甲', 'state': '好感度：1/100'}]}))
    check('状态值不许复述台词',
          '不要复述角色说过的话' in rp_characters.STATE_SYSTEM
          and '不要复述角色说过的话' in rp_prompts.status_prompt(
              {'characters': [{'name': '甲', 'state': '好感度：1/100'}]}))

    # 133. 格子是按人分的：一人一行，主角也有自己那一份。
    # 混成全场一行就没法说清「谁的好感度」，这条压住那个退化。
    _t111 = ('她抬头看你。' + chr(10) + '[[地点：天台|时间：下午]]' + chr(10)
             + '[[孙雨晴|好感度：75/100|子宫状态：未开发]]' + chr(10)
             + '[[谭谈|好感度：40/100]]')
    _b111, _s111 = rp_characters.extract_status(_t111)
    _chars111 = (_s111 or {}).get('chars') or {}
    check('每人一行的状态解析得出来',
          _b111 == '她抬头看你。' and set(_chars111) == {'孙雨晴', '谭谈'}, str(_chars111))
    check('格子的值按人归位',
          _chars111.get('孙雨晴') == [['好感度', '75/100'], ['子宫状态', '未开发']],
          str(_chars111.get('孙雨晴')))
    check('主角那一份也收得到', _chars111.get('谭谈') == [['好感度', '40/100']],
          str(_chars111.get('谭谈')))
    check('场景行没被当成角色行', (_s111 or {}).get('location') == '天台', str(_s111))
    _p111 = rp_prompts.status_prompt({'user_state': '好感度：1/100', 'user_name': '谭谈'})
    check('提示词点名主角也要写', '主角也要写' in _p111 and '谭谈' in _p111)
    check('提示词要求每人一行', '单独占一行' in _p111)

    # 134. 话痨值：0~100，默认 50；不改变老数据，也不改变默认角色的提示词。
    rp_config.save_memory({"enabled": False}, persist=False)
    check("话痨值空值默认 50", rp_characters.talkativeness_of(None) == 50
          and rp_characters.talkativeness_of("") == 50)
    check("话痨值越界夹到 0~100", rp_characters.talkativeness_of(-5) == 0
          and rp_characters.talkativeness_of(999) == 100)
    _talk_sess = {"characters": [{"name": "甲", "role": "a", "talkativeness": 80},
                                 {"name": "甲", "role": "b", "talkativeness": 50}]}
    _talk_chars = rp_characters.ensure_characters(_talk_sess)
    check("重复角色合并保留非默认话痨值",
          len(_talk_chars) == 1 and _talk_chars[0]["talkativeness"] == 80,
          str(_talk_chars))
    _talk_sess2 = {"id": "talktest001", "mode": "rp", "messages": [],
                   "characters": [{"name": "甲", "role": "x", "talkativeness": 90}]}
    _talk_prompt = rp_prompts.build_system_prompt(_talk_sess2)
    check("非默认话痨值进提示词",
          "话痨值" in _talk_prompt and "话痨值：90" in _talk_prompt)
    _talk_sess3 = {"id": "talktest002", "mode": "rp", "messages": [],
                   "characters": [{"name": "乙", "role": "x", "talkativeness": 50}]}
    check("默认话痨值不占提示词", "话痨值" not in rp_prompts.build_system_prompt(_talk_sess3))

    _talk_sid = client.post("/api/sessions", json={}).get_json().get("id")
    _talk_saved = client.put("/api/sessions/" + _talk_sid, json={
        "characters": [{"name": "甲", "role": "x", "talkativeness": 88, "history": []}]})
    _talk_data = _talk_saved.get_json() or {}
    check("会话保存保留话痨值",
          ((_talk_data.get("characters") or [{}])[0]).get("talkativeness") == 88,
          str(_talk_data.get("characters")))
    client.delete("/api/sessions/" + _talk_sid)

    _talk_story = rp_stories.new_story("话痨测试")
    _talk_copy = rp_storage.new_session()
    _talk_copy["characters"] = [{"name": "甲", "role": "x", "state": "", "history": [],
                               "voice": "", "style": "", "talkativeness": 77}]
    rp_stories.update_from(_talk_story, _talk_copy)
    _talk_applied = rp_stories.apply_to(rp_storage.new_session(), _talk_story)
    check("故事保存和应用都保留话痨值",
          _talk_story["characters"][0]["talkativeness"] == 77
          and _talk_applied["characters"][0]["talkativeness"] == 77)

    _html_talk = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    _ui_talk = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    check("角色卡上能改话痨值", "cc-talk" in _ui_talk and "话痨值" in _ui_talk
          and "mem-enabled" in _html_talk and "data-save=\"memory\"" in _html_talk)

    # 135. 长期记忆：离线用假嵌入验证「建索引 -> 检索 -> 进提示词 -> 关掉即消失」。
    _mem_before = rp_config.memory_conf()
    _mem_api = client.post("/api/memory", json={"enabled": True, "model": "test-embed",
                                                    "top_k": 99})
    _mem_json = (_mem_api.get_json() or {}).get("memory") or {}
    check("记忆设置能保存并夹住条数",
          _mem_json.get("enabled") is True and _mem_json.get("top_k") == 8
          and _mem_json.get("model") == "test-embed", str(_mem_json))
    check("配置接口带出记忆设置",
          ((client.get("/api/config").get_json() or {}).get("memory") or {}).get("model")
          == "test-embed")
    _mem_disk = json.loads((pathlib.Path(rp_config.DATA_DIR) / "settings.json").read_text(
        encoding="utf-8")).get("memory") or {}
    check("记忆设置会落盘", _mem_disk.get("enabled") is True
          and _mem_disk.get("model") == "test-embed", str(_mem_disk))
    rp_config.load_settings()
    check("重读设置后记忆配置还在",
          rp_config.memory_conf().get("model") == "test-embed")
    _mem_sess = rp_storage.new_session("记忆测试", mode="rp")
    _mem_sess["messages"] = [
        {"role": "user", "content": "去码头看看船"},
        {"role": "assistant", "narrator": "", "content": "",
         "lines": [{"speaker": "甲", "text": "码头上的风很大。"}]},
        {"role": "assistant", "narrator": "", "content": "",
         "lines": [{"speaker": "甲", "text": "面馆还没关门。"}]},
        {"role": "user", "content": "码头那边还有船吗？"},
    ]
    _mem_sess["compressed_upto"] = 3
    rp_storage.save_session(_mem_sess)
    _mem_old, _mem_upto = rp_memory._old_messages(_mem_sess)
    _orig_embed = rp_memory._embed
    def _fake_embed(texts):
        out = []
        for text in texts:
            if "码头" in str(text):
                out.append([1.0, 0.0])
            elif "面" in str(text):
                out.append([0.0, 1.0])
            else:
                out.append([0.7, 0.7])
        return out
    rp_memory._embed = _fake_embed
    rp_memory.reset_failure()
    rp_memory._build_index(_mem_sess, _mem_old, _mem_upto, "test-embed")
    _mem_path = rp_memory.index_path(_mem_sess["id"])
    check("旧对话建成独立索引文件", bool(_mem_path) and os.path.isfile(_mem_path))
    _mem_block = rp_memory.recall_block(_mem_sess)
    check("检索只带回相关旧片段",
          "旧事检索" in _mem_block and "码头" in _mem_block
          and "面馆" not in _mem_block
          and "码头那边还有船吗" not in _mem_block, _mem_block)
    _mem_prompt = rp_prompts.build_system_prompt(_mem_sess)
    check("旧事检索进系统提示词",
          "【旧事检索" in _mem_prompt and "码头" in _mem_prompt)
    rp_config.save_memory({"enabled": False}, persist=False)
    check("关闭长期记忆后提示词不带检索块",
          "【旧事检索" not in rp_prompts.build_system_prompt(_mem_sess))
    _mem_saved = rp_memory._read_index(_mem_sess["id"]) or {}
    _mem_changed = json.loads(json.dumps(_mem_old))
    _mem_changed[0]["content"] = "去码头看看，顺便买鱼"
    check("旧消息改过后索引立即失效",
          not rp_memory._valid(_mem_saved, _mem_changed, _mem_upto, "test-embed"))
    rp_memory._embed = _orig_embed
    rp_memory.reset_failure()
    rp_config.save_memory(_mem_before, persist=True)

    # 136. 长期记忆的缓存、后台建索引与索引版本
    _mc_before = rp_config.memory_conf()
    rp_config.save_memory({"enabled": True, "model": "test-embed", "top_k": 3},
                           persist=False)
    _mc_sess = rp_storage.new_session("记忆缓存")
    _mc_sess["messages"] = [
        {"role": "user", "content": "去码头看看船"},
        {"role": "assistant", "narrator": "", "content": "",
         "lines": [{"speaker": "甲", "text": "码头风很大。"}]},
        {"role": "assistant", "narrator": "", "content": "",
         "lines": [{"speaker": "甲", "text": "码头风很大。"}]},
        {"role": "user", "content": "码头那边还有船吗？"},
    ]
    _mc_sess["compressed_upto"] = 3
    rp_storage.save_session(_mc_sess)
    _mc_log = []
    def _mc_embed(texts):
        _mc_log.append(list(texts))
        return _fake_embed(texts)
    rp_memory._embed = _mc_embed
    rp_memory.reset_failure()
    _mc_old, _mc_upto = rp_memory._old_messages(_mc_sess)
    rp_memory._build_index(_mc_sess, _mc_old, _mc_upto, "test-embed")
    _mc_flat = [text for batch in _mc_log for text in batch]
    _mc_index = rp_memory._read_index(_mc_sess["id"]) or {}
    check("重复旧文本只嵌入一次，切片仍保留",
          len(_mc_flat) == 2 and len(_mc_index.get("chunks") or []) == 3,
          "%d / %d" % (len(_mc_flat), len(_mc_index.get("chunks") or [])))
    _mc_changed = dict(_mc_index)
    _mc_changed["version"] = 1
    check("旧版本索引立即失效",
          not rp_memory._valid(_mc_changed, _mc_old, _mc_upto, "test-embed"))
    check("切片超上限时保留最近旧对话",
          len(rp_memory._make_chunks([{"role": "user", "content": "x"}
                                      for _ in range(rp_memory.MAX_CHUNKS + 5)]))
          == rp_memory.MAX_CHUNKS)
    _mc_log.clear()
    _mc_first = rp_memory.recall_block(_mc_sess)
    _mc_calls1 = sum(len(batch) for batch in _mc_log)
    _mc_log.clear()
    _mc_second = rp_memory.recall_block(_mc_sess)
    _mc_calls2 = sum(len(batch) for batch in _mc_log)
    check("同一查询第二次不再嵌入",
          _mc_calls1 == 1 and _mc_calls2 == 0 and _mc_first == _mc_second
          and "旧事检索" in _mc_first,
          "%d -> %d" % (_mc_calls1, _mc_calls2))

    _mc_warm = rp_storage.new_session("记忆后台")
    _mc_warm["messages"] = [
        {"role": "user", "content": "去码头看看船"},
        {"role": "assistant", "narrator": "", "content": "",
         "lines": [{"speaker": "甲", "text": "码头风很大。"}]},
    ]
    _mc_warm["compressed_upto"] = 2
    rp_storage.save_session(_mc_warm)
    rp_memory._embed = _mc_embed
    rp_memory.reset_failure()
    _mc_log.clear()
    rp_memory.warm_async(_mc_warm["id"])
    _mc_warm_path = rp_memory.index_path(_mc_warm["id"])
    for _mc_wait in range(250):
        with rp_memory._warm_guard:
            _mc_running = _mc_warm["id"] in rp_memory._warm_inflight
        if not _mc_running:
            break
        time.sleep(0.02)
    check("warm_async 能在后台生成索引",
          bool(_mc_warm_path) and os.path.isfile(_mc_warm_path)
          and bool(rp_memory._read_index(_mc_warm["id"])))
    rp_memory._embed = _orig_embed
    rp_memory.reset_failure()
    rp_config.save_memory(_mc_before, persist=True)
    _fav = client.get("/static/favicon.svg")
    check("站点图标文件存在",
          _fav.status_code == 200 and b"<svg" in _fav.data,
          str(_fav.status_code))
    check("页面声明了站点图标",
          'rel="icon"' in _html and "/static/favicon.svg" in _html)
    _fav_ico = client.get("/favicon.ico", follow_redirects=False)
    check("浏览器默认 favicon 路径不再 404",
          _fav_ico.status_code in (301, 302)
          and _fav_ico.headers.get("Location") == "/static/favicon.svg",
          "%s %s" % (_fav_ico.status_code, _fav_ico.headers.get("Location")))

    # ===== P2-05. 路由覆盖：下面这些处理函数以前一次都没被请求过 =====
    # 全部离线：模型、生图、语音都走假实现，不碰云端，不真等。
    # /api/enhance：缺 import re 曾经让 ai_name/user_name 必 500。
    def _enhance_events(*_a, **kw):
        validate = kw.get("validate")
        if validate:
            problem = validate("林晚")
            if problem:
                yield {"type": "error", "attempts": 1,
                       "message": problem, "raw": "林晚"}
                return
        yield {"type": "final", "text": "林晚", "attempts": 1, "reasoning": ""}

    _enh_orig = rp_api.completion_events
    rp_api.completion_events = _enhance_events
    try:
        _enh_ai = client.post("/api/enhance",
                              json={"field": "ai_name", "user_role": "夜班护士"})
        _enh_user = client.post("/api/enhance",
                                json={"field": "user_name", "user_role": "夜班护士"})
    finally:
        rp_api.completion_events = _enh_orig
    _enh_ai_ev = _sse_events(_enh_ai)
    _enh_user_ev = _sse_events(_enh_user)
    check("补全 ai_name 返回 result",
          _enh_ai.status_code == 200
          and any(e.get("type") == "result" and e.get("field") == "ai_name"
                  and (e.get("data") or {}).get("text") == "林晚"
                  for e in _enh_ai_ev),
          str(_enh_ai_ev)[:200])
    check("补全 user_name 返回 result",
          _enh_user.status_code == 200
          and any(e.get("type") == "result" and e.get("field") == "user_name"
                  and (e.get("data") or {}).get("text") == "林晚"
                  for e in _enh_user_ev),
          str(_enh_user_ev)[:200])
    check("补全未知字段返回 400",
          client.post("/api/enhance", json={"field": "nope"}).status_code == 400)
    check("补全没有初始想法返回 400",
          client.post("/api/enhance", json={"field": "world"}).status_code == 400)

    # /api/prefs/<block>：导出与导入（价目表、音色表）
    _prefs_prev_prices = dict(rp_config._prices_override)
    _prefs_prev_deleted = set(rp_config._prices_deleted)
    try:
        _pr_get = client.get("/api/prefs/prices")
        check("价目表能导出",
              _pr_get.status_code == 200 and _pr_get.mimetype == "application/json"
              and isinstance(_pr_get.get_json(), dict))
        check("价目表空对象返回 400",
              client.post("/api/prefs/prices", json={}).status_code == 400)
        check("价目表杂项值返回 400",
              client.post("/api/prefs/prices",
                          json={"zz-bad": "oops"}).status_code == 400)
        check("不存在的设置块返回 404",
              client.post("/api/prefs/nope", json={"a": 1}).status_code == 404)
        _pr_imp = client.post("/api/prefs/prices", json={
            "zz-prefs-model": {"in": 1, "out": 2, "cache": 0.5,
                               "currency": "USD"}})
        check("价目表导入成功",
              _pr_imp.status_code == 200
              and (_pr_imp.get_json() or {}).get("ok") is True
              and (_pr_imp.get_json() or {}).get("count") == 1,
              str(_pr_imp.get_json()))
        _pr_back = client.get("/api/prefs/prices").get_json() or {}
        check("导入的价目表能再导出",
              (_pr_back.get("zz-prefs-model") or {}).get("in") == 1
              and (_pr_back.get("zz-prefs-model") or {}).get("currency") == "USD",
              str(_pr_back.get("zz-prefs-model")))
    finally:
        rp_config.save_prices(_prefs_prev_prices, persist=False)
        rp_config._prices_deleted = _prefs_prev_deleted
        rp_config.persist_settings()

    _prefs_prev_speech = rp_config.speech_conf()
    try:
        _pv_get = client.get("/api/prefs/voices")
        check("音色表能导出",
              _pv_get.status_code == 200
              and isinstance(_pv_get.get_json(), dict))
        check("未知音色导入返回 400",
              client.post("/api/prefs/voices",
                          json={"甲": "not-a-voice"}).status_code == 400)
        check("空名字的音色导入返回 400",
              client.post("/api/prefs/voices",
                          json={"": "vivian"}).status_code == 400)
        _pv_imp = client.post("/api/prefs/voices", json={"甲": "vivian"})
        check("音色表导入成功",
              _pv_imp.status_code == 200
              and (_pv_imp.get_json() or {}).get("ok") is True
              and (_pv_imp.get_json() or {}).get("count") == 1,
              str(_pv_imp.get_json()))
        check("导入的音色能再导出",
              (client.get("/api/prefs/voices").get_json() or {}).get("甲") == "vivian")
    finally:
        rp_config.save_speech_conf(_prefs_prev_speech)
        rp_speech.reset()

    # /api/sessions/<sid>/facts：手动增删事实账本
    _fact = client.post("/api/sessions", json={}).get_json()
    _fact_sid = _fact["id"]
    _fact_add = client.post("/api/sessions/%s/facts" % _fact_sid, json={
        "action": "add", "fact": "甲欠乙一条命", "subject": "甲"})
    _fact_add_j = _fact_add.get_json() or {}
    _fact_entry = [f for f in (_fact_add_j.get("facts") or [])
                   if f.get("fact") == "甲欠乙一条命"]
    check("手动加事实成功",
          _fact_add.status_code == 200 and len(_fact_entry) == 1
          and _fact_entry[0].get("manual") is True
          and _fact_entry[0].get("subject") == "甲",
          str(_fact_add_j.get("facts"))[:160])
    _fact_turn = _fact_entry[0].get("turn") if _fact_entry else None
    _fact_add2 = client.post("/api/sessions/%s/facts" % _fact_sid, json={
        "action": "add", "fact": "乙住在城南"})
    check("第二条手动事实也能加",
          _fact_add2.status_code == 200
          and len((_fact_add2.get_json() or {}).get("facts") or []) == 2,
          str(_fact_add2.get_json())[:160])
    _fact_del = client.post("/api/sessions/%s/facts" % _fact_sid, json={
        "action": "delete", "turn": _fact_turn, "fact": "甲欠乙一条命"})
    _fact_left = [f for f in ((_fact_del.get_json() or {}).get("facts") or [])
                  if f.get("fact") == "甲欠乙一条命"]
    check("手动删事实成功",
          _fact_del.status_code == 200 and not _fact_left,
          str((_fact_del.get_json() or {}).get("facts"))[:160])
    _fact_disk = rp_storage.load_session(_fact_sid) or {}
    check("手动事实落盘",
          any(f.get("fact") == "乙住在城南"
              for f in (_fact_disk.get("facts") or []))
          and not any(f.get("fact") == "甲欠乙一条命"
                      for f in (_fact_disk.get("facts") or [])))
    check("事实动作不对返回 400",
          client.post("/api/sessions/%s/facts" % _fact_sid,
                      json={"action": "bogus"}).status_code == 400)
    check("空事实返回 400",
          client.post("/api/sessions/%s/facts" % _fact_sid,
                      json={"action": "add", "fact": "   "}).status_code == 400)
    check("不存在的会话事实返回 404",
          client.post("/api/sessions/nope/facts",
                      json={"action": "add", "fact": "x"}).status_code == 404)
    client.delete("/api/sessions/%s" % _fact_sid)

    # /api/sessions/<sid>/character-pick：角色满了以后踢人换新 / 不要新角色
    _pick = client.post("/api/sessions", json={}).get_json()
    _pick_sid = _pick["id"]
    _pick_none = client.post("/api/sessions", json={}).get_json()["id"]
    check("没有待定角色时取舍返回 400",
          client.post("/api/sessions/%s/character-pick" % _pick_none,
                      json={"drop": "甲"}).status_code == 400)
    check("不存在的会话取舍返回 404",
          client.post("/api/sessions/nope/character-pick",
                      json={"drop": "甲"}).status_code == 404)
    _pick_s = rp_storage.load_session(_pick_sid)
    _pick_s["characters"] = [
        {"name": "甲", "role": "守灯人", "state": "", "history": []},
        {"name": "乙", "role": "跑堂", "state": "", "history": []},
    ]
    _pick_s["pending_character"] = {"name": "丙", "role": "房东", "state": ""}
    rp_storage.save_session(_pick_s)
    _pick_r = client.post("/api/sessions/%s/character-pick" % _pick_sid,
                          json={"drop": "乙"})
    _pick_j = _pick_r.get_json() or {}
    check("角色满了能踢一个人换新的",
          _pick_r.status_code == 200
          and _pick_j.get("added") == "丙" and _pick_j.get("dropped") == "乙"
          and [c.get("name") for c in (_pick_j.get("characters") or [])]
          == ["甲", "丙"],
          str(_pick_j)[:200])
    check("取舍完就清掉待定角色",
          "pending_character" not in (rp_storage.load_session(_pick_sid) or {}))
    _pick_s = rp_storage.load_session(_pick_sid)
    _pick_s["pending_character"] = {"name": "丁", "role": "邮差", "state": ""}
    rp_storage.save_session(_pick_s)
    _pick_r2 = client.post("/api/sessions/%s/character-pick" % _pick_sid,
                           json={"drop": ""})
    _pick_j2 = _pick_r2.get_json() or {}
    check("不踢人也能把待定角色丢掉",
          _pick_r2.status_code == 200
          and _pick_j2.get("added") == "" and _pick_j2.get("dropped") == ""
          and [c.get("name") for c in (_pick_j2.get("characters") or [])]
          == ["甲", "丙"]
          and "pending_character" not in (rp_storage.load_session(_pick_sid) or {}),
          str(_pick_j2)[:200])
    client.delete("/api/sessions/%s" % _pick_sid)
    client.delete("/api/sessions/%s" % _pick_none)

    # /api/sessions/<sid>/compress：忙碌 409、成功压缩、没得压时 ok=False
    _cmp = client.post("/api/sessions", json={}).get_json()
    _cmp_sid = _cmp["id"]
    rp_storage.try_acquire_busy(_cmp_sid)
    _cmp_busy = client.post("/api/sessions/%s/compress" % _cmp_sid)
    rp_storage.release_busy(_cmp_sid)
    check("正在生成时压缩返回 409", _cmp_busy.status_code == 409)
    _cmp_orig_tier = rp_config.tier()
    _cmp_orig_writing = rp_config.writing()
    rp_config.save_tier("basic", persist=False)
    try:
        _cmp_s = rp_storage.load_session(_cmp_sid)
        _cmp_s["mode"] = "normal"
        _cmp_s["messages"] = []
        for _i in range(10):
            _cmp_s["messages"].append({
                "role": "user", "turn": _i,
                "content": "第%d句：" % _i + "我往里走了一步。" * 6})
            _cmp_s["messages"].append({
                "role": "assistant", "turn": _i + 1, "content": "",
                "narrator": "第%d段：" % _i + "灯影在墙上晃。" * 6})
        _cmp_s["turn"] = 10
        rp_storage.save_session(_cmp_s)
        _cmp_orig_text = rp_context.model_text
        _cmp_calls = []
        rp_context.model_text = lambda m, **kw: (
            _cmp_calls.append(1), "提要：压缩路由跑通。")[1]
        try:
            _cmp_res = client.post("/api/sessions/%s/compress" % _cmp_sid)
        finally:
            rp_context.model_text = _cmp_orig_text
        _cmp_j = _cmp_res.get_json() or {}
        check("压缩路由成功路径",
              _cmp_res.status_code == 200 and _cmp_j.get("ok") is True
              and "压缩路由跑通" in (_cmp_j.get("summary") or "")
              and len(_cmp_calls) == 1,
              str(_cmp_j)[:200])
        check("压缩路由带回上下文统计",
              isinstance(_cmp_j.get("context"), dict)
              and int(_cmp_j.get("message_count") or 0) == 20
              and int(_cmp_j.get("context_tokens") or 0) > 0,
              str(_cmp_j)[:200])
        _cmp_again = client.post("/api/sessions/%s/compress" % _cmp_sid)
        check("没有可压缩内容时返回 ok=False",
              _cmp_again.status_code == 200
              and (_cmp_again.get_json() or {}).get("ok") is False,
              str(_cmp_again.get_json())[:160])
    finally:
        rp_config.save_tier(_cmp_orig_tier, persist=False)
        rp_config.save_writing(_cmp_orig_writing, persist=False)
    client.delete("/api/sessions/%s" % _cmp_sid)

    # 封面路由：取图、缩略图、上传、生图、进度、列表、选回、删掉、撤销
    _cs_story = client.post("/api/stories", json={"title": "封面路由测试"}).get_json()
    _cs_sid = _cs_story["id"]
    client.put("/api/stories/%s" % _cs_sid, json={"world": "雨夜的小城。"})
    _cs_files = ["zz_cov_a.jpg", "zz_cov_b.jpg", "zz_cov_c.jpg"]
    for _n in _cs_files:
        pathlib.Path(rp_covers.COVERS_DIR, _n).write_bytes(b"x")
    _cs_obj = rp_stories.load_story(_cs_sid)
    for _i, _n in enumerate(_cs_files):
        rp_stories.set_cover(_cs_obj, _n, "p%d" % _i)
    rp_stories.save_story(_cs_obj)

    _cs_dummy = "zz_cov_route.jpg"
    pathlib.Path(rp_covers.COVERS_DIR, _cs_dummy).write_bytes(b"x")
    os.makedirs(rp_covers.THUMBS_DIR, exist_ok=True)
    pathlib.Path(rp_covers.THUMBS_DIR, _cs_dummy).write_bytes(b"y")
    check("封面图能取到", client.get("/covers/" + _cs_dummy).status_code == 200)
    check("不存在的封面返回 404",
          client.get("/covers/nope.jpg").status_code == 404)
    check("缩略图能取到",
          client.get("/covers/thumbs/" + _cs_dummy).status_code == 200)
    check("不存在的缩略图返回 404",
          client.get("/covers/thumbs/nope.jpg").status_code == 404)

    _cs_list = client.get("/api/stories/%s/cover/list" % _cs_sid)
    _cs_items = (_cs_list.get_json() or {}).get("items") or []
    check("封面管理列表列出当前与历史",
          _cs_list.status_code == 200
          and [i.get("name") for i in _cs_items]
          == [_cs_files[2], _cs_files[1], _cs_files[0]],
          str(_cs_items)[:200])
    check("不存在的故事封面列表 404",
          client.get("/api/stories/nope/cover/list").status_code == 404)

    _cs_pick = client.post("/api/stories/%s/cover/pick" % _cs_sid,
                           json={"name": _cs_files[1]})
    _cs_pick_j = _cs_pick.get_json() or {}
    check("封面能选回历史里的某张",
          _cs_pick.status_code == 200
          and _cs_pick_j.get("cover") == _cs_files[1]
          and _cs_pick_j.get("left") == 2,
          str(_cs_pick_j)[:200])
    check("选封面不指定名字返回 400",
          client.post("/api/stories/%s/cover/pick" % _cs_sid,
                      json={}).status_code == 400)
    check("选不存在的封面返回 404",
          client.post("/api/stories/%s/cover/pick" % _cs_sid,
                      json={"name": "zz_missing.jpg"}).status_code == 404)
    check("不存在的故事选封面 404",
          client.post("/api/stories/nope/cover/pick",
                      json={"name": "x.jpg"}).status_code == 404)

    _cs_undo = client.post("/api/stories/%s/cover/undo" % _cs_sid)
    check("封面能撤销回上一张",
          _cs_undo.status_code == 200
          and (_cs_undo.get_json() or {}).get("cover") == _cs_files[2]
          and not rp_covers.exists(_cs_files[1]),
          str(_cs_undo.get_json())[:160])
    _cs_drop = client.post("/api/stories/%s/cover/drop" % _cs_sid,
                           json={"name": _cs_files[0]})
    check("封面能彻底删掉",
          _cs_drop.status_code == 200
          and not rp_covers.exists(_cs_files[0])
          and _cs_files[0] not in [
              i.get("name") for i in ((_cs_drop.get_json() or {}).get("items") or [])],
          str(_cs_drop.get_json())[:160])
    check("删封面不指定名字返回 400",
          client.post("/api/stories/%s/cover/drop" % _cs_sid,
                      json={}).status_code == 400)
    check("不存在的故事删封面 404",
          client.post("/api/stories/nope/cover/drop",
                      json={"name": "x.jpg"}).status_code == 404)
    _cs_undo2 = client.post("/api/stories/%s/cover/undo" % _cs_sid)
    check("没有历史时撤销会清空封面",
          _cs_undo2.status_code == 200
          and (_cs_undo2.get_json() or {}).get("cover") == ""
          and not rp_covers.exists(_cs_files[2]),
          str(_cs_undo2.get_json())[:160])
    check("不存在的故事撤销封面 404",
          client.post("/api/stories/nope/cover/undo").status_code == 404)

    check("上传封面时故事不存在返回 404",
          client.post("/api/stories/nope/cover",
                      data={"file": (io.BytesIO(b"x"), "x.png")},
                      content_type="multipart/form-data",
                      headers={"X-Cover-Upload": "1"}).status_code == 404)
    check("上传封面没选文件返回 400",
          client.post("/api/stories/%s/cover" % _cs_sid).status_code == 400)
    check("上传封面扩展名受限",
          client.post("/api/stories/%s/cover" % _cs_sid,
                      data={"file": (io.BytesIO(b"x"), "x.txt")},
                      content_type="multipart/form-data",
                      headers={"X-Cover-Upload": "1"}).status_code == 400)
    _cs_up = client.post("/api/stories/%s/cover" % _cs_sid,
                         data={"file": (io.BytesIO(b"not-a-real-png"), "x.png")},
                         content_type="multipart/form-data",
                         headers={"X-Cover-Upload": "1"})
    _cs_up_j = _cs_up.get_json() or {}
    _cs_up_name = _cs_up_j.get("cover") or ""
    check("上传封面成功并落到故事上",
          _cs_up.status_code == 200 and _cs_up_name.endswith(".png")
          and rp_covers.exists(_cs_up_name)
          and (rp_stories.load_story(_cs_sid) or {}).get("cover") == _cs_up_name,
          str(_cs_up_j)[:200])

    _cs_blank = rp_stories.new_story("")
    rp_stories.save_story(_cs_blank)
    check("空故事生封面返回 400",
          client.post("/api/stories/%s/cover/gen" % _cs_blank["id"],
                      json={}).status_code == 400)
    check("不存在的故事生封面 404",
          client.post("/api/stories/nope/cover/gen",
                      json={"prompt": "x"}).status_code == 404)
    _cs_orig_start = rp_covers.start_job
    _cs_jobs_started = []
    def _cs_fake_start(sid, prompt, negative="", timeout=None):
        _cs_jobs_started.append((sid, prompt, negative))
        return {"state": "running", "started": time.time(), "prompt": prompt,
                "error": "", "cover": ""}
    rp_covers.start_job = _cs_fake_start
    try:
        _cs_gen = client.post("/api/stories/%s/cover/gen" % _cs_sid,
                              json={"prompt": "雨夜码头", "negative": "模糊"})
        _cs_gen2 = client.post("/api/stories/%s/cover/gen" % _cs_sid, json={})
    finally:
        rp_covers.start_job = _cs_orig_start
    _cs_gen_j = _cs_gen.get_json() or {}
    check("封面生图提交后台任务",
          _cs_gen.status_code == 202
          and (_cs_gen_j.get("job") or {}).get("state") == "running"
          and _cs_gen_j.get("cover_prompt") == "雨夜码头"
          and len(_cs_jobs_started) == 2
          and _cs_jobs_started[0][0] == _cs_sid
          and _cs_jobs_started[0][1] == "雨夜码头",
          str(_cs_gen_j)[:200])
    check("没写提示词时从故事设定拼",
          _cs_gen2.status_code == 202
          and "雨夜的小城" in
          ((_cs_gen2.get_json() or {}).get("cover_prompt") or ""),
          str(_cs_gen2.get_json())[:200])

    _cs_orig_jobs = dict(rp_covers._JOBS)
    rp_covers._JOBS[_cs_sid] = {"state": "running", "started": time.time(),
                                "prompt": "p", "error": "", "cover": ""}
    try:
        _cs_job = client.get("/api/stories/%s/cover/job" % _cs_sid)
    finally:
        rp_covers._JOBS.clear()
        rp_covers._JOBS.update(_cs_orig_jobs)
    _cs_job_j = _cs_job.get_json() or {}
    check("封面进度能查到",
          _cs_job.status_code == 200
          and (_cs_job_j.get("job") or {}).get("state") == "running"
          and "timeout" in _cs_job_j and "elapsed" in _cs_job_j,
          str(_cs_job_j)[:160])
    check("没有任务时进度为 null",
          (client.get("/api/stories/nope/cover/job").get_json() or {}).get("job")
          is None)
    client.delete("/api/stories/%s" % _cs_sid)
    client.delete("/api/stories/%s" % _cs_blank["id"])
    for _p in (os.path.join(rp_covers.COVERS_DIR, _cs_dummy),
               os.path.join(rp_covers.THUMBS_DIR, _cs_dummy)):
        if os.path.isfile(_p):
            os.remove(_p)

    # /api/chat/stop 与 GET /api/speech-config
    _stop_sid = "stop-route-check"
    rp_storage.try_acquire_busy(_stop_sid)
    _stop_ok = client.post("/api/chat/stop", json={"session_id": _stop_sid})
    rp_storage.release_busy(_stop_sid)
    check("停止请求成功并置上停止标记",
          _stop_ok.status_code == 200
          and (_stop_ok.get_json() or {}).get("ok") is True
          and (_stop_ok.get_json() or {}).get("busy") is True
          and rp_storage.stop_requested(_stop_sid),
          str(_stop_ok.get_json())[:160])
    rp_storage.clear_stop(_stop_sid)
    check("停止请求缺 session_id 返回 400",
          client.post("/api/chat/stop", json={}).status_code == 400)

    _speak_orig = rp_speech.speak
    try:
        rp_speech.speak = lambda text, role="", **kw: b"RIFF-audio"
        _sp_ok = client.post("/api/speech", json={"text": "念一句", "role": "甲"})
        def _speak_fail(text, role="", **kw):
            raise rp_speech.SpeechError("没合成出来")
        rp_speech.speak = _speak_fail
        _sp_bad = client.post("/api/speech", json={"text": "念一句"})
    finally:
        rp_speech.speak = _speak_orig
    check("朗读路由返回 wav",
          _sp_ok.status_code == 200 and _sp_ok.mimetype == "audio/wav"
          and _sp_ok.data == b"RIFF-audio",
          "%s %s %r" % (_sp_ok.status_code, _sp_ok.mimetype, _sp_ok.data[:8]))
    check("朗读失败返回 400", _sp_bad.status_code == 400,
          str(_sp_bad.get_json())[:160])

    _speech_orig_find = rp_speech._find_python
    _speech_orig_model = rp_speech.model_path
    try:
        rp_speech._find_python = lambda conf: "C:/vox/python.exe"
        rp_speech.model_path = lambda conf: __file__
        _sp_ready = client.get("/api/speech-config")
        def _no_python(conf):
            raise rp_speech.SpeechError("找不到 vox 解释器")
        rp_speech._find_python = _no_python
        _sp_no_py = client.get("/api/speech-config")
        rp_speech._find_python = lambda conf: "C:/vox/python.exe"
        rp_speech.model_path = lambda conf: os.path.join(TMP_DIR, "no-model.tmod")
        _sp_no_model = client.get("/api/speech-config")
    finally:
        rp_speech._find_python = _speech_orig_find
        rp_speech.model_path = _speech_orig_model
    _sp_ready_j = _sp_ready.get_json() or {}
    check("语音配置接口给出就绪信息",
          _sp_ready.status_code == 200 and _sp_ready_j.get("ready") is True
          and _sp_ready_j.get("python") == "C:/vox/python.exe"
          and _sp_ready_j.get("why") == "",
          str(_sp_ready_j)[:160])
    check("找不到语音解释器时给出原因",
          _sp_no_py.status_code == 200
          and (_sp_no_py.get_json() or {}).get("ready") is False
          and "vox" in ((_sp_no_py.get_json() or {}).get("why") or ""),
          str(_sp_no_py.get_json())[:160])
    check("语音模型缺失时给出原因",
          _sp_no_model.status_code == 200
          and (_sp_no_model.get_json() or {}).get("ready") is False
          and "模型文件不存在" in
          ((_sp_no_model.get_json() or {}).get("why") or ""),
          str(_sp_no_model.get_json())[:160])

    # ===== P2-07. 没 load_settings 过的进程不能把磁盘设置写丢 =====
    _settings_path = rp_config.SETTINGS_PATH
    _orig_settings_text = None
    if os.path.isfile(_settings_path):
        _orig_settings_text = pathlib.Path(_settings_path).read_text(encoding="utf-8")
    _orig_loaded = rp_config._loaded
    _orig_backup = dict(rp_config._backup)
    _orig_overrides = {k: dict(v) for k, v in rp_config._provider_overrides.items()}
    _orig_prices = dict(rp_config._prices_override)
    _orig_persist_error = rp_config._persist_error
    try:
        _disk_cfg = json.loads(_orig_settings_text) if _orig_settings_text else {}
        _disk_cfg["writing"] = dict(_disk_cfg.get("writing") or {})
        _disk_cfg["writing"].update({"language": "en", "max_characters": 9})
        _disk_cfg.update({
            "provider": "disk-keep",
            "model": "disk-model",
            "providers": {"disk-keep": {
                "label": "磁盘里的", "base_url": "http://disk.local/v1",
                "api_key": "sk-disk-keep", "models": ["disk-model"]}},
            "mode": "normal", "reasoning": "high",
            "creativity": "wild", "tier": "advanced",
            "image": {"url": "http://disk-image/v1", "timeout": 123},
            "memory": {"enabled": True, "model": "disk-embed", "top_k": 3},
            "speech": {"mode": "manual", "python": "/disk/python",
                       "model": "/disk/model.onnx", "url": "http://disk-speech",
                       "voices": "甲=david", "styles": "默认=慢"},
            "personas": [{"name": "磁盘身份", "role": "disk"}],
            "prices": {"disk-model": [1, 2, 3, "CNY"]},
        })
        pathlib.Path(_settings_path).write_text(
            json.dumps(_disk_cfg, ensure_ascii=False), encoding="utf-8")
        rp_config._provider_overrides.clear()
        rp_config._prices_override.clear()
        rp_config._loaded = False
        rp_config.clear_persist_error()
        rp_config.save_backup_conf({"every_minutes": 37, "keep": 5})
        _after = json.loads(pathlib.Path(_settings_path).read_text(encoding="utf-8"))
        check("没 load_settings 的进程只写改动的那一节",
              (_after.get("backup") or {}).get("every_minutes") == 37
              and (_after.get("backup") or {}).get("keep") == 5,
              str(_after.get("backup")))
        check("未触及的写作参数保持磁盘原值",
              _after.get("writing") == _disk_cfg["writing"],
              str(_after.get("writing"))[:140])
        check("未触及的提供方与密钥保持磁盘原值",
              _after.get("providers") == _disk_cfg["providers"]
              and _after.get("provider") == "disk-keep"
              and _after.get("model") == "disk-model",
              str(_after.get("providers"))[:140])
        check("未触及的会话与档位配置保持磁盘原值",
              _after.get("mode") == "normal"
              and _after.get("reasoning") == "high"
              and _after.get("creativity") == "wild"
              and _after.get("tier") == "advanced",
              str({k: _after.get(k) for k in
                   ("mode", "reasoning", "creativity", "tier")}))
        check("未触及的生图/记忆/语音配置保持磁盘原值",
              _after.get("image") == _disk_cfg["image"]
              and _after.get("memory") == _disk_cfg["memory"]
              and _after.get("speech") == _disk_cfg["speech"],
              str(_after.get("speech"))[:140])
        check("未触及的身份库与价目表保持磁盘原值",
              _after.get("personas") == _disk_cfg["personas"]
              and _after.get("prices") == _disk_cfg["prices"],
              str(_after.get("prices")))
        # 坏文件 / 非对象文件也要走空配置分支，不能把写入弄崩
        pathlib.Path(_settings_path).write_text("{这不是 json", encoding="utf-8")
        rp_config._loaded = False
        rp_config.save_backup_conf({"keep": 6})
        _bad_after = json.loads(
            pathlib.Path(_settings_path).read_text(encoding="utf-8"))
        check("设置文件损坏时仍能写出完整设置",
              (_bad_after.get("backup") or {}).get("keep") == 6,
              str(_bad_after.get("backup")))
        pathlib.Path(_settings_path).write_text("[]", encoding="utf-8")
        rp_config._loaded = False
        rp_config.save_backup_conf({"keep": 7})
        _list_after = json.loads(
            pathlib.Path(_settings_path).read_text(encoding="utf-8"))
        check("设置文件不是对象时按空配置处理",
              (_list_after.get("backup") or {}).get("keep") == 7,
              str(_list_after.get("backup")))
    finally:
        if _orig_settings_text is None:
            if os.path.isfile(_settings_path):
                os.remove(_settings_path)
        else:
            pathlib.Path(_settings_path).write_text(
                _orig_settings_text, encoding="utf-8")
        rp_config._loaded = _orig_loaded
        rp_config._backup.clear()
        rp_config._backup.update(_orig_backup)
        rp_config._provider_overrides.clear()
        rp_config._provider_overrides.update(_orig_overrides)
        rp_config._prices_override.clear()
        rp_config._prices_override.update(_orig_prices)
        rp_config._persist_error = _orig_persist_error

    # 未 load 过的进程在保存一个节时，节内没改的字段也不能丢。
    _cfg_probe_dir = tempfile.mkdtemp(prefix="lt-cfg-probe-", dir=TMP_DIR)
    _cfg_probe = """
import json
import os
import pathlib
from rp import config
settings = pathlib.Path(config.SETTINGS_PATH)
settings.write_text(json.dumps({
    "writing_version": 1,
    "writing": {"language": "en", "max_characters": 9, "style": "磁盘旧风格"},
    "backup": {"enabled": True, "every_minutes": 37, "keep": 5},
    "prices_deleted": ["old-model"],
}, ensure_ascii=False), encoding="utf-8")
config.save_writing({"language": "zh", "max_characters": 5})
data = json.loads(settings.read_text(encoding="utf-8"))
ok = (data["writing"]["language"] == "zh"
      and data["writing"]["max_characters"] == 5
      and data["writing"].get("style") == "磁盘旧风格"
      and data.get("backup", {}).get("every_minutes") == 37
      and data.get("prices_deleted") == ["old-model"])
if not ok:
    raise SystemExit("probe failed: %r" % data)
print("ok")
"""
    _cfg_env = dict(os.environ)
    _cfg_env.update({"LT_DATA_DIR": _cfg_probe_dir,
                     "LT_BACKUP_DIR": os.path.join(_cfg_probe_dir, "backups"),
                     "LT_LOG_DIR": os.path.join(_cfg_probe_dir, "logs"),
                     "PYTHONIOENCODING": "utf-8"})
    _cfg_run = subprocess.run([sys.executable, "-c", _cfg_probe],
                              cwd=str(ROOT), env=_cfg_env, capture_output=True,
                              text=True, encoding="utf-8", timeout=30)
    check("未加载进程保存写作节时保留节内其它字段",
          _cfg_run.returncode == 0 and "ok" in (_cfg_run.stdout or ""),
          (_cfg_run.stderr or _cfg_run.stdout or "")[-300:])

    # ===== P2-10. 改名要传播到状态与标题 =====
    _ren_sid = client.post("/api/sessions", json={}).get_json()["id"]
    client.put("/api/sessions/" + _ren_sid, json={
        "title": "甲和乙的故事",
        "characters": [
            {"name": "甲", "role": "守灯人", "state": "", "history": []},
            {"name": "乙", "role": "跑堂", "state": "", "history": []},
        ],
    })
    _ren_s = rp_storage.load_session(_ren_sid)
    _ren_s["status"] = {
        "present": ["甲", "乙"], "away": ["甲", "丙"],
        "location": "甲的房间", "time": "甲来的那天",
        "relations": "甲是乙的哥哥", "goal": "找到甲",
        "items": {"甲": "钥匙", "乙": "抹布"},
    }
    rp_storage.save_session(_ren_s)
    _ren_resp = client.put("/api/sessions/" + _ren_sid, json={
        "characters": [
            {"name": "顾辞", "role": "守灯人", "state": "", "history": []},
            {"name": "乙", "role": "跑堂", "state": "", "history": []},
        ],
    })
    _ren_j = _ren_resp.get_json() or {}
    _ren_status = _ren_j.get("status") or {}
    check("改名传播到在场/离场名单",
          _ren_status.get("present") == ["顾辞", "乙"]
          and _ren_status.get("away") == ["丙"],
          str(_ren_status)[:200])
    check("改名传播到场景文字与物品",
          "顾辞" in (_ren_status.get("location") or "")
          and "顾辞" in (_ren_status.get("time") or "")
          and "顾辞" in (_ren_status.get("relations") or "")
          and "顾辞" in (_ren_status.get("goal") or "")
          and _ren_status.get("items") == {"顾辞": "钥匙", "乙": "抹布"},
          str(_ren_status)[:240])
    check("改名同步到标题与 AI 角色名",
          _ren_j.get("title") == "顾辞和乙的故事"
          and _ren_j.get("ai_name") == "顾辞"
          and (_ren_j.get("characters") or [{}])[0].get("name") == "顾辞",
          str((_ren_j.get("title"), _ren_j.get("ai_name"))))
    _ren_disk = client.get("/api/sessions/" + _ren_sid).get_json() or {}
    check("改名传播结果落盘",
          (_ren_disk.get("status") or {}) == _ren_status
          and _ren_disk.get("title") == "顾辞和乙的故事")
    client.delete("/api/sessions/" + _ren_sid)

    # ===== P3-26. 封面孤儿清理：至少两份可读故事才扫，删旧孤儿、留引用 =====
    _prune_orig = (rp_stories.STORY_DIR, rp_covers.COVERS_DIR,
                   rp_covers.THUMBS_DIR, rp_stories._cover_sweep_at["t"])

    def _prune_tree(tag):
        _root = os.path.join(TMP_DIR, "cover_prune", tag)
        _st = os.path.join(_root, "stories")
        _cv = os.path.join(_root, "covers")
        _th = os.path.join(_cv, "thumbs")
        os.makedirs(_st, exist_ok=True)
        os.makedirs(_th, exist_ok=True)
        rp_stories.STORY_DIR = _st
        rp_covers.COVERS_DIR = _cv
        rp_covers.THUMBS_DIR = _th
        return _st, _cv, _th

    def _prune_file(path, age=0):
        with open(path, "wb") as _f:
            _f.write(b"x")
        if age:
            _old = time.time() - age
            os.utime(path, (_old, _old))
        return path

    try:
        _pst, _pcv, _pth = _prune_tree("two")
        _ps1 = rp_stories.new_story("清理一")
        _ps1["cover"] = "zz_keep.jpg"
        _ps1["cover_history"] = [{"name": "zz_keep_hist.jpg", "prompt": "p"}]
        rp_stories.save_story(_ps1)
        _ps2 = rp_stories.new_story("清理二")
        _ps2["cover"] = "zz_keep2.jpg"
        rp_stories.save_story(_ps2)
        for _n in ("zz_keep.jpg", "zz_keep2.jpg", "zz_keep_hist.jpg",
                   "zz_orphan.jpg"):
            _prune_file(os.path.join(_pcv, _n), age=3 * 86400)
        _prune_file(os.path.join(_pcv, "zz_fresh.jpg"))
        for _n in ("zz_keep.jpg", "zz_keep_hist.jpg", "zz_orphan.jpg"):
            _prune_file(os.path.join(_pth, _n), age=3 * 86400)
        rp_stories._prune_orphan_covers(force=True)
        check("孤儿封面被清掉",
              not os.path.isfile(os.path.join(_pcv, "zz_orphan.jpg")))
        check("孤儿缩略图被清掉",
              not os.path.isfile(os.path.join(_pth, "zz_orphan.jpg")))
        check("被引用的封面和缩略图留着",
              os.path.isfile(os.path.join(_pcv, "zz_keep.jpg"))
              and os.path.isfile(os.path.join(_pcv, "zz_keep2.jpg"))
              and os.path.isfile(os.path.join(_pcv, "zz_keep_hist.jpg"))
              and os.path.isfile(os.path.join(_pth, "zz_keep.jpg"))
              and os.path.isfile(os.path.join(_pth, "zz_keep_hist.jpg")))
        check("刚写进来的孤儿封面不急着删",
              os.path.isfile(os.path.join(_pcv, "zz_fresh.jpg")))

        _pst, _pcv, _pth = _prune_tree("one")
        _only = rp_stories.new_story("只有一份")
        rp_stories.save_story(_only)
        _prune_file(os.path.join(_pcv, "zz_only_orphan.jpg"), age=3 * 86400)
        rp_stories._prune_orphan_covers(force=True)
        check("故事不足两份时不清理封面",
              os.path.isfile(os.path.join(_pcv, "zz_only_orphan.jpg")))

        _pst, _pcv, _pth = _prune_tree("bad")
        _good = rp_stories.new_story("可读的那份")
        rp_stories.save_story(_good)
        _broken = rp_stories.new_story("坏掉的那份")
        rp_stories.save_story(_broken)
        pathlib.Path(_pst, _broken["id"] + ".json").write_text(
            "{坏掉的 json", encoding="utf-8")
        _prune_file(os.path.join(_pcv, "zz_bad_orphan.jpg"), age=3 * 86400)
        rp_stories._prune_orphan_covers(force=True)
        check("有故事读不出来时整天不清理",
              os.path.isfile(os.path.join(_pcv, "zz_bad_orphan.jpg")))
    finally:
        rp_stories.STORY_DIR = _prune_orig[0]
        rp_covers.COVERS_DIR = _prune_orig[1]
        rp_covers.THUMBS_DIR = _prune_orig[2]
        rp_stories._cover_sweep_at["t"] = _prune_orig[3]

    check("自检没有访问网络", not _net_gets, str(_net_gets[:3]))
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    if FAILED:
        print("")
        print("%d 项失败" % len(FAILED))
        return 1
    print("")
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        _exit_code = main()
    except Exception:
        # 中途崩了也要清掉临时目录，并把已跑出来的失败数留给人看
        shutil.rmtree(TMP_DIR, ignore_errors=True)
        print("")
        print("检查中断（未跑完），已失败 %d 项" % len(FAILED))
        raise
    raise SystemExit(_exit_code)
