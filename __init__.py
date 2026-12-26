# -*- coding: utf-8 -*-
"""
复习量展平器 —— 双向展平（削峰 + 填谷）

【为什么这版把所有 Anki-Connect 调用都放进后台线程】
Anki-Connect 与本插件跑在同一个 Anki 进程里。若在 Qt 主线程里同步 urlopen：
  - 主线程被阻塞，界面必然冻结；
  - 若 server 处理 action 需要主线程配合，就形成互等（主线程等 HTTP，HTTP 等主线程）。
窗口一打开要发十几次请求，累积起来就是"直接无响应"。
因此：所有 ac() 一律经 run_bg() 在后台线程发起，主线程只做 QTimer 轮询 + UI 更新，
worker 线程绝不碰任何 Qt 对象。

读：findCards / cardsInfo / getReviewsOfCards / deckNamesAndIds / retrieveMediaFile
写：setDueDate（Anki 原生调度命令，按天分组批量）
存储：storeMediaFile（设置与回滚日志）

【为什么写卡用 setDueDate】
Anki 26 + 新版 AnkiConnect 把 due/ivl/memory_state 列为 protected state，
setSpecificValueOfCard 写 due 会返回
  "Use native scheduling commands for protected state."
必须走原生调度命令。FSRS 开启时 Anki 会顺带把 interval 调整为 elapsed+days，
这是官方行为且 FSRS 后续调度不依赖当前 interval，无法绕过也不影响记忆状态。
"""
import base64
import json
import os
import queue
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta

from aqt import mw
from aqt.qt import *
from anki.hooks import addHook

ADDON = "anki_review_flattener"
AC_PORT = 8765          # 由 config.json 覆盖，见 _setup()
CHUNK_SIZE = 200        # 大牌组分批读取，避免单次请求过大
REQUEST_TIMEOUT = 15    # 单次 Anki-Connect 请求超时（秒），由 config.json 覆盖
CLOSE_SAVE_TIMEOUT = 2  # 关窗时保存设置的独立短超时，避免卡住 15 秒才关窗
HISTORY_LIMIT_DEFAULT = 10
HISTORY_LIMIT_MAX = 100
F_SETTINGS = "_review_flattener_settings.json"
F_LOG = "_review_flattener_log.json"
F_LOG_LOCAL = "_review_flattener_log_local.json"  # 主日志写失败时的本地兜底
POLL_MS = 20

DEFAULTS = {"window_days": 7, "deck_depth": 1, "target_deck": "",
            "only_changes": True, "include_suspended": False,
            "daily_cap": 30, "auto_by_cards": False,
            "auto_start": False,        # 启动时自动弹窗（确认后才写卡）
            "history_limit": HISTORY_LIMIT_DEFAULT}
CARDS_PER_DAY_MIN = 1
CARDS_PER_DAY_MAX = 1000

_seq = 0
_batch_seq = 0
_channels = {}
_MENU_ADDED = False
_ANCHOR_DATE = None     # 日期锚点（Anki 日界或回退探测），用于表格日期对齐
_ANCHOR_DAY = None


def owner_alive(owner):
    """判断回调接收方是否还存在且未关闭，防止后台结果打到已关闭的对话框。"""
    if owner is None:
        return True
    try:
        if getattr(owner, "_closed", False):
            return False
        owner.objectName()  # 已删除的 Qt 包装对象会在这里抛 RuntimeError
        return True
    except Exception:
        return False


def chunks(lst, size):
    """把列表切成固定大小的块，避免 AnkiConnect 单次请求过大。"""
    size = max(1, int(size))
    for i in range(0, len(lst), size):
        yield lst[i:i + size]


def as_int(value, default, low=None, high=None):
    """设置值可能混入字符串/空值，逐项兜底，避免整个初始化抛异常。"""
    try:
        n = int(value)
    except Exception:
        n = int(default)
    if low is not None:
        n = max(int(low), n)
    if high is not None:
        n = min(int(high), n)
    return n


def as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(default)


def sanitize_settings(raw):
    """逐字段清洗持久化设置；坏值回退默认值，不影响其他字段。"""
    s = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return s
    s["window_days"] = as_int(raw.get("window_days"), s["window_days"], 1, 365)
    s["deck_depth"] = as_int(raw.get("deck_depth"), s["deck_depth"], 1, 5)
    s["history_limit"] = as_int(raw.get("history_limit"), s["history_limit"],
                                1, HISTORY_LIMIT_MAX)
    s["only_changes"] = as_bool(raw.get("only_changes"), s["only_changes"])
    s["include_suspended"] = as_bool(raw.get("include_suspended"), s["include_suspended"])
    s["auto_by_cards"] = as_bool(raw.get("auto_by_cards"), s["auto_by_cards"])
    s["auto_start"] = as_bool(raw.get("auto_start"), s["auto_start"])
    # daily_cards 是 2.1.0 里的旧键名，语义同为「每日张数上限」，读到即迁移
    s["daily_cap"] = as_int(raw.get("daily_cap", raw.get("daily_cards")),
                            s["daily_cap"], CARDS_PER_DAY_MIN, CARDS_PER_DAY_MAX)
    s["target_deck"] = str(raw.get("target_deck") or "")
    return s


# ==================== 按牌组保存的设置（JSON） ====================
# 存的就是一个 JSON 文件（放在 Anki 媒体库，键名 F_SETTINGS）：
#   {"v": 2, "last_deck": "01 必背",
#    "decks": {"": {...}, "01 必背": {...}, "01 必背::03 中药": {...}}}
# 键 "" 表示「全部牌组」。旧版是扁平的一份设置，读到时自动迁移成 decks[""]。
SETTINGS_V = 2
DEFAULT_DECK_KEY = ""


def settings_key(deck):
    """牌组名 → 存储键；全部牌组用空串。"""
    return deck or DEFAULT_DECK_KEY


def normalize_store(raw):
    """把旧版扁平设置或任何脏数据整理成 {v, last_deck, decks}。"""
    if not isinstance(raw, dict):
        return {"v": SETTINGS_V, "last_deck": "", "decks": {}}
    if isinstance(raw.get("decks"), dict):
        decks = {}
        for k, v in raw["decks"].items():
            if isinstance(k, str) and isinstance(v, dict):
                decks[k] = sanitize_settings(v)
        return {"v": SETTINGS_V,
                "last_deck": str(raw.get("last_deck") or ""),
                "decks": decks}
    if not raw:
        return {"v": SETTINGS_V, "last_deck": "", "decks": {}}
    # 旧格式：整份 JSON 就是一个牌组的设置
    legacy = sanitize_settings(raw)
    key = settings_key(legacy.get("target_deck"))
    return {"v": SETTINGS_V, "last_deck": key, "decks": {key: legacy}}


def deck_settings(store, deck=None):
    """取某个牌组的设置；没存过就用默认值。

    deck 传 None 表示「上次用的那个牌组」。新牌组按它的层级给一个能看见自己的
    牌组深度，否则下拉里会找不到它。
    """
    store = normalize_store(store)
    key = settings_key(store.get("last_deck") if deck is None else deck)
    saved = store["decks"].get(key)
    s = dict(DEFAULTS)
    if isinstance(saved, dict):
        s.update(saved)
    s["target_deck"] = "" if key == DEFAULT_DECK_KEY else key
    if key and saved is None:
        s["deck_depth"] = max(1, min(5, deck_level(key)))
    return sanitize_settings(s)


def put_deck_settings(store, deck, snap):
    """把当前控件值写进对应牌组的条目，并记住这是最后使用的牌组。"""
    store = normalize_store(store)
    key = settings_key(deck)
    data = dict(snap) if isinstance(snap, dict) else {}
    data["target_deck"] = "" if key == DEFAULT_DECK_KEY else key
    store["decks"][key] = sanitize_settings(data)
    store["last_deck"] = key
    return store


# ==================== 后台调用（核心修复） ====================
def run_bg(fn, on_done=None, channel=None, owner=None):
    """
    后台线程执行 fn()（内部可以任意同步调用 ac），结果由主线程的 QTimer 轮询取回。
    channel 相同的任务，只交付最后一次的结果，避免参数连改时旧结果覆盖新结果。
    owner 是接收回调的 Qt 对象；关闭后直接丢弃结果，不再触碰界面。
    """
    global _seq
    q = queue.Queue()
    ticket = None
    if channel:
        _seq += 1
        ticket = _seq
        _channels[channel] = ticket

    def worker():
        try:
            q.put((True, fn()))
        except Exception as e:
            q.put((False, e))
    threading.Thread(target=worker, daemon=True).start()

    def poll():
        try:
            ok, val = q.get_nowait()
        except queue.Empty:
            QTimer.singleShot(POLL_MS, poll)
            return
        if channel:
            if _channels.get(channel) != ticket:
                return
            _channels.pop(channel, None)
        if on_done:
            if owner is not None and not owner_alive(owner):
                return
            # 回调异常不再裸抛到 Anki 控制台，统一弹窗提示
            try:
                on_done(ok, val)
            except Exception as e:
                try:
                    QMessageBox.critical(mw, "复习量展平器", "界面回调异常：%s" % e)
                except Exception:
                    pass
    QTimer.singleShot(POLL_MS, poll)


# ==================== Anki-Connect ====================
def ac(action, *, timeout=None, **params):
    """timeout 单独传，不混进 AnkiConnect 的 params。"""
    body = json.dumps({"action": action, "params": params, "version": 6}).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d" % AC_PORT, body, {"Content-Type": "application/json"})
    to = timeout if timeout is not None else REQUEST_TIMEOUT
    with urllib.request.urlopen(req, timeout=to) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("error"):
        raise RuntimeError(str(data["error"]))
    return data.get("result")


