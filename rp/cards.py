# -*- coding: utf-8 -*-
"""角色卡导入：把 SillyTavern / TavernAI 的 V1、V2、V3 卡转成故事草稿。

只做格式转换，不读写文件、不依赖 Flask。坏输入统一抛 CardError，
由路由层转成 400 和中文提示。
"""
import base64
import json
import os
import struct
import zlib

from .characters import LORE_MAX
from .stories import PLACEHOLDER

PNG_SIG = b"\x89PNG\r\n\x1a\n"
CARD_KEYWORDS = ("chara", "ccv3")
MAX_CARD_TEXT = 8 * 1024 * 1024   # 解压上限：上传限 2 MB，给 4 倍余量挡解压炸弹

# 统一结构里的文本字段（只用于解析）
TEXT_KEYS = ("name", "description", "personality", "scenario", "first_mes",
             "mes_example", "system_prompt", "post_history_instructions",
             "creator_notes")
# 会真正写进故事的文本字段；备选开场白 / 示例对话 / 作者备注不导入，不算有效内容
CONTENT_KEYS = ("name", "description", "personality", "scenario", "first_mes",
                "system_prompt", "post_history_instructions")


class CardError(ValueError):
    """角色卡解析失败，消息可以直接给用户看。"""


def _where(filename):
    """错误信息前缀：带上文件名，方便用户对上自己传的那张。"""
    name = os.path.basename(str(filename or "").strip())
    return "角色卡「%s」：" % name[:80] if name else ""


def _text(value):
    """只认字符串；卡里的数字、对象、null 都当没写。"""
    return value if isinstance(value, str) else ""


def _keys_text(value):
    """世界书的 keys：标准是字符串数组，也顺手收一行逗号分隔的。"""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = [v for v in value if isinstance(v, str)]
    else:
        return ""
    parts = []
    for item in items:
        parts.extend(item.replace("，", ",").split(","))
    return ",".join(p.strip() for p in parts if p.strip())


