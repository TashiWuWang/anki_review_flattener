# -*- coding: utf-8 -*-
"""复习量展平器 桩件测试：假 aqt / anki.hooks + 假 AnkiConnect。

不依赖真实 Anki，也不会碰到用户集合：`ac` 默认换成抛错哨兵，
测试里必须显式注入假实现。

用法：python tests/test_flattener.py（或 pytest tests）
"""
import importlib.util
import os
import shlex
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "__init__.py")
TODAY = 20000


# ---------------- 假 Qt ----------------
def _install_stubs():
    aqt = types.ModuleType("aqt")
    qt = types.ModuleType("aqt.qt")

    class _Dummy(object):
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            return _Dummy()

        def __call__(self, *a, **k):
            return _Dummy()

    for name in ("QDialog", "QVBoxLayout", "QHBoxLayout", "QLabel", "QComboBox",
                 "QPushButton", "QCheckBox", "QSpinBox", "QTableWidget", "QHeaderView",
                 "QTableWidgetItem", "QStyledItemDelegate", "QStyleOptionViewItem",
                 "QTextDocument", "QTimer", "QMessageBox", "QWidget", "QApplication",
                 "Qt"):
        setattr(qt, name, type(name, (_Dummy,), {}))

    class QDialog(_Dummy):
        def exec(self):
            return 0

    qt.QDialog = QDialog
    qt.QMessageBox = type("QMessageBox", (_Dummy,), {
        "StandardButton": type("SB", (_Dummy,), {"Yes": 1, "No": 0}),
        "information": staticmethod(lambda *a, **k: None),
        "warning": staticmethod(lambda *a, **k: None),
        "critical": staticmethod(lambda *a, **k: None),
        "question": staticmethod(lambda *a, **k: 0),
    })
    aqt.qt = qt
    aqt.mw = _Dummy()

    anki = types.ModuleType("anki")
    hooks = types.ModuleType("anki.hooks")
    hooks.addHook = lambda *a, **k: None
    anki.hooks = hooks

    sys.modules["aqt"] = aqt
    sys.modules["aqt.qt"] = qt
    sys.modules["anki"] = anki
    sys.modules["anki.hooks"] = hooks