def load_json(filename, default):
    try:
        raw = ac("retrieveMediaFile", filename=filename)
        if isinstance(raw, str) and raw:
            obj = json.loads(base64.b64decode(raw).decode("utf-8"))
            if isinstance(obj, type(default)):
                return obj
    except Exception:
        pass
    return default


def save_json(filename, obj, *, timeout=None):
    data = base64.b64encode(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")
    ac("storeMediaFile", filename=filename, data=data, timeout=timeout)


def _local_paths(filename):
    """本地兜底候选路径：优先插件目录，只读时退回临时目录。"""
    base = os.path.dirname(os.path.abspath(__file__))
    return [os.path.join(base, filename),
            os.path.join(tempfile.gettempdir(), "anki_rf_" + filename)]


def load_local_logs():
    for path in _local_paths(F_LOG_LOCAL):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception:
            continue
    return []


def save_local_logs(logs):
    """写本地兜底；失败不影响主流程，调用方会提示。只留上限内最近批次。"""
    kept = logs[-HISTORY_LIMIT_MAX:] if isinstance(logs, list) else []
    for path in _local_paths(F_LOG_LOCAL):
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(kept, f, ensure_ascii=False)
            os.replace(tmp, path)
            return path
        except Exception:
            continue
    return None


def local_log_path():
    """兜底日志的首选路径，用于失败提示里告诉用户文件在哪。"""
    return _local_paths(F_LOG_LOCAL)[0]


def persist_logs(kept):
    """落盘撤销日志：主日志优先，失败先写本地兜底再抛出，成功后清空兜底。"""
    try:
        save_json(F_LOG, kept)
    except Exception:
        # 回调拿不到 kept（失败时 val 是异常），必须在 worker 里就地兜底
        save_local_logs(kept)
        raise
    # 主日志已包含本地兜底的全部批次，成功后清空本地，避免重启后重复
    save_local_logs([])
    return kept


def log_sort_key(e):
    """批次排序键：优先 time（ISO 串可直接比大小），缺失时退回 id 里的时间戳。"""
    if not isinstance(e, dict):
        return ""
    return str(e.get("time") or e.get("id") or "")


def load_all_logs():
    """主日志 + 本地兜底合并，按 id 去重；主日志优先，避免重复显示同一批次。

    返回按时间升序（旧 → 新）。兜底批次是追加在末尾的，只有排过序后用
    「取最后 N 条」裁剪才真的是最新的 N 条。
    """
    main = load_json(F_LOG, [])
    local = load_local_logs()
    if not isinstance(main, list):
        main = []
    seen = {str(e.get("id")) for e in main if isinstance(e, dict) and e.get("id")}
    merged = list(main)
    for e in local:
        if not isinstance(e, dict):
            continue
        bid = str(e.get("id") or "")
        if bid and bid not in seen:
            merged.append(e)
            seen.add(bid)
    merged.sort(key=log_sort_key)
    return merged


def find(query):
    return [int(x) for x in (ac("findCards", query=query) or [])]


# ==================== 写卡：AnkiConnect 原生 setDueDate ====================
def write_result(failed=(), unknown=(), warnings=(), error=None):
    """写卡结果的统一结构：所有写入路径（应用 / 回滚）都返回这一个形状。

    failed   确认没写成功的 card id（可以安全重试）
    unknown  请求失败但无法确定是否已写入的 card id（必须按「可能已改」处理）
    warnings 语义被改动但结果可用的提示，直接展示给用户
    error    最后一次底层异常，用于失败时展示原因
    """
    return {"failed": sorted({int(x) for x in failed}),
            "unknown": sorted({int(x) for x in unknown}),
            "warnings": [str(w) for w in warnings],
            "error": error}


def write_due(pairs, today, suspended=None):
    """
    pairs: [(cardId, 绝对 due)]；按「相对今天的天数」分组，调用 AnkiConnect
    原生调度命令 setDueDate（一次可带一批同天到期的卡）。

    suspended: 写入前处于暂停状态的 card id 集合。setDueDate 会把暂停卡恢复成
    激活状态（Anki 原生调度命令的行为，实测 queue -1 → 2），写完必须重新暂停，
    否则用户只是想改到期日，却把这些卡放回了复习队列。

    返回 write_result() 的结构；调用方必须把 unknown 里的卡一并记进回滚日志，
    否则会出现改了却没有记录的卡。

    【为什么不用 setSpecificValueOfCard 写 due】
    Anki 26 + 新版 AnkiConnect 把 due/ivl/memory_state 列为 protected state，
    直接写会返回 "Use native scheduling commands for protected state."，
    必须走 setDueDate 这类原生调度命令。

    【必须知道的副作用】
    setDueDate 是 Anki 的原生「设置到期日」。FSRS 开启时，Anki 会把 interval
    调整为 elapsed + days。这是 Anki 自身行为，无法通过 API 绕过；但 FSRS
    后续调度依据的是 memory_state，不使用当前 interval，因此记忆状态不受影响。
    """
    if not pairs:
        return write_result()
    sus = {int(x) for x in (suspended or ())}
    buckets = {}
    for cid, due in pairs:
        buckets.setdefault(int(due) - int(today), []).append(int(cid))

    failed_ids, unknown_ids, warnings, error = [], [], [], None
    total = sum(len(v) for v in buckets.values())
    for r, cids in sorted(buckets.items()):
        # 负数天数（回滚到逾期）Anki 26 直接 InvalidInput，退到 0（今天到期）但必须提示
        candidates = [str(r)] if r >= 0 else [str(r), "0"]
        used_days, ok = None, False
        for days_str in candidates:
            try:
                ac("setDueDate", cards=cids, days=days_str)
                used_days, ok = days_str, True
                break
            except Exception as e:
                error = e
        if ok:
            if r < 0 and used_days == "0":
                warnings.append("有 %d 张卡原本应逾期 %d 天，Anki 拒绝负天数，已改为今天到期。"
                                % (len(cids), r))
            # setDueDate 会把暂停卡恢复成激活卡，按写入前的状态补回去
            restore = [c for c in cids if c in sus]
            if restore:
                try:
                    ac("suspend", cards=restore)
                except Exception as e:
                    warnings.append("有 %d 张暂停卡写入后恢复暂停失败，已回到复习队列：%s"
                                    % (len(restore), e))
            continue
        # 老版 AnkiConnect 若没有 setDueDate，再尝试逐卡直接写字段。
        # multi 的子错误是隔离的，必须逐条看，不能只看外层 error。
        actions = [{"action": "setSpecificValueOfCard", "version": 6,
                    "params": {"card": cid, "keys": ["due"],
                               "newValues": [str(int(today) + r)],
                               "warning_check": True}} for cid in cids]
        try:
            replies = ac("multi", actions=actions) or []
        except Exception as e:
            # 整批请求失败：这些卡可能已经写进去了，不能当成功也不能当失败丢掉
            error = e
            unknown_ids.extend(cids)
            continue
        for cid, rep in zip(cids, replies):
            if not isinstance(rep, dict) or rep.get("error"):
                failed_ids.append(int(cid))
        if len(replies) < len(cids):
            # 缺失的响应不能当成成功
            failed_ids.extend(int(c) for c in cids[len(replies):])
    failed_set = set(failed_ids)
    unknown = [c for c in dict.fromkeys(unknown_ids) if c not in failed_set]
    if error and total and len(failed_set) >= total:
        raise RuntimeError("setDueDate 写入失败（%d 张）：%s" % (len(failed_set), error))
    return write_result(failed_set, unknown, warnings, error)


# ==================== 保留率 / 范围 / 配额 ====================
def retrievability(interval, reviews, r_old):
    """FSRS: R=(1+FACTOR*t/S)^DECAY，DECAY=-0.5，FACTOR=19/81。"""
    try:
        S = float(interval or 0)
        if S <= 0:
            return 2.0
        t = 0.0
        if reviews:
            last = max(reviews, key=lambda x: float(x.get("id") or 0))
            ts = float(last.get("id") or 0)
            if ts > 0:
                t = max(0.0, (time.time() * 1000.0 - ts) / 86400000.0)
        if t <= 0:
            t = max(0.0, S - float(r_old))
        base = 1.0 + (19.0 / 81.0) * t / S
        if base <= 0:
            return 2.0
        R = base ** (-0.5)
        if isinstance(R, complex) or R != R or R < 0 or R > 1.0001:
            return 2.0
        return float(R)
    except Exception:
        return 2.0


def deck_level(name):
    return name.count("::") + 1


def first_level_deck(deck_name, root):
    """取相对目标牌组的一级子牌组名；选中牌组自身的卡归为「(本牌组)」。"""
    name = str(deck_name or "")
    if root:
        if name == root:
            return "(本牌组)"
        prefix = root + "::"
        if name.startswith(prefix):
            return name[len(prefix):].split("::")[0]
    return name.split("::")[0] or "(未分组)"


def deck_quotas(counts, days):
    """
    按子牌组分别均摊：组内各日数量差不超过 1 张。
    各组的余数起点轮转错开，使合计仍等于全局均分（差也不超过 1 张）。
    counts 用稳定顺序传入，保证同一集合每次模拟结果一致。
    """
    result, pos = {}, 0
    for name, count in counts:
        base, rem = divmod(max(0, int(count)), max(1, int(days)))
        q = [base] * days
        for k in range(rem):
            q[(pos + k) % days] += 1
        result[name] = q
        pos = (pos + rem) % days
    return result


# ==================== 收集 + 双向展平 ====================
def anki_day_info():
    """
    主线程读 Anki 自己的日界设置，返回 (today, 今天对应的本地日期)。
    day_cutoff 是按用户配置的「新一天开始时间」算出的当天起点时间戳，
    转成 date 即 Anki 意义上的今天，表头日期据此锚定，跨日界也不会偏一天。
    两次读取独立 try：某版本缺 day_cutoff 时，仍要把 today 交出去，
    避免整个回退到后台 due 探测。
    字段仍缺失时，用集合创建时间 crt 推导：Anki 的 crt 就是第一个 Anki 日的
    起点（本地日界时刻，实测为 04:00），crt + today * 86400 即当天起点。
    """
    today, anchor = None, None
    try:
        today = int(mw.col.sched.today)
    except Exception:
        pass
    try:
        cutoff = int(mw.col.sched.day_cutoff)
        anchor = datetime.fromtimestamp(cutoff).date()
    except Exception:
        pass
    if today is None or anchor is None:
        try:
            crt = int(mw.col.crt)
            if today is None:
                today = int((time.time() - crt) // 86400)
            if anchor is None:
                anchor = datetime.fromtimestamp(crt + int(today) * 86400).date()
        except Exception:
            pass
    return today, anchor


def effective_anchor(today, anchor=None):
    """优先用主线程日界日期；否则复用同一天的探测锚点，都不再用本地日期猜。"""
    if anchor is not None:
        return anchor
    if today is not None and _ANCHOR_DAY == int(today):
        return _ANCHOR_DATE
    return None


def calibrate_today(anchor_date=None):
    """
    回退标定：探测 prop:due=r，用 due-r 反推今天的绝对天数。
    范围先近后远，覆盖假期/长期不复习导致近期无卡的情况。
    anchor_date 来自主线程日界；没有时只能用本地日期兜底。
    必须在后台线程调用（内部走 AnkiConnect）。
    """
    global _ANCHOR_DATE, _ANCHOR_DAY
    tiers = [[0] + [k for k in range(-10, 11) if k],
             [k for k in range(-365, 366) if k and abs(k) > 10]]
    for rs in tiers:
        actions = [{"action": "findCards", "version": 6,
                    "params": {"query": "is:review prop:due=%d" % r}} for r in rs]
        try:
            replies = ac("multi", actions=actions) or []
        except Exception:
            continue
        for r, rep in zip(rs, replies):
            if not isinstance(rep, dict) or rep.get("error"):
                continue
            got = rep.get("result") or []
            if not got:
                continue
            try:
                pi = ac("cardsInfo", cards=[int(got[0])])
            except Exception:
                continue
            if pi and isinstance(pi[0], dict) and "due" in pi[0]:
                today = int(pi[0]["due"]) - r
                _ANCHOR_DATE = anchor_date if anchor_date is not None else datetime.now().date()
                _ANCHOR_DAY = today
                return today
    return None


def compute_plan(root, days, include_suspended=False, today=None, anchor_date=None,
                 cards_per_day=0):
    """cards_per_day > 0 时开启「每日上限」：每天不超过这个张数，
    超出的卡只往后顺延到仍有空档的日子（不提前任何卡），窗口装不下时压到最后一天。"""
    deck_clause = (' deck:"%s"' % root.replace('"', '\\"')) if root else ""
    # 未勾选「包含暂停卡」时一并排除暂停 / 埋藏
    clause = deck_clause if include_suspended else deck_clause + " -is:suspended -is:buried"

    # 自动决定窗口起点：今天还有到期/逾期任务就从今天排，全部完成则从明天排。
    # Anki 复习完的卡 due 会移到未来，因此 prop:due<=0 查到的就是今天尚未完成的任务。
    pending_today = len(find("is:review prop:due<=0%s" % clause))
    start_r = 0 if pending_today else 1
    end_r = start_r + days - 1
    day_rs = [start_r + i for i in range(days)]

    diag = {"query": "", "found": 0, "overdue": 0,
            "in_window": 0, "out_of_range": 0, "out_ids": [], "today": None,
            "pending_today": pending_today, "reviews_ok": True, "state_ok": True,
            "deck_count": 0, "non_review": 0, "susp_found": 0,
            "susp_out": 0, "suspended_ok": True,
            "cards_per_day": int(cards_per_day or 0), "place_days": days,
            "cap_carried": 0, "cap_overflow": 0}

    # 一次范围查询把「逾期(负数) + 今天 + 窗口内未来」全部拿回。
    # deck:"A" 在 Anki 搜索里本来就匹配 A 及所有层级的子牌组，
    # 查到多少就展平多少，不再按牌组层级二次丢弃。
    query = "is:review prop:due<=%d%s" % (end_r, clause)
    diag["query"] = query
    ids = find(query)
    # 暂停卡（queue=-1）不参与 prop:due 筛选（实测：is:suspended 的卡永远匹配不到
    # prop:due），勾选「包含暂停卡」时必须单独查一次，再按 due 在 Python 里过滤。
    # 埋藏卡不在此列：写 due 会让 Anki 解除埋藏，而 AnkiConnect 没有恢复埋藏的
    # 命令，无法还原，因此仍然排除。
    susp_ids = set()
    if include_suspended:
        try:
            susp_ids = {int(x) for x in find("is:suspended%s" % deck_clause)}
        except Exception:
            diag["suspended_ok"] = False
        diag["susp_found"] = len(susp_ids)
    all_ids = list(dict.fromkeys(list(ids) + sorted(susp_ids - set(ids))))
    diag["found"] = len(all_ids)
    anchor_date = effective_anchor(today, anchor_date)

    empty = {"moves": [], "old_c": [0] * days, "new_c": [0] * days,
             "overdue": 0, "total": 0, "start_r": start_r,
             "today": today, "anchor_date": anchor_date, "diag": diag, "snap": {},
             "deck_rows": {}, "place_days": days,
             "cards_per_day": int(cards_per_day or 0)}
    if not all_ids:
        diag["today"] = today
        return empty

    infos = {}
    for part in chunks(all_ids, CHUNK_SIZE):
        for info in (ac("cardsInfo", cards=part) or []):
            # 卡片在查询与读取之间被删除时 AnkiConnect 会返回空对象，不能当异常
            if isinstance(info, dict) and info.get("cardId") is not None:
                infos[int(info["cardId"])] = info
    if not infos:
        raise RuntimeError("cardsInfo 没有返回任何卡片信息，请确认卡片仍然存在。")
    if not any("due" in i for i in infos.values()):
        raise RuntimeError("cardsInfo 未返回 due 字段，请升级 Anki-Connect。")
    reviews = {}
    try:
        for part in chunks(all_ids, CHUNK_SIZE):
            reviews.update(ac("getReviewsOfCards", cards=[str(i) for i in part]) or {})
    except Exception:
        reviews = {}
        diag["reviews_ok"] = False

    # 暂停/埋藏状态写入快照：模拟后到应用前若用户改了状态，必须拦截。
    # cardsInfo 有 queue 时直接读；缺字段才回退到 Anki 搜索。
    blocked = set()
    if any("queue" not in i for i in infos.values()):
        for q in ("is:suspended", "is:buried"):
            try:
                blocked |= set(find(q))
            except Exception:
                diag["state_ok"] = False

    if today is None:
        today = calibrate_today(anchor_date)
        anchor_date = effective_anchor(today, anchor_date)
    if today is None:
        raise RuntimeError("无法标定今天：集合中没有任何可定位的复习卡。")
    diag["today"] = today

    cards, old_c, overdue = [], [0] * days, 0
    snap, deck_rows = {}, {}
    for cid in all_ids:
        i = infos.get(cid)
        if not i or "due" not in i:
            continue
        try:
            queue = int(i.get("queue") or 0)
        except (TypeError, ValueError):
            queue = 0
        if cid in susp_ids:
            # 补充查询来的暂停卡：只收复习类型（type=2），且必须仍处于暂停状态；
            # 暂停的新卡 / 学习卡 due 是位置或时间戳，按天解释会写坏数据。
            try:
                ctype = int(i["type"]) if i.get("type") is not None else 0
            except (TypeError, ValueError):
                ctype = 0
            if ctype != 2:
                diag["non_review"] += 1
                continue
            if queue != -1:
                continue          # 查询后已被取消暂停，交给下一轮模拟
        due = int(i["due"])
        r_old = due - today
        if r_old > end_r:
            if cid in susp_ids:
                diag["susp_out"] += 1    # 暂停卡补充查询本来就不带范围过滤
                continue
            # 激活卡的查询已带 prop:due<=end_r；出现即说明 today 标定偏了
            diag["out_of_range"] += 1
            diag["out_ids"].append(cid)
            continue
        is_blocked = queue < 0 or cid in blocked
        snap[cid] = {"due": due, "blocked": is_blocked, "suspended": queue == -1}
        rev = reviews.get(str(cid)) or reviews.get(cid) or []
        deck_name = str(i.get("deckName") or "") or "(未分组)"
        deck1 = first_level_deck(deck_name, root)
        drow = deck_rows.setdefault(
            deck1, {"old": [0] * days, "new": [0] * days, "overdue": 0})
        cards.append({"id": cid, "due": due, "deck": deck_name, "deck1": deck1,
                      "ivl": int(i.get("interval") or 0),
                      "r_old": r_old,
                      "R": retrievability(i.get("interval"), rev, r_old)})
        if r_old < start_r:
            overdue += 1
            drow["overdue"] += 1
        else:
            old_c[r_old - start_r] += 1
            drow["old"][r_old - start_r] += 1
            diag["in_window"] += 1

    diag["overdue"] = overdue
    place_days = days
    diag["place_days"] = place_days
    buckets = [[] for _ in range(days)]
    if cards_per_day > 0:
        # 每日上限模式：卡片不提前，只把超过上限的那天顺延到后面的空档。
        # 逾期积压先排队，随后按日期从早到晚依次吃掉容量。
        per = int(cards_per_day)
        due_days, carry = {}, []
        for c in cards:
            idx = c["r_old"] - start_r
            if idx < 0:
                carry.append(c)          # 逾期积压先于窗口内卡片安排
            elif idx < days:
                due_days.setdefault(idx, []).append(c)
        diag["deck_count"] = len({c["deck"] for c in cards})
        delayed = set()          # 按卡去重：同一张被连推多天只算一张
        for i in range(days):
            pool = carry + due_days.get(i, [])
            carry = []
            if len(pool) > per:
                # 保留最该复习的（保留率低、到期早），其余顺延到后面还有空档的日子
                pool.sort(key=lambda c: (c["R"], c["due"]))
                buckets[i].extend(pool[:per])
                carry = pool[per:]
                delayed.update(c["id"] for c in carry)
            else:
                buckets[i].extend(pool)
        overflow = len(carry)
        if carry:
            # 窗口容量不够：余量压到最后一天，由通知行提示
            buckets[-1].extend(carry)
        diag["cap"] = per
        diag["cap_carried"] = len(delayed)
        diag["cap_overflow"] = overflow
    else:
        # 均摊模式：按子牌组分别展平，组内按保留率从低到高占满自己的配额，
        # 各组余数错开起点，因此组内每日差 <=1，合计也保持全局均分。
        groups = {}
        for c in cards:
            groups.setdefault(c["deck"], []).append(c)
        group_q = deck_quotas([(k, len(v)) for k, v in sorted(groups.items())], days)
        diag["deck_count"] = len(groups)
        for deck in sorted(groups):
            group = sorted(groups[deck], key=lambda c: (c["R"], -c["ivl"], c["due"]))
            pos = 0
            for i, n in enumerate(group_q[deck]):
                buckets[i].extend(group[pos:pos + n])
                pos += n
    target = [len(b) for b in buckets]

    moves = []
    for i, bucket in enumerate(buckets):
        new_due = today + day_rs[i]
        for c in bucket:
            deck_rows[c["deck1"]]["new"][i] += 1
            if c["due"] != new_due:
                moves.append((c["id"], c["due"], new_due))

    return {"moves": moves, "old_c": old_c, "new_c": target,
            "overdue": overdue, "total": len(cards), "start_r": start_r,
            "today": today, "anchor_date": anchor_date, "diag": diag, "snap": snap,
            "deck_rows": deck_rows, "place_days": place_days,
            "cards_per_day": int(cards_per_day or 0)}


# ==================== 通知行自动换行 ====================
class _WrapDelegate(QStyledItemDelegate):
    """表格单元格没有 setWordWrap；用 delegate 绘制可换行文本并按内容调整行高。"""

    def _doc(self, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        doc = QTextDocument()
        doc.setPlainText(opt.text)
        doc.setTextWidth(max(40, option.rect.width() - 4))
        return opt, doc

    def paint(self, painter, option, index):
        opt, doc = self._doc(option, index)
        opt.text = ""
        QApplication.style().drawControl(QStyle.ControlElement.CE_ItemViewItem,
                                         opt, painter)
        painter.save()
        # 左边留 2px、顶部留 1px，避免文字贴边
        painter.translate(option.rect.topLeft() + QPoint(2, 1))
        doc.drawContents(painter)
        painter.restore()

    def sizeHint(self, option, index):
        _, doc = self._doc(option, index)
        return QSize(option.rect.width(), int(doc.size().height()) + 6)


# ==================== 对话框 ====================
class FlattenDialog(QDialog):
    def __init__(self, parent, deck_id=None, auto=False):
        super().__init__(parent)
        self.setWindowTitle("复习量展平器")
        self.resize(560, 600)
        self._deck_id = deck_id
        self._auto_confirm = bool(auto)   # 启动自动拉起：算出方案后先问一次
        self._apply_source = "manual"     # 写撤销日志时标记来源
        self._moves, self._last = [], None
        self._closed = False
        self._write_busy = False
        self._settings_dirty = False
        self._settings_rev = 0        # 每次参数变化 +1，用于判断写盘期间是否有新改动
        self._save_inflight = False   # 同一时刻只允许一次设置写入，避免乱序落地
        self._save_evt = None         # 在途写入的完成信号，关窗时要把顺序排清楚
        self._save_attempt = 0     # 写盘序号，用于忽略过期写入的回调
        self._decks = {}
        self._store = {"v": SETTINGS_V, "last_deck": "", "decks": {}}
        self._deck_key = ""            # 控件里现在装的是哪个牌组的设置
        self._logs = []
        self._channel = "sim:%d" % id(self)
        self._deck_channel = "decks:%d" % id(self)
        self._init_channel = "init:%d" % id(self)
        self._build_ui()
        self._status("正在连接 Anki-Connect…")
        self._set_enabled(False)
        # 初始化三次读取合并成一次后台往返，避免连续阻塞
        run_bg(self._load_all, self._on_init_data,
               channel=self._init_channel, owner=self)

    # ---------- UI ----------
    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        # 两列并排：第一行「窗口天数 | 上限卡数」，第二行「牌组深度 | 保留批次」，
        # 目标牌组独占一行（名字长，需要整行宽度）
        form = QGridLayout()
        form.setHorizontalSpacing(8)
        self.spin_days = QSpinBox()
        self.spin_days.setRange(1, 365)
        self.spin_cards = QSpinBox()
        self.spin_cards.setRange(CARDS_PER_DAY_MIN, CARDS_PER_DAY_MAX)
        self.spin_cards.setValue(DEFAULTS["daily_cap"])
        self.spin_cards.setToolTip("每日复习量上限：勾选「超上限即展平」后，"
                                  "超过这个张数的卡只往后顺延，不提前任何卡。")
        self.spin_depth = QSpinBox()
        self.spin_depth.setRange(1, 5)
        self.spin_history = QSpinBox()
        self.spin_history.setRange(1, HISTORY_LIMIT_MAX)
        self.spin_history.setValue(HISTORY_LIMIT_DEFAULT)
        self.combo_deck = QComboBox()
        for col, (label, w) in enumerate([("窗口天数:", self.spin_days),
                                          ("上限卡数:", self.spin_cards)]):
            form.addWidget(QLabel(label), 0, col * 2)
            form.addWidget(w, 0, col * 2 + 1)
        for col, (label, w) in enumerate([("牌组深度:", self.spin_depth),
                                          ("保留批次:", self.spin_history)]):
            form.addWidget(QLabel(label), 1, col * 2)
            form.addWidget(w, 1, col * 2 + 1)
        form.addWidget(QLabel("目标牌组:"), 2, 0)
        form.addWidget(self.combo_deck, 2, 1, 1, 3)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        lay.addLayout(form)

        checks = QHBoxLayout()
        checks.setSpacing(14)
        self.chk_changes = QCheckBox("仅显示变化日期")
        self.chk_changes.setToolTip("只列出展平前后数量不同、或有卡片对调的日期")
        self.chk_auto = QCheckBox("超上限即展平")
        self.chk_auto.setToolTip("每天不超过「上限卡数」：超出的卡顺延到后面有空的日期，不提前任何卡")
        self.chk_include = QCheckBox("包含暂停卡")
        self.chk_include.setToolTip("把暂停的复习卡一起展平，写入后自动恢复暂停；埋藏卡始终排除")
        for w in (self.chk_changes, self.chk_auto, self.chk_include):
            checks.addWidget(w)
        checks.addStretch(1)
        lay.addLayout(checks)

        # 启动自动展平单独一行：这是启动行为，和上面的排期参数不是一类
        starts = QHBoxLayout()
        self.chk_start = QCheckBox("启动时自动展平（弹窗确认后执行）")
        self.chk_start.setToolTip("每次启动 Anki 后自动算一次方案并弹窗询问，确认才写卡；"
                                 "需同时勾选「超上限即展平」。写入记入撤销历史，可随时回滚。")
        starts.addWidget(self.chk_start)
        starts.addStretch(1)
        lay.addLayout(starts)

        row = QHBoxLayout()
        self.btn_sim = QPushButton("模拟展平")
        self.btn_apply = QPushButton("应用此方案")
        self.btn_retry = QPushButton("重试连接")
        self.btn_retry.setVisible(False)
        row.addWidget(self.btn_sim); row.addWidget(self.btn_apply); row.addWidget(self.btn_retry)
        lay.addLayout(row)

        self.table = QTableWidget(0, 4)
        self._wrap_delegate = _WrapDelegate(self.table)
        self.table.setHorizontalHeaderLabels(["日期", "展平前", "展平后", "变化"])
        try:
            self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        except Exception:
            pass
        lay.addWidget(self.table, 1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("撤销历史:"))
        self.combo_undo = QComboBox(); self.combo_undo.setMinimumWidth(200)
        self.btn_undo = QPushButton("回滚所选批次")
        row2.addWidget(self.combo_undo, 1); row2.addWidget(self.btn_undo)
        lay.addLayout(row2)

        self.lbl_status = QLabel("就绪")
        lay.addWidget(self.lbl_status)

        self.btn_sim.clicked.connect(self.on_sim)
        # clicked 会附带 checked(bool)：这里用 lambda 收住，避免被当成 on_apply 的参数
        self.btn_apply.clicked.connect(lambda: self.on_apply())
        self.btn_undo.clicked.connect(self.on_undo)
        self.btn_retry.clicked.connect(self._retry_init)
        self.spin_days.valueChanged.connect(self._changed)
        self.spin_cards.valueChanged.connect(self._changed)
        self.spin_depth.valueChanged.connect(self._on_depth)
        self.combo_deck.currentIndexChanged.connect(self._on_deck_change)
        self.chk_include.stateChanged.connect(self._changed)
        self.chk_auto.stateChanged.connect(self._on_auto)
        self.spin_history.valueChanged.connect(self._on_history)
        self.chk_changes.stateChanged.connect(self._on_changes_toggle)
        # 启动自动展平只影响下次启动，改它不用重算方案
        self.chk_start.stateChanged.connect(lambda *_: self._changed(resim=False))
        self._sync_auto_state()

        self._sim_timer = QTimer(self); self._sim_timer.setSingleShot(True)
        self._sim_timer.timeout.connect(self.on_sim)
        self._save_timer = QTimer(self); self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save_settings_debounced)

    def _status(self, text):
        self.lbl_status.setText(text)

    def _set_enabled(self, on):
        for w in (self.btn_sim, self.btn_apply, self.btn_undo):
            w.setEnabled(on)

    # ---------- 初始化（后台一次拉齐） ----------
    def _load_all(self):
        return (load_json(F_SETTINGS, {}),
                ac("deckNamesAndIds") or {},
                load_all_logs())

    def _retry_init(self):
        self._status("正在重新连接 Anki-Connect…")
        self._set_enabled(False)
        self.btn_retry.setVisible(False)
        run_bg(self._load_all, self._on_init_data,
               channel=self._init_channel, owner=self)

    def _on_init_data(self, ok, data):
        if not ok:
            self._status("Anki-Connect 连接失败：%s" % data)
            self.btn_retry.setVisible(True)
            QMessageBox.critical(
                self, "错误",
                "无法连接 Anki-Connect：%s\n\n请确认插件已启用、端口为 %d。" % (data, AC_PORT))
            return
        raw, decks, logs = data
        self._store = normalize_store(raw)
        prev_last = self._store.get("last_deck") or ""
        self._decks = decks if isinstance(decks, dict) else {}
        # 右键菜单带来的牌组优先，否则回到上次用的那个牌组
        target = self._deck_name_by_id(self._decks, self._deck_id)
        if target is None:
            target = self._store.get("last_deck") or ""
        self._deck_id = None          # 只消费一次
        s = deck_settings(self._store, target)
        self._apply_widgets(s)
        self._apply_decks(self._decks, s["target_deck"])
        # 以最终落地的选中项为准（目标牌组可能已改名/合并）
        self._deck_key = settings_key(self.combo_deck.currentData() or "")
        self._store["last_deck"] = self._deck_key
        self._settings_dirty = False  # 刚读回来的值不算待保存
        self._settings_rev = 0
        if self._deck_key != settings_key(prev_last):
            # 右键菜单跳到了别的牌组：把「上次用的牌组」也记住，关窗时落盘
            self._settings_dirty = True
        self.btn_retry.setVisible(False)
        self._apply_undo(logs)
        self._set_enabled(True)
        self._status("就绪")
        self.on_sim()

    def _deck_name_by_id(self, decks, did):
        """牌组 id → 牌组名；没匹配上返回 None。"""
        if did is None:
            return None
        for name, val in (decks or {}).items():
            if not isinstance(name, str):
                continue
            try:
                if int(val) == int(did):
                    return name
            except (TypeError, ValueError):
                continue
        return None

    def _apply_widgets(self, s):
        """把一份设置灌进控件；全程阻断信号，避免触发重算和写盘。"""
        block = [self.spin_days, self.spin_cards, self.spin_depth, self.spin_history,
                 self.combo_deck, self.chk_changes, self.chk_include, self.chk_auto,
                 self.chk_start]
        for w in block:
            w.blockSignals(True)
        try:
            self.spin_days.setValue(s["window_days"])
            self.spin_cards.setValue(s["daily_cap"])
            self.spin_depth.setValue(s["deck_depth"])
            self.spin_history.setRange(1, HISTORY_LIMIT_MAX)
            self.spin_history.setValue(s["history_limit"])
            self.chk_changes.setChecked(s["only_changes"])
            self.chk_include.setChecked(s["include_suspended"])
            self.chk_auto.setChecked(s["auto_by_cards"])
            self.chk_start.setChecked(s["auto_start"])
            self._sync_auto_state()
        finally:
            for w in block:
                w.blockSignals(False)

    def _on_deck_change(self, *args):
        """换目标牌组 = 换一套设置：先落当前牌组的改动，再载入新牌组的设置。

        注意：信号到达时下拉已经是新牌组了，所以「写回哪个牌组」必须用
        self._deck_key（控件里现在装的是谁的设置），不能用下拉的当前值，
        否则旧值会被写进新牌组的条目里。
        """
        if self._settings_dirty:
            self._save_settings_debounced()   # 快照取的是切换前的值，键是旧牌组
        cur = self.combo_deck.currentData() or ""
        s = deck_settings(self._store, cur)
        self._deck_key = settings_key(cur)
        self._apply_widgets(s)
        # 每个牌组能记住自己的「牌组深度」，切过来后下拉要按新深度重建，
        # 否则深层子牌组在下拉里看不见（当前选中项会被保留）
        self._apply_decks(self._decks, s["target_deck"])
        self._store["last_deck"] = self._deck_key
        self._changed()

    def _apply_decks(self, decks, saved=""):
        """按「牌组深度」重建下拉；saved 是重建后要保持选中的牌组。

        右键菜单带来的牌组在初始化时已由 _deck_name_by_id 解析成名字传进来，
        这里不再处理 id，避免深度重建时把用户的选择改回去。
        """
        decks = decks if isinstance(decks, dict) else {}
        self.combo_deck.blockSignals(True)
        self.combo_deck.clear()
        self.combo_deck.addItem("全部牌组", "")
        target = saved
        depth = self.spin_depth.value()
        for name in sorted(k for k in decks if isinstance(k, str)):
            if deck_level(name) <= depth:
                self.combo_deck.addItem(
                    "    " * (deck_level(name) - 1) + name.split("::")[-1], name)
        # 深层牌组即使超出显示深度，也必须留在下拉里，否则选中项会被悄悄换掉
        if target and self.combo_deck.findData(target) < 0:
            self.combo_deck.addItem(target, target)
        i = self.combo_deck.findData(target)
        if i >= 0:
            self.combo_deck.setCurrentIndex(i)
        self.combo_deck.blockSignals(False)

    def _history_limit(self):
        try:
            return max(1, min(HISTORY_LIMIT_MAX, int(self.spin_history.value())))
        except Exception:
            return HISTORY_LIMIT_DEFAULT

    def _apply_undo(self, logs):
        self._logs = list(logs) if isinstance(logs, list) else []
        cur = self.combo_undo.currentText()
        self.combo_undo.clear()
        self.combo_undo.addItem("选择批次...")
        # 日期倒序：最新的批次排在最上面。先滤掉已回滚的再取前 N 条，
        # 否则刚回滚掉的批次会白占一个显示位；排序也不能依赖写入顺序，
        # 本地兜底日志并入后它在列表里是追加在末尾的。
        rows = [e for e in self._logs
                if isinstance(e, dict) and not e.get("rolled_back")]
        rows.sort(key=log_sort_key, reverse=True)
        for e in rows[:self._history_limit()]:
            d = str(e.get("time", "")).split("T")[0]
            moves = e.get("moves", [])
            count = len(moves) if isinstance(moves, list) else 0
            tag = "自动" if e.get("source") == "auto" else "手动"
            self.combo_undo.addItem("%s (%s) | %s · 移动 %d 张" %
                                    (e.get("id", ""), d, tag, count))
        i = self.combo_undo.findText(cur)
        if i > 0:
            self.combo_undo.setCurrentIndex(i)

    # ---------- 参数变化 ----------
    def _changed(self, *args, resim=True):
        # Qt 的信号（valueChanged / currentIndexChanged / stateChanged）会附带
        # int/str 作为第一个位置参数；这里的 resim 只能由本类自己用关键字传，
        # 否则「取消勾选」「切回索引 0」这类回调会把 resim 覆盖成 0，导致不重算。
        # 只标记脏数据；真正写盘在防抖定时器里做，避免 SpinBox 连点产生多次写入。
        self._settings_rev += 1
        self._settings_dirty = True
        self._save_timer.stop(); self._save_timer.start(300)
        if resim:
            self._sim_timer.stop(); self._sim_timer.start(300)

    def _save_settings_debounced(self):
        if not self._settings_dirty:
            return
        if self._save_inflight:
            # 已有写入在途：等它落地后由 done() 再排一次，避免旧值覆盖新值
            return
        self._settings_dirty = False
        rev = self._settings_rev
        payload = self._settings_payload()  # 主线程取值 + 合并进对应牌组，worker 只碰这份拷贝
        self._save_attempt += 1
        attempt = self._save_attempt
        self._save_inflight = True
        evt = threading.Event()
        self._save_evt = evt

        def job():
            try:
                save_json(F_SETTINGS, payload)
            finally:
                evt.set()          # 关窗时靠它判断「在途写入已落地」

        def done(ok, err):
            # 过期写入的结果一律忽略，旧失败回调不能把新写入成功后的干净标记重新弄脏
            if not owner_alive(self):
                return
            self._save_inflight = False
            if attempt != self._save_attempt:
                return
            if not ok:
                # 写失败要恢复脏标记，关窗时才能同步重试，否则这次改动直接丢。
                # 不自动重排定时器：AnkiConnect 断线时避免每 300ms 反复失败刷状态栏。
                self._settings_dirty = True
                self._status("设置保存失败：%s" % err)
                return
            if rev != self._settings_rev:
                # 写盘期间用户又改了参数：这些改动还没落盘，必须重新排一次
                self._settings_dirty = True
                self._save_timer.stop(); self._save_timer.start(300)

        run_bg(job, done, owner=self)

    def _on_history(self):
        # 保留批次数改变后立即刷新撤销下拉，不等下次写入/回滚
        self._apply_undo(self._logs)
        self._changed(resim=False)

    def _on_changes_toggle(self):
        # 显示偏好也要持久化；只重绘表格，不必重新跑模拟
        self._render_last()
        self._changed(resim=False)

    def _cards_per_day(self):
        try:
            return max(CARDS_PER_DAY_MIN,
                       min(CARDS_PER_DAY_MAX, int(self.spin_cards.value())))
        except Exception:
            return DEFAULTS["daily_cap"]

    def _sync_auto_state(self):
        """上限只在勾选「超上限即展平」后生效，未勾选时置灰避免误解。"""
        auto = bool(self.chk_auto.isChecked())
        self.spin_cards.setEnabled(auto)

    def _on_auto(self):
        self._sync_auto_state()
        self._changed()

    def _on_depth(self):
        saved = self.combo_deck.currentData() or ""

        def apply(ok, v):
            if ok and isinstance(v, dict):
                self._decks = v
            # 查询期间用户可能改了选中项，以回调时的当前选择为准
            try:
                current = self.combo_deck.currentData() or saved
            except Exception:
                current = saved
            # 查询失败保留上一次成功的牌组列表，不能把下拉清空
            self._apply_decks(self._decks, current)

        run_bg(lambda: ac("deckNamesAndIds") or {}, apply,
               channel=self._deck_channel, owner=self)
        self._changed()

    def _snapshot(self):
        return {"window_days": self.spin_days.value(),
                "deck_depth": self.spin_depth.value(),
                "target_deck": self.combo_deck.currentData() or "",
                "only_changes": self.chk_changes.isChecked(),
                "include_suspended": self.chk_include.isChecked(),
                "daily_cap": self._cards_per_day(),
                "auto_by_cards": self.chk_auto.isChecked(),
                "auto_start": self.chk_start.isChecked(),
                "history_limit": self._history_limit()}

    def _settings_payload(self):
        """把当前控件值写进「控件里现在装的那个牌组」，返回可交给后台的整份 JSON 拷贝。

        必须在主线程调用：控件取值、改 _store、深拷贝都在这里做完，
        后台线程只负责把这份拷贝写到媒体库。
        """
        self._store = put_deck_settings(self._store, self._deck_key, self._snapshot())
        return json.loads(json.dumps(self._store))

    # ---------- 模拟 ----------
    def on_sim(self):
        root = self.combo_deck.currentData() or ""
        days = self.spin_days.value()
        include = self.chk_include.isChecked()
        auto = self.chk_auto.isChecked()
        cards_per_day = self._cards_per_day() if auto else 0
        # 主线程读 Anki 日界，避免后台线程碰 mw.col
        today, anchor_date = anki_day_info()
        self._status("正在计算…")
        # 计算期间旧方案已过期，禁止点应用 / 回滚，等新方案回来再恢复
        if not getattr(self, "_write_busy", False):
            self.btn_apply.setEnabled(False)
            self.btn_undo.setEnabled(False)
        run_bg(lambda: compute_plan(root, days, include, today, anchor_date,
                                    cards_per_day),
               self._on_plan, channel=self._channel, owner=self)

    def _on_plan(self, ok, r):
        if not ok:
            self._status("计算失败")
            if not getattr(self, "_write_busy", False):
                self.btn_apply.setEnabled(True)
                self.btn_undo.setEnabled(True)
            QMessageBox.critical(self, "错误", "Anki-Connect：%s" % r)
            return
        if not getattr(self, "_write_busy", False):
            self.btn_apply.setEnabled(True)
            self.btn_undo.setEnabled(True)
        self._moves, self._last = r["moves"], r
        self._render(r)
        d = r["diag"]
        tail = ""
        if r.get("cards_per_day"):
            tail = " · 上限 %d 张" % int(r["cards_per_day"])
        self._status(
            "今日待办 %d · 起点%s · 查到 %d · 窗口内 %d · 积压 %d · 共 %d 张，待调整 %d%s"
            % (d.get("pending_today", 0), "今天" if r["start_r"] == 0 else "明天",
               d["found"], d["in_window"], d["overdue"],
               r["total"], len(r["moves"]), tail))
        if self._auto_confirm:
            # 启动自动拉起时只问一次：确认后走同一条写入链路（含撤销日志）
            self._auto_confirm = False
            QTimer.singleShot(0, self._ask_auto_apply)

    def _ask_auto_apply(self):
        """启动自动展平：先确认再写卡；没有需要调整的卡就直接说明并关窗。"""
        r = self._last or {}
        moves = r.get("moves") or []
        if not moves:
            self._status("今日无需展平")
            QMessageBox.information(self, "今日无需展平",
                                    "没有卡片超过每日上限，未做任何改动。")
            self.close()
            return
        cap = r.get("cards_per_day")
        head = "今天有 %d 张卡的复习量需要展平" % len(moves)
        if cap:
            head += "（每日上限 %d 张）" % int(cap)
        if QMessageBox.question(
                self, "启动自动展平",
                head + "。\n\n确认后立即写入到期日，批次记入「撤销历史」，可随时回滚；"
                       "取消则保留窗口，你可以自己看方案再决定。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) == QMessageBox.StandardButton.Yes:
            self.on_apply(confirm=False)
        else:
            self._status("已跳过自动展平，可检查方案后手动应用")

    def _render_last(self):
        if self._last:
            self._render(self._last)

    def _render(self, r):
        # 清掉上一帧通知行的委托，避免按行索引复用后污染普通数据行
        for i in range(self.table.rowCount()):
            try:
                self.table.setItemDelegateForRow(i, None)
            except Exception:
                pass
        self.table.clearSpans()
        self.table.setRowCount(0)
        only = self.chk_changes.isChecked()
        # 变化与否看实际卡片是否被移动，不能只看每日数量：数量相等时也可能按保留率对调。
        # touched 同时记源日和目标日，否则卡片从 A 挪到 B 时 A 会被过滤掉。
        touched = set()
        plan_today = r.get("today")
        if plan_today is not None:
            for _, old_due, new_due in r.get("moves", []):
                for due in (old_due, new_due):
                    idx = int(due) - int(plan_today) - int(r["start_r"])
                    if 0 <= idx < len(r["new_c"]):
                        touched.add(idx)
        changed = len(r.get("moves", []))
        no_change = changed == 0
        degraded = only and no_change
        if degraded:
            only = False
        if r.get("anchor_date") is not None:
            base = r["anchor_date"]
        elif _ANCHOR_DATE is not None and _ANCHOR_DAY is not None and r.get("today") is not None:
            base = _ANCHOR_DATE + timedelta(days=int(r["today"]) - _ANCHOR_DAY)
        else:
            base = datetime.now().date()

        def add(label, o, n, idx=None, force=False, detail=False):
            if only and label != "合计" and not force and idx not in touched:
                return
            i = self.table.rowCount(); self.table.insertRow(i)
            d = n - o
            # 数量不变但确有卡片进出时，变化列标出「对调」，别只写 0
            delta = "0（对调）" if d == 0 and idx in touched and not detail else (
                ("+" if d > 0 else "") + str(d))
            for col, text in enumerate([label, str(o), str(n), delta]):
                self.table.setItem(i, col, QTableWidgetItem(text))

        # 一级子牌组明细：紧跟所属日期行，合计行后附各组合计
        deck_rows = r.get("deck_rows") or {}
        deck_names = sorted(deck_rows)
        for i, n in enumerate(r["new_c"]):
            add((base + timedelta(days=r["start_r"] + i)).strftime("%m-%d"),
                r["old_c"][i], n, idx=i)
            if deck_names and (not only or i in touched):
                for name in deck_names:
                    dr = deck_rows[name]
                    add("    " + name, dr["old"][i], dr["new"][i],
                        idx=i, force=True, detail=True)
        if r["overdue"]:
            add("逾期/今日积压", r["overdue"], 0, force=True)
        add("合计", sum(r["old_c"]) + r["overdue"], sum(r["new_c"]))
        for name in deck_names:
            dr = deck_rows[name]
            add("    " + name + "（合计）",
                sum(dr["old"]) + dr["overdue"], sum(dr["new"]),
                force=True, detail=True)

        d = r["diag"]
        notes = []
        if r.get("cards_per_day"):
            # 上限模式：说明顺延了多少张；容量不够时提示最后一天超出的张数
            cap = int(r["cards_per_day"])
            moved = int(d.get("cap_carried") or 0)
            over = int(d.get("cap_overflow") or 0)
            if over:
                notes.append("每日上限 %d 张，窗口装不下，已有 %d 张压到最后一天；"
                             "增大窗口天数或上限后可摊开。" % (cap, over))
            elif moved:
                notes.append("每日上限 %d 张：%d 张超出上限的卡顺延到后面的日期，"
                             "未提前任何卡。" % (cap, moved))
            else:
                notes.append("每日上限 %d 张：没有日期超过上限，未做调整。" % cap)
        if d.get("deck_count", 0) > 1 and not r.get("cards_per_day"):
            # 只有均摊模式才按子牌组分别均分；上限模式是逐日削峰，不能这么说明
            notes.append("按 %d 个子牌组分别均摊，各组每日数量差不超过 1 张。"
                         % d["deck_count"])
        if d.get("pending_today", 0):
            notes.append("今日仍有 %d 张待复习，从今天开始排。" % d["pending_today"])
        else:
            notes.append("今日任务已完成，自动从明天开始排。")
        if no_change:
            notes.append("没有卡片需要调整；已显示全部日期，仍可再次模拟。"
                         if degraded else "没有卡片需要调整，仍可再次模拟。")
        swapped = len([i for i in touched if r["old_c"][i] == r["new_c"][i]])
        if swapped:
            notes.append("%d 天数量不变但有卡片按保留率对调，已在表中列出。" % swapped)
        if d.get("reviews_ok") is False:
            notes.append("保留率读取失败，已按默认顺序排期；可重试连接后重新模拟。")
        if d.get("state_ok") is False:
            notes.append("暂停/埋藏状态探测失败，写入前无法核对该项变化。")
        # prop:due 不返回暂停卡，勾选「包含暂停卡」时靠额外的 is:suspended 查询补齐
        susp_in = sum(1 for v in (r.get("snap") or {}).values()
                      if isinstance(v, dict) and v.get("suspended"))
        if d.get("suspended_ok") is False:
            notes.append("暂停卡查询失败，本次只展平未暂停的卡。")
        elif susp_in:
            notes.append("含 %d 张暂停卡，写入后会自动恢复暂停（埋藏卡无法还原，仍不纳入）。"
                         % susp_in)
        if d["out_of_range"]:
            ids = d.get("out_ids") or []
            notes.append("越界 %d 张（查询后到期日变化或今天标定偏移）：%s%s" %
                         (d["out_of_range"], ",".join(str(i) for i in ids[:8]),
                          "…" if len(ids) > 8 else ""))
        if d["found"] == 0:
            notes.append("查询为空：%s" % d["query"])
        if d["found"] != r["total"]:
            # 差异来源：超出窗口的卡、补充查询的非复习/超窗口暂停卡、真正缺少 due 的卡
            missing_due = max(0, d["found"] - d["out_of_range"] - r["total"]
                              - d.get("non_review", 0) - d.get("susp_out", 0))
            reasons = []
            if d["out_of_range"]:
                reasons.append("%d 张超出窗口" % d["out_of_range"])
            if d.get("non_review"):
                reasons.append("%d 张非复习卡" % d["non_review"])
            if d.get("susp_out"):
                reasons.append("%d 张暂停卡超出窗口" % d["susp_out"])
            if missing_due:
                reasons.append("%d 张缺少 due 字段" % missing_due)
            notes.append("查到 %d 张，实际纳入 %d 张（%s）"
                         % (d["found"], r["total"], "，".join(reasons) or "原因未知"))
        if notes:
            row = self.table.rowCount()
            self.table.insertRow(row)
            text = "｜".join(notes)
            # 通知行横跨全部列，避免长提示被单列宽度截断
            self.table.setSpan(row, 0, 1, self.table.columnCount())
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            self.table.setItem(row, 0, item)
            self.table.setItemDelegateForRow(row, self._wrap_delegate)
            self.table.resizeRowToContents(row)

    # ---------- 应用 / 回滚（写卡期间禁用按钮，主线程不阻塞） ----------
    def on_apply(self, *args, confirm=True):
        # clicked 会传 checked；confirm 只由本类用关键字传，自动展平会传 False
        # （确认已经在上一步的对话里做过）
        if not self._moves:
            QMessageBox.information(self, "提示", "没有需要调整的卡片。"); return
        if confirm and QMessageBox.question(
                self, "确认",
                "确定修改 %d 张卡的到期日吗？\n\n"
                "写入走 Anki 原生「设置到期日」；FSRS 开启时 Anki 会自行同步调整卡片间隔，"
                "这是官方行为。可在撤销历史里回滚。" % len(self._moves),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return
        self._apply_source = "manual" if confirm else "auto"
        moves = list(self._moves)
        plan_today = self._last.get("today") if self._last else None
        snap = (self._last.get("snap") or {}) if self._last else {}
        if plan_today is None:
            QMessageBox.critical(self, "错误", "无法标定今天，请重新模拟后再应用。")
            return
        # 模拟时处于暂停状态的卡写完要补回暂停（setDueDate 会把它们放回复习队列）
        suspended = [int(c) for c, _, _ in moves
                     if (snap.get(c) or {}).get("suspended")]
        # 主线程读当前 Anki 日界（后台不能碰 mw.col），读不到再让后台回退探测
        now_hint, anchor_hint = anki_day_info()

        def apply_moves():
            # 写入前重新标定：窗口开着跨过 Anki 日界时，旧方案的相对天数会整体错一天
            now = now_hint if now_hint is not None else calibrate_today(anchor_hint)
            if now is None:
                raise RuntimeError("无法标定今天，请重新模拟后再应用。")
            if int(now) != int(plan_today):
                raise RuntimeError(
                    "Anki 日界已变化（方案基于 %s，当前 %s），请重新模拟后再应用。"
                    % (plan_today, now))
            # 核对卡片快照：模拟后若被复习/暂停/埋藏/删除，旧方案基准已失效，拦截写入
            ids = [int(c) for c, _, _ in moves]
            current, blocked_now = {}, set()
            for part in chunks(ids, CHUNK_SIZE):
                for info in (ac("cardsInfo", cards=part) or []):
                    # 已删除的卡返回空对象：跳过即可，后面按「不存在」拦截
                    if not isinstance(info, dict) or info.get("cardId") is None:
                        continue
                    cid = int(info["cardId"])
                    if "due" in info:
                        current[cid] = int(info["due"])
                    try:
                        if int(info.get("queue") or 0) < 0:
                            blocked_now.add(cid)
                    except (TypeError, ValueError):
                        pass
            for q in ("is:suspended", "is:buried"):
                try:
                    blocked_now |= set(find(q))
                except Exception:
                    pass
            stale = [c for c, old, _ in moves if c in current and current[c] != int(old)]
            missing = [c for c in ids if c not in current]
            state_changed = []
            for c, _, _ in moves:
                old_state = snap.get(c) or {}
                if bool(old_state.get("blocked")) != (c in blocked_now):
                    state_changed.append(c)
            if stale or missing or state_changed:
                raise RuntimeError(
                    "有 %d 张卡到期日已变化、%d 张卡已不存在、%d 张卡暂停/埋藏状态已变化，"
                    "请重新模拟后再应用。" % (len(stale), len(missing), len(state_changed)))
            return write_due([(c, n) for c, _, n in moves], now, suspended)

        self._write_busy = True
        self._set_enabled(False)
        self._status("正在写入 %d 张卡…" % len(moves))
        run_bg(apply_moves,
               lambda ok, result: self._after_write(ok, result, moves, "应用", suspended),
               owner=self)

    def on_undo(self):
        if self.combo_undo.currentIndex() <= 0:
            return
        label = self.combo_undo.currentText()
        if QMessageBox.question(
                self, "确认回滚",
                "确定回滚批次：%s\n\n将按记录把到期日改回写入前。" % label,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return
        bid = label.split(" ")[0]
        today_hint, anchor_hint = anki_day_info()

        def load_and_rollback():
            logs = load_all_logs()
            empty = {"logs": logs, "moves": None, "write": None}
            for e in logs:
                if not isinstance(e, dict):
                    continue
                if e.get("id") == bid and not e.get("rolled_back"):
                    moves = e.get("moves", [])
                    if not isinstance(moves, list) or not moves:
                        return empty
                    if not all(isinstance(m, (list, tuple)) and len(m) >= 2
                               for m in moves):
                        raise RuntimeError("该批次记录损坏，无法安全回滚。")
                    # 回滚可能发生在隔天，必须按「当前今天」重新标定，
                    # 才能把日志里的绝对 due 正确换算成 setDueDate 的相对天数
                    today = today_hint if today_hint is not None else calibrate_today(anchor_hint)
                    if today is None:
                        raise RuntimeError("回滚时无法标定今天。")
                    sus = e.get("suspended")
                    sus = sus if isinstance(sus, list) else []
                    res = write_due([(m[0], m[1]) for m in moves], today, sus)
                    stuck = sorted(set(res["failed"]) | set(res["unknown"]))
                    e["rollback_failed"] = stuck
                    # 有失败或结果未知就留在撤销历史里允许重试；全成功才标记已回滚
                    if not stuck:
                        e["rolled_back"] = True
                    return {"logs": logs, "moves": moves, "write": res}
            return empty

        self._write_busy = True
        self._set_enabled(False)
        self._status("正在回滚…")
        run_bg(load_and_rollback, self._after_rollback, owner=self)

    def _after_write(self, ok, result, moves, title, suspended=()):
        if not ok:
            self._write_busy = False
            self._set_enabled(True)
            self._status("写入失败")
            QMessageBox.critical(self, "错误", "写入失败：%s" % result)
            return
        failed_set = set(result["failed"])
        unknown_set = set(result["unknown"]) - failed_set
        warnings = list(result["warnings"])
        error = result["error"]
        # 结果未知的卡可能已经写进去了，必须记进回滚日志；失败卡确定没动过
        success = [m for m in moves if int(m[0]) not in failed_set]
        err = len(failed_set)
        if not success:
            self._finish_action(title, 0, err, warnings, error)
            return
        if unknown_set:
            warnings.append("有 %d 张卡写入结果未知（连接异常），已一并记入撤销日志，可回滚核对。"
                            % len(unknown_set))
        success_ids = {int(m[0]) for m in success}

        # 微秒 + 序号，避免同一秒连续应用时批次 id 撞车
        global _batch_seq
        _batch_seq += 1
        batch_id = "%s_%04d" % (datetime.now().strftime("%Y%m%d_%H%M%S_%f"),
                                _batch_seq % 10000)
        entry = {"id": batch_id,
                 "time": datetime.now().isoformat(),
                 "moves": [list(m) for m in success],
                 "failed": sorted(failed_set),
                 "unknown": sorted(unknown_set),
                 "suspended": [int(c) for c in suspended if int(c) in success_ids],
                 "source": self._apply_source,
                 "rolled_back": False}
        limit = self._history_limit()

        def save():
            cur = load_all_logs()
            cur.append(entry)
            return persist_logs(cur[-limit:])

        self._status("正在保存撤销日志…")
        run_bg(save, lambda ok_log, logs: self._after_log_saved(
                   ok_log, logs, title, len(success) - len(unknown_set), err,
                   warnings, error, entry),
               owner=self)

    def _after_log_saved(self, ok, logs, title, count, err, warnings, error, entry=None):
        if not ok:
            # worker 已把 kept 写入本地兜底，这里只确认本次批次确实落盘
            self._write_busy = False
            self._set_enabled(True)
            path = local_log_path()
            saved = (isinstance(entry, dict) and any(
                isinstance(e, dict) and e.get("id") == entry.get("id")
                for e in load_local_logs()))
            self._status("撤销日志保存失败（已写本地兜底）" if saved else "撤销日志保存失败")
            tip = "%s %d 张卡，但撤销日志保存失败：%s" % (title, count, logs)
            if saved:
                tip += "\n已写入本地兜底：%s\n下次启动会自动并入撤销历史。" % path
            else:
                tip += "\n本地兜底也不可用，请立即手动备份集合。"
            QMessageBox.warning(self, "完成", tip)
            self.on_sim()
            return
        self._apply_undo(logs)
        self._finish_action(title, count, err, warnings, error)

    def _after_rollback(self, ok, data):
        if not ok:
            self._write_busy = False
            self._set_enabled(True)
            self._status("回滚失败")
            QMessageBox.critical(self, "错误", "回滚失败：%s" % data)
            return
        logs = (data or {}).get("logs") or []
        moves = (data or {}).get("moves")
        result = (data or {}).get("write") or write_result()
        if moves is None:
            self._write_busy = False
            self._set_enabled(True)
            self._status("就绪")
            QMessageBox.information(self, "提示", "该批次没有记录或已回滚。")
            return
        limit = self._history_limit()

        self._status("正在保存撤销日志…")
        # 回滚状态必须落本地，否则重启后批次仍显示未回滚，会被重复回滚
        run_bg(lambda: persist_logs(logs[-limit:]),
               lambda ok_log, kept: self._after_rollback_log_saved(
                   ok_log, kept, moves, result),
               owner=self)

    def _after_rollback_log_saved(self, ok, logs, moves, result):
        if not ok:
            # worker 已把回滚状态写本地兜底，避免重启后重复回滚
            self._write_busy = False
            self._set_enabled(True)
            path = local_log_path()
            local = load_local_logs()
            saved = any(isinstance(e, dict) and e.get("rolled_back")
                        for e in local)
            self._status("撤销日志保存失败（已写本地兜底）" if saved else "撤销日志保存失败")
            tip = "回滚已执行，但撤销日志保存失败：%s" % logs
            if saved:
                tip += "\n已写入本地兜底：%s" % path
            else:
                tip += "\n本地兜底也不可用，请勿重复回滚。"
            QMessageBox.warning(self, "完成", tip)
            self.on_sim()
            return
        self._apply_undo(logs)
        # 结果未知的卡既不算成功也不算失败，单独提示，批次仍留在历史里可重试
        failed_set = set(result["failed"])
        unknown_set = set(result["unknown"]) - failed_set
        warnings = list(result["warnings"])
        if unknown_set:
            warnings.append("有 %d 张卡回滚结果未知（连接异常），可稍后重试回滚核对。"
                            % len(unknown_set))
        self._finish_action("回滚", len(moves) - len(failed_set) - len(unknown_set),
                            len(failed_set), warnings, result["error"])

    def _finish_action(self, title, count, err, warnings, error):
        self._write_busy = False
        self._set_enabled(True)
        detail = "，%d 张失败" % err if err else ""
        self._status("%s完成：%d 张成功%s" % (title, count, detail))
        head = "%s %d 张卡%s" % (title, count, detail)
        lines = [head]
        for w in (warnings or []):
            lines.extend(["", str(w)])
        if err and error:
            lines.extend(["", str(error)])
        if (warnings or (err and error)):
            QMessageBox.warning(self, "完成", "\n".join(lines))
        else:
            QMessageBox.information(self, "完成", head)
        self.on_sim()

    def closeEvent(self, event):
        self._closed = True
        # 所有本窗口发起的异步任务都作废，避免回调打到已删除的 Qt 对象
        for key in (getattr(self, "_channel", None), getattr(self, "_deck_channel", None),
                    getattr(self, "_init_channel", None)):
            if key:
                _channels.pop(key, None)
        for timer in (getattr(self, "_sim_timer", None), getattr(self, "_save_timer", None)):
            if timer is not None:
                try:
                    timer.stop()
                except Exception:
                    pass
        # 只有用户真的改过参数才保存；同步写盘保证退出不丢，但用短超时兜底，
        # 避免 AnkiConnect 卡住时关窗要等满 REQUEST_TIMEOUT 秒
        if self._settings_dirty:
            self._settings_dirty = False
            payload = self._settings_payload()
            try:
                # 不超过用户配置的全局超时，避免关窗反而等更久
                timeout = min(CLOSE_SAVE_TIMEOUT, max(1, REQUEST_TIMEOUT))
                # 在途写入可能还带着旧参数：先等它落地，再写最新快照，否则旧值会覆盖新值
                evt = getattr(self, "_save_evt", None)
                if evt is not None and not evt.is_set():
                    evt.wait(timeout)
                save_json(F_SETTINGS, payload, timeout=timeout)
            except Exception:
                pass
        super().closeEvent(event)


# ==================== 菜单 ====================
def _open(parent=None, deck_id=None, auto=False):
    try:
        FlattenDialog(parent or mw, deck_id, auto=auto).exec()
    except Exception as e:
        QMessageBox.critical(parent or mw, "复习量展平器", str(e))


_AUTO_DONE = False


def auto_start_plan(raw):
    """启动自动展平该做什么：off 不处理 / need_cap 缺上限模式 / run 拉窗口。

    只在上限削峰模式下自动执行：均摊模式会在启动时把整窗卡片重新摊一遍，
    动静太大，不该由「启动即执行」触发。设置按牌组存，这里用上次那个牌组的条目。
    """
    s = deck_settings(raw, None)
    if not s.get("auto_start"):
        return "off"
    if not s.get("auto_by_cards"):
        return "need_cap"
    return "run"


def _auto_start_tick(tries=3):
    """启动后探测设置：只有开了「启动时自动展平」才拉起窗口（内部仍要人工确认）。

    Anki-Connect 在启动早期可能还没起好，读失败就退避重试，避免静默跳过。
    """
    global _AUTO_DONE
    if _AUTO_DONE:
        return

    def work():
        ac("version")        # 探活：连不上会抛，交给下面的重试
        return load_json(F_SETTINGS, {})

    def done(ok, v):
        global _AUTO_DONE
        if not ok:
            if tries > 1:
                QTimer.singleShot(5000, lambda: _auto_start_tick(tries - 1))
            return
        _AUTO_DONE = True
        what = auto_start_plan(v)
        if what == "run":
            _open(mw, auto=True)
        elif what == "need_cap":
            QMessageBox.information(
                mw, "复习量展平器",
                "已开启「启动时自动展平」，但没有勾选「超上限即展平」，本次未执行。\n"
                "启动时自动展平只用于每日上限模式，避免启动就把窗口内的卡重新均摊。")

    run_bg(work, done, channel="auto_start")


def _setup():
    global AC_PORT, CHUNK_SIZE, REQUEST_TIMEOUT
    global HISTORY_LIMIT_DEFAULT, HISTORY_LIMIT_MAX, _MENU_ADDED
    try:
        cfg = mw.addonManager.getConfig(ADDON) or {}
        AC_PORT = int(cfg.get("anki_connect_port", AC_PORT))
        CHUNK_SIZE = max(1, int(cfg.get("chunk_size", CHUNK_SIZE)))
        REQUEST_TIMEOUT = max(1, int(cfg.get("request_timeout_sec", REQUEST_TIMEOUT)))
        HISTORY_LIMIT_DEFAULT = max(1, int(cfg.get("history_limit_default",
                                                 HISTORY_LIMIT_DEFAULT)))
        HISTORY_LIMIT_MAX = max(HISTORY_LIMIT_DEFAULT,
                                int(cfg.get("history_limit_max", HISTORY_LIMIT_MAX)))
        DEFAULTS["history_limit"] = HISTORY_LIMIT_DEFAULT
    except Exception:
        pass
    if _MENU_ADDED:
        return
    _MENU_ADDED = True
    act = QAction("复习量展平器...", mw)
    act.triggered.connect(lambda: _open(mw))
    mw.form.menuTools.addAction(act)
    try:
        from aqt import gui_hooks
        def _deck_menu(menu, did):
            a = QAction("展平本牌组...", menu)
            a.triggered.connect(lambda: _open(mw, did))
            menu.addAction(a)
        gui_hooks.deck_browser_will_show_options_menu.append(_deck_menu)
    except Exception:
        pass
    # 启动自动展平：等主界面与 Anki-Connect 就绪后再去问设置，失败会自己重试
    try:
        QTimer.singleShot(6000, _auto_start_tick)
    except Exception:
        pass


addHook("profileLoaded", _setup)
