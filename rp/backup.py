# -*- coding: utf-8 -*-
"""把 data/ 打包成 zip 放 backups/，供手动或定时备份。

settings.json 里的 API Key 一律抹掉再写进包，备份文件因此可以放心放进
云盘或仓库以外的地方。
"""
import json
import hashlib
import os
import re
import threading
import time
import zipfile

from . import config
from .config import BASE_DIR, DATA_DIR, app

# 允许指到别处：跑检查时产物别混进用户真实的备份列表
BACKUP_DIR = os.environ.get("LT_BACKUP_DIR") or os.path.join(BASE_DIR, "backups")
KEEP_MAX = 30          # ponytail: 只按份数裁剪，磁盘不够时再加大小上限
_EXTRA = (".json",)
SIG_PREFIX = "lt-backup-sig:v1:"
_log_lock = threading.Lock()

def ensure_dir():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    return BACKUP_DIR

def mask_settings(raw):
    """把 providers 里的 api_key 清成空串，其余设置照旧带上。"""
    if not isinstance(raw, dict):
        return raw
    out = json.loads(json.dumps(raw))
    providers = out.get("providers")
    if isinstance(providers, dict):
        for item in providers.values():
            if isinstance(item, dict) and "api_key" in item:
                item["api_key"] = ""
    return out