def _order(value):
    """insertion_order 原样读出来；越界的统一在 _fit_orders 里收进 -99..99。"""
    try:
        return int(value if value is not None else 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _fit_orders(lore):
    """把世界书条目的 order 收进 -99..99，保留相对大小。

    SillyTavern 的 insertion_order 常见到 100 / 200 / 300，逐条夹到 99 会把它们
    压成同一个值。全在范围内时一个数都不动；有越界值时越界的按大小占到边界
    两端，范围内的值尽量留在原值，只有跟两端抢位置时才挪。LORE_MAX 是 40，
    -99..99 这 199 个位置够用。
    """
    values = sorted({entry["order"] for entry in lore})
    if not values or (values[0] >= -99 and values[-1] <= 99):
        return
    lows = [v for v in values if v < -99]
    mids = [v for v in values if -99 <= v <= 99]
    highs = [v for v in values if v > 99]
    fitted = {v: -99 + i for i, v in enumerate(lows)}
    fitted.update({v: 99 - len(highs) + 1 + i for i, v in enumerate(highs)})
    for i, v in enumerate(mids):
        fitted[v] = max(v, -99 + len(lows) + i)
    upper = 99 - len(highs)
    for i in range(len(mids) - 1, -1, -1):
        nxt = fitted[mids[i + 1]] if i + 1 < len(mids) else upper + 1
        fitted[mids[i]] = min(fitted[mids[i]], upper - len(mids) + 1 + i, nxt - 1)
    for entry in lore:
        entry["order"] = fitted[entry["order"]]


def _unzip(data, label, where, limit):
    """解 PNG 文本块里的 zlib 流，顺带挡住解压炸弹；limit 是剩余累计预算。"""
    try:
        stream = zlib.decompressobj()
        out = stream.decompress(data, limit + 1)
        if len(out) > limit:
            raise CardError(where + "PNG 的 %s 块解压后内容超过累计上限" % label)
        if not stream.eof:
            raise CardError(where + "PNG 的 %s 块解压失败" % label)
        return out
    except zlib.error:
        raise CardError(where + "PNG 的 %s 块解压失败" % label) from None


def _decode_utf8(data, where, label):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise CardError(where + "PNG 的 %s 块内容不是 UTF-8" % label) from None


def _decode_text(data):
    """tEXt 按规范是 Latin-1，但不少工具直接写 UTF-8，两种都收。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _read_text_chunk(ctype, payload, where, remaining):
    """读一个 tEXt / zTXt / iTXt 块；返回 (关键字, 文本, 解压占用)，不是角色卡关键字返回 None。"""
    sep = payload.find(b"\0")
    if sep < 0:
        raise CardError(where + "PNG 的 %s 块缺少关键字分隔符"
                        % ctype.decode("ascii"))
    keyword = payload[:sep].decode("latin-1").lower()
    if keyword not in CARD_KEYWORDS:
        return None
    label = ctype.decode("ascii")
    rest = payload[sep + 1:]
    if ctype == b"tEXt":
        return keyword, _decode_text(rest), 0
    if ctype == b"zTXt":
        if not rest:
            raise CardError(where + "PNG 的 %s 块缺少压缩方式" % label)
        if rest[0] != 0:
            raise CardError(where + "PNG 的 %s 块压缩方式不支持" % label)
        out = _unzip(rest[1:], label, where, remaining)
        return keyword, _decode_utf8(out, where, label), len(out)
    # iTXt：压缩标志(1) + 压缩方式(1) + 语言标记\0 + 翻译关键字\0 + 正文
    if len(rest) < 2:
        raise CardError(where + "PNG 的 %s 块格式损坏" % label)
    flag, method = rest[0], rest[1]
    if flag not in (0, 1) or method != 0:
        raise CardError(where + "PNG 的 %s 块压缩标志非法" % label)
    body = rest[2:]
    lang_end = body.find(b"\0")
    if lang_end < 0:
        raise CardError(where + "PNG 的 %s 块缺少语言标记" % label)
    body = body[lang_end + 1:]
    trans_end = body.find(b"\0")
    if trans_end < 0:
        raise CardError(where + "PNG 的 %s 块缺少翻译关键字" % label)
    blob = body[trans_end + 1:]
    if flag == 1:
        blob = _unzip(blob, label, where, remaining)
        used = len(blob)
    else:
        used = 0
    return keyword, _decode_utf8(blob, where, label), used


def _png_texts(data, where):
    """遍历 PNG chunk，收下 chara / ccv3 的文本（关键字重复取最后一个）。"""
    pos = len(PNG_SIG)
    found = {}
    remaining = MAX_CARD_TEXT
    while pos < len(data):
        if len(data) - pos < 8:
            raise CardError(where + "PNG 文件不完整（chunk 头被截断）")
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        pos += 8
        if not all(65 <= b <= 90 or 97 <= b <= 122 for b in ctype):
            raise CardError(where + "PNG 的 chunk 类型非法")
        if length > len(data) - pos - 4:
            raise CardError(where + "PNG 文件不完整（chunk 数据被截断）")
        payload = data[pos:pos + length]
        pos += length
        crc = struct.unpack(">I", data[pos:pos + 4])[0]
        pos += 4
        if (zlib.crc32(ctype + payload) & 0xFFFFFFFF) != crc:
            raise CardError(where + "PNG 的 %s 块 CRC 校验失败"
                            % ctype.decode("ascii"))
        if ctype == b"IEND":
            break
        if ctype in (b"tEXt", b"zTXt", b"iTXt"):
            item = _read_text_chunk(ctype, payload, where, remaining)
            if item:
                found[item[0]] = item[1]
                remaining -= item[2]
    return found


def _json_from_text(text, where):
    """PNG 文本块里标准写的是 base64(JSON)，也接受直接写 JSON。"""
    text = (text or "").strip()
    if not text:
        raise CardError(where + "PNG 里的角色卡内容是空的")
    if not text.startswith("{"):
        compact = "".join(text.split())
        padded = compact + "=" * (-len(compact) % 4)
        try:
            raw = base64.b64decode(padded, validate=True)
        except ValueError:
            raise CardError(where + "PNG 里的角色卡 base64 解码失败") from None
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise CardError(where + "PNG 里的角色卡 base64 不是 UTF-8") from None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise CardError(where + "PNG 里的角色卡 JSON 解析失败") from None


def _has_content(card):
    """卡里有没有会真正写进故事的内容；全空的卡导进来只会得到一份空设定。"""
    for key in CONTENT_KEYS:
        if card[key].strip():
            return True
    lore, resident = _card_lore(card["character_book"])
    return bool(lore or resident)


def _parse_card_obj(obj, where):
    """把 V1 平铺对象或 V2/V3 的 data 映射成统一结构。"""
    if not isinstance(obj, dict):
        raise CardError(where + "角色卡 JSON 的顶层不是对象")
    fmt, source = "v1", obj
    if "spec" in obj:
        spec = obj.get("spec")
        spec_text = spec.strip().lower() if isinstance(spec, str) else ""
        if spec_text == "chara_card_v2":
            fmt = "v2"
        elif spec_text == "chara_card_v3":
            fmt = "v3"
        else:
            raise CardError(where + "不支持的角色卡版本：%s"
                            % (spec if isinstance(spec, str) else "（空）"))
        source = obj.get("data")
        if not isinstance(source, dict):
            raise CardError(where + "角色卡缺少 data 对象")
    card = {key: _text(source.get(key)) for key in TEXT_KEYS}
    ext = source.get("extensions")
    card["extensions"] = ext if isinstance(ext, dict) else {}
    card["talkativeness"] = source.get("talkativeness")
    if card["talkativeness"] is None:
        card["talkativeness"] = card["extensions"].get("talkativeness")
    greetings = source.get("alternate_greetings")
    card["alternate_greetings"] = ([g for g in greetings if isinstance(g, str)]
                                   if isinstance(greetings, list) else [])
    book = source.get("character_book")
    card["character_book"] = book if isinstance(book, dict) else None
    card["format"] = fmt
    card["raw"] = obj
    if not _has_content(card):
        raise CardError(where + "角色卡里没有任何可用的设定内容")
    return card


def parse_card(raw: bytes, filename: str = "") -> dict:
    """解析角色卡文件的原始字节，返回统一结构。

    PNG 看签名后遍历 chunk，从 tEXt / zTXt / iTXt 的 chara / ccv3 里
    取 base64 编码的 JSON；其余按 UTF-8 JSON 解析，支持 V1 平铺对象
    和 V2/V3 的 {spec, data}。读不出来抛 CardError（中文原因）。

    返回的 raw 是解出来的原始 JSON 对象（不是字节），方便上层排查。
    """
    where = _where(filename)
    if not isinstance(raw, (bytes, bytearray)):
        raise CardError(where + "角色卡内容不是二进制数据")
    raw = bytes(raw)
    if raw.startswith(PNG_SIG):
        texts = _png_texts(raw, where)
        if not texts:
            raise CardError(where + "PNG 里没有角色卡数据（chara / ccv3）")
        text = texts.get("ccv3") or texts.get("chara")
        obj = _json_from_text(text, where)
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise CardError(where + "不是 PNG，也不是有效的 UTF-8 文本") from None
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            raise CardError(where + "不是 PNG，也不是有效的 JSON") from None
    return _parse_card_obj(obj, where)


def _card_depth(entry):
    """把 SillyTavern 的 insertion position 映射成本应用的 depth。

    本应用只有两个位置：depth 0 是顶部那块独立世界书，depth N 是倒数第 N 条
    消息前。ST 的 @D 写在 extensions.position == 4，深度在 extensions.depth：
    1..20 直接对应；ST 的 depth 0 是整段提示词最底、本应用没有这个位置，
    落到最近的 1。before_char / after_char / AN / 示例消息位置本应用分不出来，
    一律落回 0。
    """
    ext = entry.get("extensions")
    ext = ext if isinstance(ext, dict) else {}
    pos = ext.get("position")
    if pos is None:
        pos = entry.get("position")
    try:
        pos = int(pos)
    except (TypeError, ValueError, OverflowError):
        return 0
    if pos != 4:
        return 0
    raw_depth = ext.get("depth")
    if raw_depth is None:
        raw_depth = entry.get("depth")
    try:
        depth = int(raw_depth or 0)
    except (TypeError, ValueError, OverflowError):
        depth = 0
    return max(1, min(20, depth))


def _card_lore(book):
    """把角色卡世界书拆成 lore 条目和没有 keys 的常驻设定。"""
    lore, resident = [], []
    entries = book.get("entries") if isinstance(book, dict) else None
    if not isinstance(entries, list):
        return lore, resident
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        content = _text(entry.get("content")).strip()
        if not content:
            continue
        keys = _keys_text(entry.get("keys"))
        if entry.get("selective") is True:
            # ponytail: 应用的世界书只有一组 OR keys，ST 的 keys 与 secondary_keys
            # 同时命中表达不了，并进来会放宽触发条件；要精确得等应用支持 AND。
            extra = _keys_text(entry.get("secondary_keys"))
            if extra:
                keys = ",".join(k for k in (keys + "," + extra).split(",") if k)
        if not keys or entry.get("constant") is True:
            resident.append(content)
        elif len(lore) < LORE_MAX:
            lore.append({"keys": keys, "content": content,
                         "order": _order(entry.get("insertion_order")),
                         "depth": _card_depth(entry)})
    _fit_orders(lore)
    return lore, resident


def _join_blocks(blocks):
    """只拼非空块，块间空一行；免得开头或结尾多出空行。"""
    return "\n\n".join(b for b in blocks if b)


def _talkativeness(value):
    """SillyTavern 的 talkativeness 常写 0~1 的比例，本应用用 0~100。"""
    if isinstance(value, bool):
        return 50
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 50
    if 0 <= number <= 1:
        number *= 100
    return int(round(max(0, min(100, number))))


def card_to_story(card: dict) -> dict:
    """把统一结构映射成新建故事用的草稿：title / characters / world / opening / lore。

    键名跟 stories.update_from 存的字段对齐；role 和 world 不截断，
    注入时的档位截断由上层处理。{{char}} / {{user}} 宏原样留给用户改。
    """
    card = card if isinstance(card, dict) else {}
    name = _text(card.get("name")).strip()
    description = _text(card.get("description")).strip()
    personality = _text(card.get("personality")).strip()
    role = description
    if personality and personality not in description:
        role = _join_blocks([description, "性格：" + personality])
    scenario = _text(card.get("scenario")).strip()
    system_prompt = _text(card.get("system_prompt")).strip()
    post_history = _text(card.get("post_history_instructions")).strip()
    lore, resident = _card_lore(card.get("character_book"))
    world = _join_blocks([
        scenario,
        ("【角色卡系统说明】\n" + system_prompt) if system_prompt else "",
        ("【回复前提醒】\n" + post_history) if post_history else "",
        ("【常驻设定】\n" + "\n".join(resident)) if resident else "",
    ])
    return {
        "title": name[:40] or "导入的角色卡",
        "characters": [{
            "name": name[:24] or "角色",
            "role": role,
            "state": "",
            "voice": "",
            "style": "",
            "talkativeness": _talkativeness(card.get("talkativeness")),
            "history": [],
        }],
        "world": world,
        "opening": _text(card.get("first_mes")).strip(),
        "lore": lore,
    }

def _card_text(value):
    return _text(value).replace(PLACEHOLDER, "{{user}}").strip()


def _story_lore(entries):
    lore = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        content = _card_text(entry.get("content"))
        if not content:
            continue
        keys = [k.strip() for k in _text(entry.get("keys")).replace("，", ",").split(",")
                if k.strip()]
        try:
            depth = max(0, min(20, int(entry.get("depth") or 0)))
        except (TypeError, ValueError, OverflowError):
            depth = 0
        order = max(-99, min(99, _order(entry.get("order"))))
        position = 4 if depth else 0
        lore.append({
            "keys": keys,
            "content": content,
            "enabled": True,
            "constant": not keys,
            "selective": False,
            "insertion_order": order,
            "position": position,
            "depth": depth,
            "extensions": {"position": position, "depth": depth},
        })
    return lore


def story_to_card(story: dict) -> dict:
    """把代面故事映射成 SillyTavern V2 角色卡。"""
    story = story if isinstance(story, dict) else {}
    characters = [c for c in (story.get("characters") or []) if isinstance(c, dict)]
    first = characters[0] if characters else {}

    title = _card_text(story.get("title")) or "未命名故事"
    name = _card_text(first.get("name"))[:24] or title[:40] or "角色"
    role = _card_text(first.get("role"))
    others = []
    for character in characters[1:]:
        other_name = _card_text(character.get("name"))
        other_role = _card_text(character.get("role"))
        if other_name or other_role:
            others.append("· %s%s" % (other_name, ("：" + other_role) if other_role else ""))
    description = _join_blocks([
        role,
        ("【其他角色】\n" + "\n".join(others)) if others else "",
    ])
    scenario = _card_text(story.get("world"))
    user_role = _card_text(story.get("user_role"))
    if user_role:
        scenario = _join_blocks([scenario, "【用户身份】\n" + user_role])

    lore = _story_lore(story.get("lore"))

    notes = "由代面导出。原故事：%s" % title
    if others:
        notes += "；多角色故事以第一个角色为主卡，其他角色写进了人设。"
    if user_role:
        notes += "；用户身份写进了场景。"
    talk = _talkativeness(first.get("talkativeness"))
    ratio = round(talk / 100.0, 2)
    book = ({"name": "故事世界书", "extensions": {}, "entries": lore}
            if lore else None)
    data = {
        "name": name,
        "description": description,
        "personality": "",
        "scenario": scenario,
        "first_mes": _card_text(story.get("opening")),
        "mes_example": "",
        "creator_notes": notes,
        "system_prompt": _card_text(story.get("rules")),
        "post_history_instructions": "",
        "alternate_greetings": [],
        "tags": [],
        "creator": "代面",
        "character_version": "1.0",
        "extensions": {"talkativeness": ratio},
    }
    if book:
        data["character_book"] = book
    return {"spec": "chara_card_v2", "spec_version": "2.0",
            "data": data, "talkativeness": ratio}