def load_mod():
    _install_stubs()
    spec = importlib.util.spec_from_file_location("rf", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def _forbidden(action, *, timeout=None, **params):
        raise AssertionError("测试未注入假 ac，拒绝真实请求：%s" % action)
    mod.ac = _forbidden          # 防止误打到用户真实的 AnkiConnect
    return mod


# ---------------- 假卡片库 ----------------
class Card(object):
    def __init__(self, cid, due, queue=2, ctype=2, deck="默认", interval=10):
        self.cid, self.due, self.queue, self.ctype = cid, due, queue, ctype
        self.deck, self.interval = deck, interval


class FakeAC(object):
    def __init__(self, cards):
        self.cards = {c.cid: c for c in cards}
        self.calls = []
        self.deleted_on_info = set()   # cardsInfo 时返回空对象的卡
        self.reject_negative = True

    # --- 搜索 ---
    def _match(self, c, q):
        for tok in shlex.split(q):
            neg = tok.startswith("-")
            t = tok[1:] if neg else tok
            if t == "*":
                ok = True
            elif t == "is:review":
                ok = c.ctype == 2
            elif t == "is:suspended":
                ok = c.queue == -1
            elif t == "is:buried":
                ok = c.queue == -3
            elif t.startswith("prop:due<="):
                n = int(t.split("<=")[1])
                ok = c.queue >= 0 and (c.due - TODAY) <= n   # 实测：prop:due 不含暂停/埋藏
            elif t.startswith("prop:due="):
                n = int(t.split("=")[1])
                ok = c.queue >= 0 and (c.due - TODAY) == n
            elif t.startswith("deck:"):
                name = t[len("deck:"):]
                ok = c.deck == name or c.deck.startswith(name + "::")
            else:
                raise AssertionError("未支持的查询片段: %r" % t)
            if ok == neg:
                return False
        return True

    def _info(self, c):
        return {"cardId": c.cid, "due": c.due, "queue": c.queue, "type": c.ctype,
                "deckName": c.deck, "interval": c.interval, "reps": 3, "lapses": 0,
                "left": 0, "mod": 0, "flags": 0}

    def __call__(self, action, *, timeout=None, **params):
        self.calls.append((action, params))
        if action == "findCards":
            return [c.cid for c in self.cards.values() if self._match(c, params["query"])]
        if action == "cardsInfo":
            out = []
            for cid in params["cards"]:
                cid = int(cid)
                if cid in self.deleted_on_info or cid not in self.cards:
                    out.append({})          # 真实 AnkiConnect 的行为
                else:
                    out.append(self._info(self.cards[cid]))
            return out
        if action == "getReviewsOfCards":
            return {str(cid): [{"id": 1700000000000, "ease": 3, "ivl": 10}]
                    for cid in params["cards"]}
        if action == "setDueDate":
            days = int(params["days"])
            if self.reject_negative and days < 0:
                raise RuntimeError("InvalidInput: %s" % params["days"])
            cids = [int(c) for c in params["cards"]]
            missing = [c for c in cids if c not in self.cards]
            if missing:
                raise RuntimeError("cards were not found: %s" % missing)
            for c in cids:
                card = self.cards[c]
                card.due = TODAY + days
                card.queue = 2          # 实测：暂停/埋藏写 due 后会被激活
            return None
        if action == "suspend":
            for c in [int(x) for x in params["cards"]]:
                self.cards[c].queue = -1
            return None
        if action == "multi":
            out = []
            for _ in params["actions"]:
                out.append({"error": "Use native scheduling commands for protected state."})
            return out
        if action == "deckNamesAndIds":
            names = {}
            for c in self.cards.values():
                names[c.deck] = abs(hash(c.deck)) % 10 ** 10
            return names
        if action == "retrieveMediaFile":
            return False
        if action == "storeMediaFile":
            self.media = getattr(self, "media", {})
            self.media[params["filename"]] = params["data"]
            return params["filename"]
        raise AssertionError("未支持的 action: %s" % action)


def card_set():
    cards = []
    base = TODAY
    # 主牌组 A：今天 3 张 + 未来若干，共 13 张
    for i in range(3):
        cards.append(Card(1 + i, base, deck="A"))
    for i in range(10):
        cards.append(Card(10 + i, base + 1 + i % 4, deck="A"))
    # 子牌组 A::Sub：8 张
    for i in range(8):
        cards.append(Card(30 + i, base + 1 + i % 3, deck="A::Sub"))
    # 暂停的复习卡（A 与 A::Sub 各一张），额度应把它们纳入
    cards.append(Card(50, base + 2, queue=-1, deck="A"))
    cards.append(Card(51, base + 3, queue=-1, deck="A::Sub"))
    # 暂停但超出窗口
    cards.append(Card(52, base + 40, queue=-1, deck="A"))
    # 暂停的非复习卡（新卡）——不能动
    cards.append(Card(53, base + 1, queue=-1, ctype=0, deck="A"))
    # 埋藏卡——始终排除
    cards.append(Card(54, base + 2, queue=-3, deck="A"))
    # 其它牌组，不应被 deck:"A" 选中
    cards.append(Card(60, base, deck="B"))
    return cards


def plan(ac, mod, **kw):
    mod.ac = ac
    return mod.compute_plan("A", 5, today=TODAY, anchor_date=None, **kw)


def check_one_day_gap(rows, label):
    for name, dr in rows.items():
        gap = max(dr["new"]) - min(dr["new"])
        assert gap <= 1, "%s/%s 每日数量差 %d > 1: %s" % (label, name, gap, dr["new"])


def test_default_excludes_suspended():
    ac = FakeAC(card_set())
    mod = load_mod()
    r = plan(ac, mod, include_suspended=False)
    ids = {c for c, _, _ in r["moves"]}
    assert 50 not in ids and 51 not in ids and 53 not in ids and 54 not in ids
    assert r["diag"]["non_review"] == 0 and r["diag"]["susp_found"] == 0
    assert all(not v["suspended"] for v in r["snap"].values())
    check_one_day_gap(r["deck_rows"], "默认")
    print("OK 默认路径：排除暂停/埋藏，%d 张待调整" % len(r["moves"]))


def test_include_suspended():
    ac = FakeAC(card_set())
    mod = load_mod()
    r = plan(ac, mod, include_suspended=True)
    d = r["diag"]
    assert d["susp_found"] == 4, d["susp_found"]        # 50/51/52/53 都是 is:suspended
    assert d["non_review"] == 1, d["non_review"]        # 53 新卡被剔除
    assert d["susp_out"] == 1, d["susp_out"]            # 52 超出窗口
    assert 50 in r["snap"] and r["snap"][50]["suspended"]
    assert 51 in r["snap"] and r["snap"][51]["suspended"]
    assert 53 not in r["snap"] and 54 not in r["snap"]
    check_one_day_gap(r["deck_rows"], "含暂停")
    print("OK 含暂停：纳入 2 张暂停复习卡，剔除 %d 张非复习 / %d 张超窗"
          % (d["non_review"], d["susp_out"]))


def test_write_due_restores_suspend():
    ac = FakeAC(card_set())
    mod = load_mod()
    r = plan(ac, mod, include_suspended=True)
    sus = [c for c, _, _ in r["moves"] if r["snap"][c]["suspended"]]
    res = mod.write_due([(c, n) for c, _, n in r["moves"]], TODAY, sus)
    assert not res["failed"] and not res["unknown"], res
    for cid in sus:
        assert ac.cards[cid].queue == -1, (cid, ac.cards[cid].queue)
    for c, _, new in r["moves"]:
        assert ac.cards[c].due == new
    print("OK 写入：%d 张写成功，其中 %d 张暂停卡已恢复暂停" % (len(r["moves"]), len(sus)))


def test_write_due_negative_days_fallback():
    ac = FakeAC(card_set())
    mod = load_mod()
    mod.ac = ac
    res = mod.write_due([(1, TODAY - 3)], TODAY)
    assert not res["failed"] and not res["unknown"], res
    assert ac.cards[1].due == TODAY
    assert any("负天数" in w for w in res["warnings"]), res
    print("OK 负天数：降级到今天并给出提示")


def test_write_due_unknown_on_multi_error():
    ac = FakeAC(card_set())
    mod = load_mod()
    # 让 setDueDate 整批失败、multi 也异常：结果必须进 unknown 而不是被丢掉

    def boom(action, *, timeout=None, **params):
        if action == "setDueDate":
            raise RuntimeError("setDueDate 不存在")
        if action == "multi":
            raise RuntimeError("connection reset")
        return FakeAC.__call__(ac, action, timeout=timeout, **params)

    mod.ac = boom
    res = mod.write_due([(1, TODAY + 1), (2, TODAY + 1)], TODAY)
    assert not res["failed"] and res["unknown"] == [1, 2], res
    print("OK 结果未知：%d 张进入 unknown 供回滚" % len(res["unknown"]))


def test_cardsinfo_empty_object():
    ac = FakeAC(card_set())
    mod = load_mod()
    ac.deleted_on_info = {1, 2, 3}
    r = plan(ac, mod, include_suspended=False)
    # 查询时卡还在（found = 主牌组 13 + 子牌组 8，暂停/埋藏已被排除），
    # cardsInfo 才返回空对象，不能整批 KeyError
    assert r["diag"]["found"] == 21, r["diag"]["found"]
    assert all(c not in r["snap"] for c in (1, 2, 3))
    assert r["total"] < r["diag"]["found"], (r["total"], r["diag"]["found"])
    print("OK cardsInfo 空对象：%d 张已删除卡按缺失剔除" % len(ac.deleted_on_info))


def test_all_ids_from_suspended_only():
    """只有暂停卡、没有激活卡时，也不能直接返回空方案。"""
    cards = [Card(70, TODAY + 1, queue=-1, deck="A"),
             Card(71, TODAY + 2, queue=-1, deck="A")]
    ac = FakeAC(cards)
    mod = load_mod()
    r = plan(ac, mod, include_suspended=True)
    assert r["total"] == 2, r["total"]
    assert r["diag"]["susp_found"] == 2, r["diag"]["susp_found"]
    # 方案里只允许出现这两张暂停卡，不能被别的 id 混进来
    assert {c for c, _, _ in r["moves"]} <= {70, 71}, r["moves"]
    print("OK 仅暂停卡：方案包含 %d 张" % r["total"])


def test_rollback_roundtrip():
    """模拟一次写入 + 回滚：到期日与暂停状态都要回来。"""
    ac = FakeAC(card_set())
    mod = load_mod()
    r = plan(ac, mod, include_suspended=True)
    sus = [c for c, _, _ in r["moves"] if r["snap"][c]["suspended"]]
    mod.write_due([(c, n) for c, _, n in r["moves"]], TODAY, sus)
    # 回滚：把记录里的旧 due 写回去（隔天回滚同理）
    orig = [(c, old) for c, old, _ in r["moves"]]
    res = mod.write_due(orig, TODAY, sus)
    assert not res["failed"] and not res["unknown"], res
    for c, old, _ in r["moves"]:
        assert ac.cards[c].due == old
    for cid in sus:
        assert ac.cards[cid].queue == -1
    print("OK 回滚：%d 张到期日复原，暂停状态保持" % len(orig))


def test_persist_logs_fallback():
    """主日志写成功要清空兜底；写失败要落兜底并抛出，交给回调提示。"""
    mod = load_mod()
    calls = {"main": 0, "local": []}

    def ok_save(filename, obj, *, timeout=None):
        calls["main"] += 1

    def fail_save(filename, obj, *, timeout=None):
        raise RuntimeError("media 不可用")

    mod.save_json = ok_save
    mod.save_local_logs = lambda logs: calls["local"].append(list(logs))
    kept = [{"id": "b1"}]
    assert mod.persist_logs(kept) is kept
    assert calls["main"] == 1 and calls["local"] == [[]], calls

    mod.save_json = fail_save
    try:
        mod.persist_logs(kept)
    except RuntimeError:
        pass
    else:
        raise AssertionError("主日志失败必须抛出，否则界面不会提示")
    assert calls["local"][-1] == kept, calls
    print("OK 日志落盘：失败落本地兜底，成功清空兜底")


# ---------------- 每日上限（只削峰，不提前） ----------------
def cap_set(pile, later=(0, 0, 0)):
    """pile 张全挤在 TODAY+1，later 是随后每天的张数。"""
    cards, cid = [], 1000
    for _ in range(pile):
        cards.append(Card(cid, TODAY + 1, deck="A"))
        cid += 1
    for k, n in enumerate(later, start=2):
        for _ in range(n):
            cards.append(Card(cid, TODAY + k, deck="A"))
            cid += 1
    return cards


def test_cap_shifts_without_pulling_earlier():
    ac = FakeAC(cap_set(20, later=(2, 0, 0)))
    mod = load_mod()
    r = plan(ac, mod, cards_per_day=5)
    d = r["diag"]
    # 20 张挤在今天+1：每天只留 5 张，其余顺延到后面的空档
    assert r["new_c"] == [5, 5, 5, 5, 2], r["new_c"]
    assert sum(r["new_c"]) == r["total"] == 22
    # cap_carried 按卡去重：20 张里留下 5 张，15 张被推迟（别按人次累计）
    assert d["cap_carried"] == 15 and d["cap_overflow"] == 0, d
    # 上限模式的底线：任何卡的新到期日都不早于原到期日
    for cid, old, new in r["moves"]:
        assert new >= old, "上限模式把卡提前了：%s %s -> %s" % (cid, old, new)
    print("OK 上限顺延：22 张排成 %s，推迟 %d 张，无提前"
          % (r["new_c"], d["cap_carried"]))


def test_cap_overflow_piles_on_last_day():
    ac = FakeAC(cap_set(40))
    mod = load_mod()
    mod.ac = ac
    r = mod.compute_plan("A", 3, today=TODAY, anchor_date=None, cards_per_day=5)
    # 容量只有 15 张：前 14 张按上限排，剩下 25 张压到最后一天
    assert r["new_c"][:2] == [5, 5], r["new_c"]
    assert r["new_c"][2] == 30, r["new_c"]
    assert r["diag"]["cap_overflow"] == 25, r["diag"]
    print("OK 上限装不下：余量 %d 张压到最后一天" % r["diag"]["cap_overflow"])


def test_cap_noop_when_under_limit():
    ac = FakeAC(cap_set(3, later=(3, 3, 3)))
    mod = load_mod()
    r = plan(ac, mod, cards_per_day=10)
    assert r["new_c"] == [3, 3, 3, 3, 0], r["new_c"]
    assert r["diag"]["cap_carried"] == 0 and r["diag"]["cap_overflow"] == 0
    assert r["moves"] == [], "没有日期超上限时不应改动任何卡"
    print("OK 上限未触发：每天 3 张低于上限 10 张，方案为空")


def test_cap_scale_front_loaded():
    """贴近真实场景：476 张集中在头几天，上限 25、窗口 30 天。"""
    day_counts = [120, 100, 80, 60, 50, 30, 20, 10, 4, 2]
    decks = ["A::03 中药", "A::04 方剂", "A::05 针灸"]
    cards, cid = [], 5000
    for k, n in enumerate(day_counts, start=1):
        for j in range(n):
            cards.append(Card(cid, TODAY + k, deck=decks[j % 3]))
            cid += 1
    assert len(cards) == 476
    ac = FakeAC(cards)
    mod = load_mod()
    mod.ac = ac
    r = mod.compute_plan("A", 30, today=TODAY, anchor_date=None, cards_per_day=25)
    d = r["diag"]
    assert r["total"] == 476 == sum(r["new_c"]), (r["total"], sum(r["new_c"]))
    # 除窗口装不下被压到的最后一天，每天都不能超过上限
    assert max(r["new_c"][:-1]) <= 25, r["new_c"]
    assert d["cap_overflow"] == 0, d
    assert sum(r["old_c"]) + r["overdue"] == sum(r["new_c"])
    for c, old, new in r["moves"]:
        assert new >= old, "上限模式把卡提前了：%s %s -> %s" % (c, old, new)
    for name, dr in r["deck_rows"].items():
        assert sum(dr["old"]) + dr["overdue"] == sum(dr["new"]), name
    print("OK 上限大样本：476 张排成 %s（前 6 天）" % r["new_c"][:6])


def test_auto_start_plan_gate():
    """启动自动展平只在上限模式下执行，避免启动时整窗均摊。"""
    mod = load_mod()
    assert mod.auto_start_plan({}) == "off"
    assert mod.auto_start_plan({"auto_start": True}) == "need_cap"
    assert mod.auto_start_plan({"auto_start": True, "auto_by_cards": True}) == "run"
    assert mod.auto_start_plan(None) == "off"
    print("OK 启动闸门：未开启 off / 缺上限 need_cap / 齐备 run")


def test_ask_auto_apply_confirms_once():
    """启动自动展平：确认框点「是」→ 直接写入，不再弹第二次确认。"""
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg._status = lambda t: None
    dlg._last = {"moves": [(1, TODAY, TODAY + 1)], "cards_per_day": 25}
    got = {}
    dlg.on_apply = lambda **kw: got.update(kw)
    mod.QMessageBox.question = staticmethod(
        lambda *a, **k: mod.QMessageBox.StandardButton.Yes)
    dlg._ask_auto_apply()
    assert got == {"confirm": False}, got
    print("OK 启动展平：确认后走无二次确认的写入")


def test_ask_auto_apply_skips_when_empty():
    """没有卡需要调整时不打扰写入，直接说明并关窗。"""
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg._status = lambda t: None
    dlg._last = {"moves": [], "cards_per_day": 25}
    state = {"closed": False, "applied": False}
    dlg.close = lambda: state.update(closed=True)
    dlg.on_apply = lambda **kw: state.update(applied=True)
    mod.QMessageBox.information = staticmethod(lambda *a, **k: None)
    dlg._ask_auto_apply()
    assert state["closed"] and not state["applied"], state
    print("OK 启动展平：无调整时只说明不写入")


def test_auto_start_setting_persists():
    """启动开关要能持久化（默认关闭）。"""
    mod = load_mod()
    assert mod.sanitize_settings({"auto_start": 1})["auto_start"] is True
    assert mod.sanitize_settings({})["auto_start"] is False
    print("OK 启动开关：可持久化，默认关闭")


def test_apply_source_tag_in_log():
    mod = load_mod()
    dlg = make_dialog(mod)
    logs = [{"id": "b1", "time": "2026-12-26T09:00:00", "moves": [[1, 2, 3]],
             "source": "auto"},
            {"id": "b2", "time": "2026-12-26T10:00:00", "moves": [[4, 5, 6]]}]
    dlg._apply_undo(logs)
    texts = [t for t, _ in dlg.combo_undo.items]
    assert any("自动" in t for t in texts), texts
    assert any("手动" in t for t in texts), texts
    print("OK 撤销历史：批次带自动/手动标签")


def test_undo_list_newest_first():
    """回滚批次按日期倒序：最新在最上面；已回滚的不占显示位。"""
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg._history_limit = lambda: 3
    logs = [{"id": "old", "time": "2026-12-20T09:00:00", "moves": [[1, 2]]},
            {"id": "mid", "time": "2026-12-24T09:00:00", "moves": [[3, 4]]},
            {"id": "done", "time": "2026-12-26T08:00:00", "moves": [[5, 6]],
             "rolled_back": True},
            {"id": "new", "time": "2026-12-25T09:00:00", "moves": [[7, 8]]}]
    dlg._apply_undo(logs)
    texts = [t for t, _ in dlg.combo_undo.items]
    body = texts[1:]
    assert "done" not in " ".join(body), body
    assert [t.split(" ")[0] for t in body] == ["new", "mid", "old"], body
    print("OK 撤销列表：按日期倒序，回滚过的不占位")


def test_load_all_logs_sorted_ascending():
    """本地兜底批次是追加在末尾的，合并后必须按时间升序，裁剪「最后 N 条」才准。"""
    mod = load_mod()
    mod.load_json = lambda name, default: [
        {"id": "a", "time": "2026-12-24T09:00:00"}]
    mod.load_local_logs = lambda: [{"id": "b", "time": "2026-12-26T09:00:00"}]
    ids = [e["id"] for e in mod.load_all_logs()]
    assert ids == ["a", "b"], ids
    assert [e["id"] for e in mod.load_all_logs()[-1:]] == ["b"]
    print("OK 日志合并：按时间升序，取最后 N 条拿到的是最新批次")


# ---------------- 按牌组存设置 ----------------
def test_store_migrates_legacy_flat_settings():
    """旧版是一份扁平设置，读到时必须迁移成「上次那个牌组」的条目。"""
    mod = load_mod()
    legacy = {"window_days": 30, "daily_cap": 25, "target_deck": "01 必背",
              "auto_by_cards": True}
    store = mod.normalize_store(legacy)
    assert store["v"] == mod.SETTINGS_V
    assert store["last_deck"] == "01 必背", store
    s = mod.deck_settings(store, "01 必背")
    assert s["window_days"] == 30 and s["daily_cap"] == 25 and s["auto_by_cards"] is True, s
    # 脏数据不能炸
    assert mod.normalize_store(None)["decks"] == {}
    assert mod.normalize_store({"decks": {"A": "坏值"}})["decks"] == {}
    print("OK 设置迁移：扁平旧格式 → 按牌组条目")


def test_deck_settings_independent():
    """两个牌组各存各的，互不覆盖；写入时顺手记住最后用的牌组。"""
    mod = load_mod()
    store = mod.normalize_store({})
    store = mod.put_deck_settings(store, "01 必背", {"window_days": 30, "daily_cap": 25})
    store = mod.put_deck_settings(store, "A::03 中药", {"window_days": 5, "daily_cap": 3})
    assert store["last_deck"] == "A::03 中药", store["last_deck"]
    a = mod.deck_settings(store, "01 必背")
    b = mod.deck_settings(store, "A::03 中药")
    c = mod.deck_settings(store, "")          # 全部牌组没存过 → 默认值
    assert (a["window_days"], a["daily_cap"]) == (30, 25), a
    assert (b["window_days"], b["daily_cap"]) == (5, 3), b
    assert (c["window_days"], c["daily_cap"]) == (mod.DEFAULTS["window_days"],
                                                  mod.DEFAULTS["daily_cap"]), c
    # 越界值按 clamp 存
    store = mod.put_deck_settings(store, "X", {"daily_cap": 99999, "window_days": 0})
    s = mod.deck_settings(store, "X")
    assert s["daily_cap"] == mod.CARDS_PER_DAY_MAX and s["window_days"] == 1, s
    print("OK 按牌组设置：各存一份，互不影响")


def test_new_deck_gets_visible_depth():
    """没存过设置的深层牌组，要给一个能看见自己的牌组深度。"""
    mod = load_mod()
    store = mod.normalize_store({})
    s = mod.deck_settings(store, "A::B::C")
    assert s["deck_depth"] == mod.deck_level("A::B::C") == 3, s
    assert s["target_deck"] == "A::B::C"
    print("OK 新牌组：深度自动放到能看见它的层级")


def test_auto_start_reads_last_deck_entry():
    """启动自动展平要看「上次那个牌组」的条目，不能只看顶层。"""
    mod = load_mod()
    store = mod.normalize_store({"v": 2, "last_deck": "01 必背", "decks": {
        "": {"auto_start": False},
        "01 必背": {"auto_start": True, "auto_by_cards": True}}})
    assert mod.auto_start_plan(store) == "run"
    store = mod.put_deck_settings(store, "01 必背",
                                  {"auto_start": True, "auto_by_cards": False})
    assert mod.auto_start_plan(store) == "need_cap"
    store = mod.put_deck_settings(store, "01 必背", {"auto_start": False,
                                                     "auto_by_cards": True})
    assert mod.auto_start_plan(store) == "off"
    print("OK 启动判断：按上次牌组的条目决定")


def test_deck_switch_saves_then_loads():
    """切牌组：先把旧牌组的改动落盘，再载入新牌组的设置。"""
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg._store = mod.normalize_store({"v": 2, "last_deck": "A", "decks": {
        "A": {"window_days": 30, "daily_cap": 25},
        "B": {"window_days": 5, "daily_cap": 3}}})
    dlg.combo_deck.addItem("全部牌组", "")
    dlg.combo_deck.addItem("A", "A")
    dlg.combo_deck.addItem("B", "B")
    dlg._decks = {"A": 1, "B": 2}     # 切牌组后要按新深度重建下拉
    order = []
    dlg._settings_dirty = True
    dlg._deck_key = "A"          # 控件里现在装的是 A 的设置（模拟初始化后的状态）
    dlg._save_settings_debounced = lambda: order.append(("save", dlg._deck_key))
    dlg._apply_widgets = lambda s: order.append(("load", s["target_deck"],
                                                 s["window_days"], s["daily_cap"]))
    dlg._changed = lambda *a, **k: None
    dlg.combo_deck.setCurrentIndex(1)
    dlg._on_deck_change()
    assert order[0] == ("save", "A"), order          # 旧牌组先落盘
    assert order[1] == ("load", "A", 30, 25), order
    assert dlg._store["last_deck"] == "A"
    dlg.combo_deck.setCurrentIndex(2)
    dlg._on_deck_change()
    assert order[2] == ("save", "A"), order
    assert order[3] == ("load", "B", 5, 3), order
    assert dlg._store["last_deck"] == "B"
    print("OK 切牌组：先存旧再载新，设置跟着牌组走")


def test_cap_overdue_goes_first():
    cards = [Card(1, TODAY - 3, deck="A"),
             Card(2, TODAY + 2, deck="A"),
             Card(3, TODAY + 3, deck="A")]
    ac = FakeAC(cards)
    mod = load_mod()
    r = plan(ac, mod, cards_per_day=1)
    new = dict((c, n) for c, _, n in r["moves"])
    # 逾期卡先占今天的空档；后面没挤到上限的卡原样不动
    assert new.get(1) == TODAY + r["start_r"], (new, r["start_r"])
    assert 2 not in new and 3 not in new, new
    assert r["new_c"] == [1, 0, 1, 1, 0], r["new_c"]
    print("OK 上限排队：逾期卡优先占最早空档，未挤压的卡不动")


def test_sanitize_daily_cap_and_legacy_key():
    mod = load_mod()
    s = mod.sanitize_settings({"daily_cap": 5000, "auto_by_cards": "true"})
    assert s["daily_cap"] == mod.CARDS_PER_DAY_MAX and s["auto_by_cards"] is True, s
    s = mod.sanitize_settings({"daily_cards": 12})      # 2.1.0 旧键名
    assert s["daily_cap"] == 12, s
    s = mod.sanitize_settings({"daily_cap": 0})
    assert s["daily_cap"] == mod.CARDS_PER_DAY_MIN, s
    s = mod.sanitize_settings(None)
    assert s["daily_cap"] == mod.DEFAULTS["daily_cap"], s
    print("OK 设置清洗：上限夹取 + 旧键 daily_cards 迁移")


class _EnSpin(object):
    def __init__(self, v):
        self.v, self.enabled = v, None

    def value(self):
        return self.v

    def setEnabled(self, b):
        self.enabled = b


def test_auto_toggle_disables_cap():
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg.spin_cards = _EnSpin(30)
    dlg.chk_auto = _Check(False)
    dlg._sync_auto_state()
    assert dlg.spin_cards.enabled is False, "未勾选展平时上限输入框应置灰"
    dlg.chk_auto = _Check(True)
    dlg._sync_auto_state()
    assert dlg.spin_cards.enabled is True
    dlg.spin_cards = _EnSpin(9999)
    assert dlg._cards_per_day() == mod.CARDS_PER_DAY_MAX
    print("OK 勾选联动：上限框随开关启用，取值夹在 1..1000")


# ---------------- 对话框纯逻辑（不建真实界面） ----------------
class _Timer(object):
    def __init__(self):
        self.starts = 0
        self.stopped = 0

    def stop(self):
        self.stopped += 1

    def start(self, ms=0):
        self.starts += 1


class _Combo(object):
    def __init__(self):
        self.items = []
        self.cur = -1

    def blockSignals(self, b):
        pass

    def clear(self):
        self.items, self.cur = [], -1

    def addItem(self, text, data=None):
        self.items.append((text, data))
        if self.cur < 0:
            self.cur = 0

    def findData(self, data):
        for i, (_, d) in enumerate(self.items):
            if d == data:
                return i
        return -1

    def findText(self, text):
        for i, (t, _) in enumerate(self.items):
            if t == text:
                return i
        return -1

    def setCurrentIndex(self, i):
        self.cur = i

    def currentData(self):
        return self.items[self.cur][1] if 0 <= self.cur < len(self.items) else None

    def currentText(self):
        return self.items[self.cur][0] if 0 <= self.cur < len(self.items) else ""


class _Spin(object):
    def __init__(self, v):
        self.v = v

    def value(self):
        return self.v


class _Check(object):
    def __init__(self, on):
        self.on = on

    def isChecked(self):
        return self.on


def make_dialog(mod):
    dlg = object.__new__(mod.FlattenDialog)
    dlg._closed = False
    dlg.objectName = lambda: ""
    dlg._settings_dirty = False
    dlg._settings_rev = 0
    dlg._save_inflight = False
    dlg._save_evt = None
    dlg._save_attempt = 0
    dlg._save_timer = _Timer()
    dlg._sim_timer = _Timer()
    dlg._deck_id = None
    dlg._decks = {}
    dlg._store = {"v": 2, "last_deck": "", "decks": {}}
    dlg._deck_key = ""
    dlg._logs = []
    dlg._history_limit = lambda: 10
    dlg.combo_deck = _Combo()
    dlg.combo_undo = _Combo()
    dlg.spin_depth = _Spin(1)
    dlg._status = lambda text: None
    dlg._snapshot = lambda: {"window_days": 7}
    return dlg


def test_changed_ignores_signal_args():
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg._changed(0)                      # 模拟 stateChanged(0)：取消勾选
    assert dlg._settings_dirty and dlg._settings_rev == 1
    assert dlg._sim_timer.starts == 1, "取消勾选必须重新模拟"
    dlg = make_dialog(mod)
    dlg._changed(0)                      # 模拟 currentIndexChanged(0)：切回全部牌组
    assert dlg._sim_timer.starts == 1
    dlg = make_dialog(mod)
    dlg._changed(resim=False)            # 内部显式不重算
    assert dlg._sim_timer.starts == 0 and dlg._settings_dirty
    print("OK 参数变化：Qt 信号参数不再吞掉 resim")


def test_settings_write_race():
    mod = load_mod()
    pending = []

    def fake_run_bg(fn, on_done=None, channel=None, owner=None):
        pending.append((fn, on_done))

    real = mod.run_bg
    mod.run_bg = fake_run_bg
    try:
        dlg = make_dialog(mod)
        dlg._changed(1)                  # 用户改了参数
        dlg._save_settings_debounced()
        assert dlg._save_inflight and not dlg._settings_dirty
        # 写盘期间用户又改了参数
        dlg._changed(1)
        assert dlg._settings_dirty and dlg._settings_rev == 2
        # 第二次触发必须被串行化挡住
        dlg._save_settings_debounced()
        assert len(pending) == 1, "在途写入期间不应发起第二次写"
        done = pending[0][1]
        done(True, None)                 # 不真跑 worker：只验证状态机
        assert not dlg._save_inflight
        assert dlg._settings_dirty, "写盘期间的新改动必须保留脏标记"
        assert dlg._save_timer.starts >= 2, "新改动要重新排队写盘"
        # 再排一次后能落干净
        dlg._save_settings_debounced()
        assert dlg._save_inflight
        pending[1][1](True, None)
        assert not dlg._settings_dirty and not dlg._save_inflight
    finally:
        mod.run_bg = real
    print("OK 设置写盘：串行化 + 写盘期间的新改动不会丢")


class _W(object):
    """控件替身：value / isChecked 同一份值，够 _snapshot 用。"""

    def __init__(self, v):
        self.v = v

    def value(self):
        return self.v

    def isChecked(self):
        return self.v

    def setValue(self, v):
        self.v = v

    def setChecked(self, v):
        self.v = v

    def setRange(self, *a):
        pass

    def setEnabled(self, b):
        pass


def test_payload_writes_into_current_deck():
    """快照必须落到「控件里装的那个牌组」，不能落到下拉的新值上。"""
    mod = load_mod()
    dlg = make_dialog(mod)
    dlg.spin_days, dlg.spin_cards = _W(30), _W(25)
    dlg.spin_depth, dlg.spin_history = _W(1), _W(10)
    dlg.chk_changes = dlg.chk_include = _W(False)
    dlg.chk_auto = dlg.chk_start = _W(False)
    dlg._snapshot = lambda: mod.FlattenDialog._snapshot(dlg)   # 用真实快照
    dlg.combo_deck = _Combo()
    dlg.combo_deck.addItem("A", "A")
    dlg._deck_key = "A"
    payload = dlg._settings_payload()
    assert payload["decks"]["A"]["daily_cap"] == 25, payload
    assert payload["last_deck"] == "A"
    # 切到 B 后控件值不同：写入只能影响 B，A 那一份要保持原样
    dlg.combo_deck.clear()
    dlg.combo_deck.addItem("B", "B")
    dlg._deck_key = "B"
    dlg.spin_cards = _W(5)
    dlg._settings_payload()
    assert dlg._store["decks"]["A"]["daily_cap"] == 25, dlg._store
    assert dlg._store["decks"]["B"]["daily_cap"] == 5, dlg._store
    print("OK 快照落盘：按当前牌组的键写，不会串到别的牌组")


def test_deck_id_resolves_once():
    """右键牌组 id → 名字只解析一次，之后重建下拉不再被改回去。"""
    mod = load_mod()
    dlg = make_dialog(mod)
    decks = {"A": 1, "A::S": 2, "B": 3}
    dlg._deck_id = 2
    assert mod.FlattenDialog._deck_name_by_id(dlg, decks, dlg._deck_id) == "A::S"
    assert mod.FlattenDialog._deck_name_by_id(dlg, decks, 99) is None
    assert mod.FlattenDialog._deck_name_by_id(dlg, decks, "坏值") is None
    # 初始化后 _deck_id 被消费掉，深度重建不会覆盖用户选择
    dlg._deck_key = "A::S"
    dlg._apply_decks(decks, "A::S")
    assert dlg.combo_deck.currentData() == "A::S", dlg.combo_deck.items
    dlg._apply_decks(decks, "")
    assert dlg.combo_deck.currentData() == "", dlg.combo_deck.items
    print("OK 右键牌组：id 只解析一次，重建下拉按传入的名字来")


def main():
    test_default_excludes_suspended()
    test_include_suspended()
    test_write_due_restores_suspend()
    test_write_due_negative_days_fallback()
    test_write_due_unknown_on_multi_error()
    test_cardsinfo_empty_object()
    test_all_ids_from_suspended_only()
    test_rollback_roundtrip()
    test_persist_logs_fallback()
    test_cap_shifts_without_pulling_earlier()
    test_cap_overflow_piles_on_last_day()
    test_cap_noop_when_under_limit()
    test_cap_overdue_goes_first()
    test_cap_scale_front_loaded()
    test_auto_start_plan_gate()
    test_store_migrates_legacy_flat_settings()
    test_deck_settings_independent()
    test_new_deck_gets_visible_depth()
    test_auto_start_reads_last_deck_entry()
    test_deck_switch_saves_then_loads()
    test_ask_auto_apply_confirms_once()
    test_ask_auto_apply_skips_when_empty()
    test_auto_start_setting_persists()
    test_apply_source_tag_in_log()
    test_undo_list_newest_first()
    test_load_all_logs_sorted_ascending()
    test_sanitize_daily_cap_and_legacy_key()
    test_auto_toggle_disables_cap()
    test_changed_ignores_signal_args()
    test_settings_write_race()
    test_payload_writes_into_current_deck()
    test_deck_id_resolves_once()
    print("\n全部通过")


if __name__ == "__main__":
    main()