def _iter_files(root):
    for here, _dirs, files in os.walk(root):
        for fn in files:
            if not fn.endswith(_EXTRA):
                continue
            full = os.path.join(here, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            # 长期记忆索引是能从会话正文重建的派生数据，体积还可能是原文的十倍；
            # 不进备份，还原后第一次用到会按当前会话重建。
            if rel == "memory" or rel.startswith("memory/"):
                continue
            yield full, rel

def data_signature():
    """当前会进备份的文件的轻量签名：路径、大小、纳秒 mtime。"""
    parts = []
    for full, rel in _iter_files(DATA_DIR):
        try:
            st = os.stat(full)
        except OSError:
            continue
        parts.append("%s|%d|%d" % (rel, st.st_size, st.st_mtime_ns))
    h = hashlib.sha256()
    for row in sorted(parts):
        h.update(row.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()

def create(reason="manual", prune_after=True):
    """打一个包；返回 {name, size, at, files, skipped}。

    prune_after=False 给还原用：还原要先打一张 before-restore 的底，而裁剪
    按份数从旧往新删——keep 调到 1 时，被删的正好是准备还原的那一份，后面
    ZipFile 就找不到文件。还原全程不裁，做完再裁。
    """
    ensure_dir()
    signature = data_signature()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    tag = "".join(ch for ch in str(reason) if ch.isalnum() or ch in "-_") or "manual"
    name = "lt-data-%s-%s.zip" % (stamp, tag)
    target = os.path.join(BACKUP_DIR, name)
    # 时间戳只到秒。同一秒里连点两次「立即备份」，第二份会把第一份截断重写，
    # 看着存了两份实际只有一份；还原时更糟——before-restore 恰好和正在读的
    # 那个同名，ZipFile(..., "w") 会把句柄下的文件换掉，后面 read 就抛
    # BadZipFile。撞名就加序号，listing 按 mtime 排序，序号不影响"最新"。
    n = 1
    while os.path.isfile(target):
        n += 1
        name = "lt-data-%s-%s-%d.zip" % (stamp, tag, n)
        target = os.path.join(BACKUP_DIR, name)
    files = 0
    skipped = 0
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
            for full, rel in _iter_files(DATA_DIR):
                if rel == "settings.json":
                    try:
                        with open(full, encoding="utf-8") as f:
                            data = json.load(f)
                    except (OSError, json.JSONDecodeError):
                        skipped += 1
                        continue
                    zf.writestr("data/settings.json",
                                json.dumps(mask_settings(data), ensure_ascii=False, indent=2))
                    files += 1
                    continue
                try:
                    zf.write(full, "data/" + rel)
                    files += 1
                except OSError:
                    skipped += 1
            zf.comment = (SIG_PREFIX + signature).encode("ascii")
    except (OSError, zipfile.BadZipFile) as exc:
        app.logger.warning("备份失败：%s", exc)
        if os.path.isfile(target):
            try:
                os.remove(target)
            except OSError:
                pass
        raise
    if prune_after:
        prune()
    stat = os.stat(target)
    return {"name": name, "size": stat.st_size, "at": int(stat.st_mtime),
            "files": files, "skipped": skipped, "signature": signature}

def _seq(fn):
    """包名末尾的序号，没带序号算第一份。

    create() 撞名时加 -2、-3，所以名字既是唯一键又能当"同秒里谁更新"的依据。
    """
    m = re.search(r"-(\d+)\.zip$", fn)
    return int(m.group(1)) if m else 1

def listing():
    ensure_dir()
    items = []
    for fn in os.listdir(BACKUP_DIR):
        if not fn.endswith(".zip"):
            continue
        full = os.path.join(BACKUP_DIR, fn)
        if not os.path.isfile(full):     # 归档子目录里的不算
            continue
        try:
            stat = os.stat(full)
        except OSError:
            continue
        items.append({"name": fn, "size": stat.st_size, "at": int(stat.st_mtime)})
    # at 只到秒，同一秒打的几个包排序会飘，界面上"最新的"就可能在几个包之间
    # 跳。名字末尾的序号（-2、-3）拆出来当次级键，同一个时间戳里序号大的更新。
    # 同秒同序号时再按文件名兜底：os.listdir 的返回顺序不该决定"哪个最新"。
    items.sort(key=lambda x: (x["at"], _seq(x["name"]), x["name"]), reverse=True)
    return items

def path_of(name):
    """只认 backups/ 里真实存在的文件名，挡住 ../ 之类的路径。"""
    if not name or "/" in name or "\\" in name or not name.endswith(".zip"):
        return None
    full = os.path.join(ensure_dir(), name)
    return full if os.path.isfile(full) else None

def archive_signature(name):
    """读一份备份里存的签名；老包没有签名就返回空串。"""
    full = path_of(name)
    if not full:
        return ""
    try:
        with zipfile.ZipFile(full) as zf:
            comment = zf.comment.decode("ascii", "ignore")
    except (OSError, zipfile.BadZipFile):
        return ""
    return comment[len(SIG_PREFIX):] if comment.startswith(SIG_PREFIX) else ""

def unchanged_since_latest():
    """最新一份备份和当前数据签名相同，自动备份就没必要再打一份。"""
    items = listing()
    if not items:
        return False
    return data_signature() == archive_signature(items[0]["name"])

def delete(name):
    full = path_of(name)
    if not full:
        return False
    try:
        os.remove(full)
        return True
    except OSError:
        return False

def prune(keep=None):
    # 用户可能把份数调过，没显式传就读设置里的值
    if keep is None:
        keep = config.backup_conf().get("keep") or KEEP_MAX
    for item in listing()[int(keep):]:
        delete(item["name"])

def _read_keys():
    """当前 settings.json 里存着的 api_key，按提供方分。"""
    path = os.path.join(DATA_DIR, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return {pid: (item or {}).get("api_key") or ""
            for pid, item in (data.get("providers") or {}).items()
            if isinstance(item, dict)}

def _restore_member(zf, info, inner, root, sep):
    target = os.path.normpath(os.path.join(DATA_DIR, inner))
    # 挡住 ../ 这类跑出 data/ 的路径
    if not target.startswith(root + sep):
        return False
    folder = os.path.dirname(target)
    if folder:
        os.makedirs(folder, exist_ok=True)
    # 先写临时文件再原子替换：直接覆盖的话，中途崩一次就留下
    # 半截 JSON，会话读不出来，界面上就是"这一局没了"。
    tmp = "%s.restore.tmp" % target
    try:
        with open(tmp, "wb") as dst:
            dst.write(zf.read(info))
        os.replace(tmp, target)
    finally:
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return True


def _restore_settings(settings_body, keys):
    filled = 0
    try:
        data = json.loads(settings_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = None
    if isinstance(data, dict):
        for pid, item in (data.get("providers") or {}).items():
            if not isinstance(item, dict) or item.get("api_key"):
                continue
            if keys.get(pid):
                item["api_key"] = keys[pid]
                filled += 1
        try:
            with open(os.path.join(DATA_DIR, "settings.json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    return filled


def restore(name):
    """把一份备份解回 data/。

    两个不能省的步骤：
    1. 先给当前数据打一个 before-restore 的包，还原错了还能退回来；
    2. 备份里的 api_key 是被抹掉的，写回前用还原前的 Key 补上，
       否则用户一点还原就把云端 Key 弄没了。
    """
    full = path_of(name)
    if not full:
        return None
    # 坏包先挡掉，别为它留一份没用的底
    if not zipfile.is_zipfile(full):
        return None

    keys = _read_keys()
    # 留底放在读包之前：留底要往 backups/ 里写文件，万一撞上正在读的这一个，
    # 先开着的句柄就读到被换掉的内容。命名已经保证不撞，这里按顺序再兜一层。
    #
    # prune_after=False：还原期间不裁，下面任何一处 return / 抛异常都不会走到
    # 函数末尾那次 prune()。这是故意的，不是漏了 finally——还原是逐文件
    # os.replace，中途炸掉时数据已经半新半旧，刚打的这张底是唯一能退回去的
    # 东西，这时候裁它等于把回滚点删了。多留一份的代价，由下一次正常备份收掉。
    guard = create("before-restore", prune_after=False)
    try:
        zf = zipfile.ZipFile(full)
    except (OSError, zipfile.BadZipFile):
        return None
    root = os.path.normpath(DATA_DIR)
    sep = os.sep
    written = 0
    settings_body = None

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace(chr(92), "/")
            if not rel.startswith("data/") or not rel.endswith(".json"):
                continue
            inner = rel[len("data/"):]
            if inner == "settings.json":
                settings_body = zf.read(info)
                continue
            if _restore_member(zf, info, inner, root, sep):
                written += 1

    filled = 0
    if settings_body is not None:
        written += 1
        filled = _restore_settings(settings_body, keys)
    # 只有走到这里才算还原成功，这时候才轮到裁剪——包括那张刚打的底。
    # 上面每条异常路径都绕开了这一行，原因见 create() 那里的注释。
    prune()
    return {"files": written, "guard": (guard or {}).get("name", ""), "keys": filled}

def due(conf, latest_at, now=None):
    """现在该不该自动备份：开了、且距上一份超过间隔。"""
    if not isinstance(conf, dict) or not conf.get("enabled"):
        return False
    minutes = max(1, int(conf.get("every_minutes") or 1440))
    now = time.time() if now is None else now
    return (now - float(latest_at or 0)) >= minutes * 60

def auto_loop(stop_event, conf_reader):
    """定时备份：每次醒来重新读配置，改设置不用重启。"""
    while not stop_event.wait(60):
        try:
            conf = conf_reader() or {}
            result = auto_once(conf)
            if not result:
                continue
            with _log_lock:
                app.logger.info("自动备份：%s（%d 个文件）", result["name"], result["files"])
        except Exception as exc:      # 定时任务绝不能把线程弄死
            app.logger.warning("自动备份出错：%s", exc)

def auto_once(conf, now=None):
    """到点且数据确实变了才打自动包；返回新包信息，否则 None。"""
    latest = (listing() or [{}])[0].get("at") or 0
    if not due(conf, latest, now) or unchanged_since_latest():
        return None
    return create("auto")

def start_auto(conf_reader):
    stop = threading.Event()
    thread = threading.Thread(target=auto_loop, args=(stop, conf_reader), daemon=True)
    thread.start()
    return stop
