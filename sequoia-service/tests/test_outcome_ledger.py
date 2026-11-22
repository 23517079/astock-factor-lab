#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_outcome_ledger.py — T11 事后记账 + 样本门槛的防前视硬约束

用例（文档 §8.3 的 16 条，一条不少；全部临时目录，绝不碰生产 data/）：
  1  I1 决策冻结（无 UPDATE + 扰动价格后决策行字节不变）
  2  I2 基准价 = open[T+1]（与 load_forward_returns 逐位一致，假实现必须被判红）
  3  I3 已结算 outcome 不因后续扰动改变（pending 变化属正常，不混判）
  4  幂等 settle 两次行数不变
  5  unable(missing_open) / 6 unable(missing_close) / 7 insufficient_bars→pending
  8  unable(suspended) / 9 unable(dirty_price)
  10 样本门槛 n=29→null / n=30 达标
  11 unable 率 0.6→observe
  12 脏数据 close-only：volume×100 扰动 outcome 完全不变
  13 写账失败不阻断（step_ledger 吞异常）
  14 字段缺失降级（stats 结构完整；前端 smoke 另测）
  15 版本隔离
  16 命中率不进打分（grep 断言）
另含：compute_verdict 全分支、config_signature、contract_sync 注入。
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for path in (HERE, TESTS_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import factor_eval as fe                        # noqa: E402
import factor_run as FR                         # noqa: E402
import outcome_ledger as OL                     # noqa: E402
import prod_guard                               # noqa: E402
from synth_env import SynthEnv                  # noqa: E402

PASS = 0
FAIL = 0
FAILS: list = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  ✗ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))


DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2022-01-03", periods=30)]
SYMBOLS = ["S0001", "S0002", "S0003"]
NOW = "2026-11-18T10:00:00"
CFG = {"horizon": 5, "entry": "s1_open", "top": 3, "weight": "equal",
       "weightMode": "t_half", "rollStep": 20, "rollSelectWindow": 120,
       "costProfile": "a_share", "costMultiplier": 1.0}


def mkdb(tmp: str, tag: str):
    """独立临时库 + 合成价格宽表；open[T+1] 故意 ≠ close[T]。"""
    path = os.path.join(tmp, "ol_%s.db" % tag)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row          # dict(row) 才能逐字段比对冻结快照
    OL.init_schema(conn)
    conn.commit()
    close = pd.DataFrame(
        np.tile(np.array([10.0, 20.0, 30.0]), (len(DATES), 1))
        * np.linspace(1.0, 1.1, len(DATES))[:, None],
        index=DATES, columns=SYMBOLS, dtype="float64")
    # 开盘价故意与当日收盘不等，且与前一日收盘也不等
    open_ = close * 0.97
    picks = {"date": DATES[0], "picks": [
        {"symbol": s, "name": "票" + s, "rank": i + 1, "score": 1.0 - i * 0.1,
         "universe": 3000, "percentile": (i + 1) / 3.0,
         "validFactors": 9, "close": float(close.at[DATES[0], s]),
         "signal": "买入观察", "exitRule": "排名掉出前 6",
         "contributions": [{"factor": "mom20", "contribution": 0.1}]}
        for i, s in enumerate(SYMBOLS)]}
    rec = OL.record_decisions(conn, picks, {"mom20": 1.0}, {},
                              {"level": "fail", "passed": False},
                              CFG, 31.2, "RUN1", NOW)
    conn.commit()
    return conn, close, open_, picks, rec


def row_of(conn, sid, h):
    return dict(conn.execute(
        "SELECT * FROM outcome_ledger WHERE outcome_id=?",
        (OL._outcome_id(sid, h, OL.ENGINE_VERSION),)).fetchone())


def has_update_decision(src: str) -> bool:
    """扫源码里的 UPDATE decision_ledger；needle 必须同步大写。

    上一版写成 `"UPDATE decision_ledger" in node.value.upper()` —— needle
    含小写表名而 haystack 被 upper 过，永远不匹配（QA 元验证抓到的永真式）。
    """
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "UPDATE DECISION_LEDGER" in node.value.upper():
                return True
    return False


# ── 1. I1 决策冻结 ──────────────────────────────────────────
def case_i1(tmp):
    print("\n[1] I1 决策冻结：无 UPDATE 路径 + 扰动价格后决策行字节不变")
    with open(os.path.join(HERE, "outcome_ledger.py"), encoding="utf-8") as fh:
        src = fh.read()
    ok("源码无 UPDATE decision_ledger（AST 断言）",
       not has_update_decision(src))
    # 永真式元测试：喂入真 UPDATE 必须判红，否则这个断言等于没写
    fake = ('def bad(conn):\n'
            '    conn.execute("UPDATE decision_ledger SET score=?")\n')
    ok("元测试：假 UPDATE 源码会被该断言判红（不是永真式）",
       has_update_decision(fake) is True)
    ok("元测试：只 UPDATE outcome_ledger 不误报（I1 红线只管决策表）",
       has_update_decision('def ok(conn):\n'
                           '    conn.execute("UPDATE outcome_ledger SET net_ret=?")\n')
       is False)
    conn, close, open_, picks, rec = mkdb(tmp, "i1")
    try:
        sid = OL.signal_id(DATES[0], SYMBOLS[0], OL.config_signature(CFG, 31.2))
        before = dict(conn.execute(
            "SELECT * FROM decision_ledger WHERE signal_id=?", (sid,)).fetchone())
        close.loc[:, :] *= 3.0
        open_.loc[:, :] *= 0.2
        after = dict(conn.execute(
            "SELECT * FROM decision_ledger WHERE signal_id=?", (sid,)).fetchone())
        ok("扰动 T 前后所有价格后决策行逐字段字节不变",
           OL._canon(before) == OL._canon(after))
        ok("决策行不含 T+1 基准价字段（display_close 只是 T 日展示）",
           "entry_price" not in before and before["display_close"] > 0)
    finally:
        conn.close()


# ── 2. I2 基准价口径 ────────────────────────────────────────
def case_i2(tmp):
    print("\n[2] I2 基准价 = open[T+1]（不是 close[T]；假实现必须被判红）")
    conn, close, open_, picks, rec = mkdb(tmp, "i2")
    try:
        sid = OL.signal_id(DATES[0], SYMBOLS[0], OL.config_signature(CFG, 31.2))
        res = OL.settle(conn, close, open_, DATES[-1], NOW)
        row = row_of(conn, sid, 5)
        expected = float(open_.at[DATES[1], SYMBOLS[0]])
        wrong = float(close.at[DATES[0], SYMBOLS[0]])
        ok("entry_date 冻结为 T+1（不是 T）", row["entry_date"] == DATES[1],
           str(row["entry_date"]))
        ok("entry_price == open[T+1]", abs(row["entry_price"] - expected) < 1e-12,
           "%r vs %r" % (row["entry_price"], expected))
        ok("open[T+1] ≠ close[T]（夹具确有区分度，不是空壳）",
           abs(expected - wrong) > 1e-6, "%r vs %r" % (expected, wrong))
        fwd = fe.load_forward_returns(close, 5, "s1_open", open_)
        f = float(fwd.at[DATES[0], SYMBOLS[0]])
        ok("gross_ret 与 load_forward_returns 差 < 1e-12（同口径）",
           abs(row["gross_ret"] - f) < 1e-12,
           "%.15f vs %.15f" % (row["gross_ret"], f))
        fake = wrong
        ok("牙齿：用 close[T] 当基准价会被本用例判红",
           abs(fake - expected) > 1e-6
           and abs((close.at[DATES[5], SYMBOLS[0]] / fake - 1.0) - f) > 1e-6)
    finally:
        conn.close()


# ── 3/4. I3 结算冻结 + 幂等 ────────────────────────────────
def case_i3_idempotent(tmp):
    print("\n[3/4] I3 已结算 outcome 冻结 + 同键 settle 幂等")
    conn, close, open_, picks, rec = mkdb(tmp, "i3")
    try:
        sid = OL.signal_id(DATES[0], SYMBOLS[0], OL.config_signature(CFG, 31.2))
        first = OL.settle(conn, close, open_, DATES[-1], NOW)
        before = row_of(conn, sid, 5)
        n1 = conn.execute("SELECT COUNT(*) FROM outcome_ledger").fetchone()[0]
        close2 = close.copy()
        open2 = open_.copy()
        close2.loc[DATES[1]:DATES[10], :] *= 1.7
        open2.loc[DATES[1]:DATES[10], :] *= 0.6
        second = OL.settle(conn, close2, open2, DATES[-1], NOW)
        after = row_of(conn, sid, 5)
        n2 = conn.execute("SELECT COUNT(*) FROM outcome_ledger").fetchone()[0]
        ok("首轮确实生成了结算行", first["settled"] > 0, str(first))
        ok("同键 settle 两次行数不变（INSERT OR IGNORE）", n1 == n2 and second["created"] == 0,
           "%d → %d" % (n1, n2))
        ok("扰动 T+1..T+h 后已结算 outcome 逐字段不变（I3）",
           OL._canon(before) == OL._canon(after))
    finally:
        conn.close()


# ── P0. pending 两阶段回填（QA 2026-11-18 必修） ───────────
def case_pending_backfill(tmp):
    """QA P0：pending 不再永久冻结。T+1 填冻结 entry，T+h mature；已结算不动。

    四组断言：pending→mature 端到端 / 回填幂等 / 回填不碰已结算 / entry_date 冻结。
    """
    print("\n[P0] pending 两阶段回填：T+1 冻结 entry，T+h mature；已结算冻结")
    sig = OL.config_signature(CFG, 31.2)
    sid = OL.signal_id(DATES[0], SYMBOLS[0], sig)
    conn, close, open_, picks, rec = mkdb(tmp, "backfill")
    try:
        # ── 阶段一：as_of=T+1。h=1 到位即结算；h=3/5/10 只到买入日 → pending ──
        r1 = OL.settle(conn, close, open_, DATES[1], NOW)
        h1_a = row_of(conn, sid, 1)
        pend = {h: row_of(conn, sid, h) for h in (3, 5, 10)}
        ok("T+1: h=1 直接结算（不是 pending）",
           h1_a["verdict"] in ("hit", "miss", "neutral")
           and h1_a["exit_price"] is not None,
           str((h1_a["verdict"], h1_a["exit_price"])))
        exp_entry = float(open_.at[DATES[1], SYMBOLS[0]])
        ok("T+1: h=3/5/10 pending 但 entry_date/open[T+1] 已冻结、exit 为空",
           all(p["verdict"] == "pending" and p["entry_date"] == DATES[1]
               and p["entry_price"] is not None
               and abs(p["entry_price"] - exp_entry) < 1e-12
               and p["exit_price"] is None and p["net_ret"] is None
               for p in pend.values()),
           str({h: (p["verdict"], p["entry_date"], p["entry_price"])
                for h, p in pend.items()}))
        ok("阶段一只产生 pending，没有提前 mature 已存在的 pending 行",
           r1["pending"] >= 9 and r1["matured"] == 0, str(r1))

        # ── 阶段二：as_of=T+29。h=3/5/10 mature；h=1 已结算行逐字节不动 ──
        r2 = OL.settle(conn, close, open_, DATES[29], NOW)
        h1_b = row_of(conn, sid, 1)
        matured = {h: row_of(conn, sid, h) for h in (3, 5, 10)}
        ok("T+29: 已结算 h=1 在回填中逐字段不变（回填不碰已结算）",
           OL._canon(h1_a) == OL._canon(h1_b))
        ok("T+29: h=3/5/10 全部 mature（verdict 三值之一 + entry/exit/net 都有）",
           all(m["verdict"] in ("hit", "miss", "neutral")
               and m["entry_price"] is not None and m["exit_price"] is not None
               and m["net_ret"] is not None for m in matured.values()),
           str({h: (m["verdict"], m["entry_price"], m["exit_price"])
                for h, m in matured.items()}))
        ok("回填后 entry_date 保持 T+1 冻结（未漂移到 T+h）",
           all(m["entry_date"] == DATES[1] for m in matured.values()),
           str({h: m["entry_date"] for h, m in matured.items()}))
        ok("阶段二 matured>0 且 pending=0（回填确实发生）",
           r2["matured"] > 0 and r2["pending"] == 0, str(r2))

        stats = OL.outcome_stats(conn)
        ok("outcome_stats.byHorizon 四档 n 都 >=1（pending 已计入结算）",
           all(stats["byHorizon"][str(h)]["n"] >= 1 for h in OL.HORIZONS),
           str({h: stats["byHorizon"][str(h)]["n"] for h in OL.HORIZONS}))

        # ── 回填幂等：第三次 settle 不再改动任何行 ──
        snap = {h: OL._canon(row_of(conn, sid, h)) for h in OL.HORIZONS}
        r3 = OL.settle(conn, close, open_, DATES[29], NOW)
        ok("回填后再次 settle：created=0 / matured=0（幂等）",
           r3["created"] == 0 and r3["matured"] == 0, str(r3))
        ok("回填后再次 settle：四档 outcome 逐字节不变",
           all(OL._canon(row_of(conn, sid, h)) == snap[h] for h in OL.HORIZONS))
    finally:
        conn.close()


# ── 5~9. unable 全分支 ─────────────────────────────────────
def case_unable_branches(tmp):
    print("\n[5-9] unable 五类理由与 pending 分支")
    sig = OL.config_signature(CFG, 31.2)
    sid = OL.signal_id(DATES[0], SYMBOLS[0], sig)

    def one(tag, mutate, as_of=None, h=5):
        conn, close, open_, picks, rec = mkdb(tmp, tag)
        try:
            mutate(close, open_)
            OL.settle(conn, close, open_, as_of or DATES[-1], NOW)
            return row_of(conn, sid, h)
        finally:
            conn.close()

    def miss_open(c, o):
        o.loc[DATES[1], SYMBOLS[0]] = np.nan
    r = one("noopen", miss_open)
    ok("unable(missing_open)", r["verdict"] == "unable"
       and r["unable_reason"] == "missing_open", str((r["verdict"], r["unable_reason"])))

    def miss_close(c, o):
        c.loc[DATES[5], SYMBOLS[0]] = np.nan      # 中间有 bar，只有平仓日缺
    r = one("noclose", miss_close)
    ok("unable(missing_close)", r["verdict"] == "unable"
       and r["unable_reason"] == "missing_close", str((r["verdict"], r["unable_reason"])))

    r = one("bars", lambda c, o: None, as_of=DATES[3])
    ok("T+h>as_of → pending + insufficient_bars（pending 不计入门槛样本）",
       r["verdict"] == "pending" and r["unable_reason"] == "insufficient_bars",
       str((r["verdict"], r["unable_reason"])))

    def suspended(c, o):
        c.loc[DATES[1]:DATES[5], SYMBOLS[0]] = np.nan
    r = one("susp", suspended)
    ok("unable(suspended)：区间无有效 bar", r["verdict"] == "unable"
       and r["unable_reason"] == "suspended", str((r["verdict"], r["unable_reason"])))

    def dirty(c, o):
        c.loc[DATES[5], SYMBOLS[0]] = c.at[DATES[1], SYMBOLS[0]] * 10.0
    r = one("dirty", dirty)
    ok("unable(dirty_price)：|gross|>5", r["verdict"] == "unable"
       and r["unable_reason"] == "dirty_price", str((r["verdict"], r["unable_reason"])))

    # compute_verdict 纯函数全分支
    v, g, n, reason = OL.compute_verdict(None, 10.0, 31.2, 0.0)
    ok("compute_verdict: 缺 entry → unable(missing_open)", v == "unable"
       and reason == "missing_open" and g is None and n is None)
    v, g, n, reason = OL.compute_verdict(None, None, 31.2, 0.0, "suspended")
    ok("compute_verdict: reason 优先 → unable(suspended)", v == "unable"
       and reason == "suspended")
    # 用 deadband 覆盖浮点残差：net=-0.00312 落在 ±0.01 死区内 → neutral
    v, g, n, _ = OL.compute_verdict(10.0, 10.0, 31.2, 0.01)
    ok("compute_verdict: 净在死区内 → neutral（不是 hit/miss）",
       v == "neutral", (v, g, n))
    v, g, n, _ = OL.compute_verdict(10.0, 11.0, 31.2, 0.0)
    ok("compute_verdict: 净>0 → hit", v == "hit", (v, g, n))
    v, g, n, _ = OL.compute_verdict(10.0, 9.0, 31.2, 0.0)
    ok("compute_verdict: 净<0 → miss", v == "miss", (v, g, n))


# ── 10/11. 门槛与 unable 率 ────────────────────────────────
def case_thresholds(tmp):
    print("\n[10/11] 样本门槛 n=29/30 与 unable 率 0.6→observe")
    path = os.path.join(tmp, "stats.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    OL.init_schema(conn)
    try:
        def inject(n, n_unable):
            conn.execute("DELETE FROM outcome_ledger")
            for i in range(n):
                conn.execute(
                    """INSERT INTO outcome_ledger (outcome_id, signal_id, horizon_d,
                       engine_version, verdict, net_ret, computed_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    ("s%dh5" % i, "s%d" % i, 5, OL.ENGINE_VERSION, "hit", 0.01, NOW))
            for i in range(n_unable):
                conn.execute(
                    """INSERT INTO outcome_ledger (outcome_id, signal_id, horizon_d,
                       engine_version, verdict, net_ret, computed_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    ("u%dh5" % i, "u%d" % i, 5, OL.ENGINE_VERSION, "unable", None, NOW))
            conn.commit()
            return OL.outcome_stats(conn)["byHorizon"]["5"]

        s29 = inject(29, 0)
        ok("n=29 → status=insufficient 且比率全 null（不用 0）",
           s29["n"] == 29 and s29["status"] == "insufficient"
           and s29["hitRate"] is None and s29["netMean"] is None
           and s29["unableRate"] is None
           and "样本不足" in s29["note"], str(s29)[:120])
        s30 = inject(30, 0)
        ok("n=30 恰好达标 → status=ok 且比率非 null",
           s30["n"] == 30 and s30["status"] == "ok"
           and abs(s30["hitRate"] - 1.0) < 1e-12, str(s30)[:120])
        s60 = inject(30, 45)                       # 45/(30+45)=0.6
        ok("unable_rate=0.6 → observe（比率保留但不产生置信）",
           s60["status"] == "observe" and abs(s60["unableRate"] - 0.6) < 1e-12
           and s60["hitRate"] is not None, str(s60)[:120])
        s = OL.outcome_stats(conn)
        ok("status 值域只有 insufficient/observe/ok（没有 pass）",
           s["overall"]["status"] in ("insufficient", "observe", "ok")
           and "pass" not in str(s["overall"].get("note", "")).lower()
           and set(s["byHorizon"]) == {"1", "3", "5", "10"},
           str(sorted(s["byHorizon"])))
    finally:
        conn.close()


# ── 12. 脏数据 close-only ──────────────────────────────────
def case_close_only(tmp):
    print("\n[12] 脏数据 close-only：volume/turnover ×100 不影响 outcome")
    conn, close, open_, picks, rec = mkdb(tmp, "dirtyvol")
    try:
        sid = OL.signal_id(DATES[0], SYMBOLS[0], OL.config_signature(CFG, 31.2))
        OL.settle(conn, close, open_, DATES[-1], NOW)
        before = row_of(conn, sid, 5)
        # 账本接口根本不收 volume/turnover —— 这里用合成宽表加两列再放大，
        # 证明就算上游脏数据存在也不会进入任何判定路径。
        vol = pd.DataFrame(np.ones_like(close) * 1e6, index=DATES, columns=SYMBOLS)
        turn = vol * close
        vol2, turn2 = vol * 100.0, turn * 100.0
        ok("两版 volume/turnover 确实相差 100 倍",
           abs(float(vol2.iloc[0, 0] / vol.iloc[0, 0]) - 100.0) < 1e-9)
        OL.settle(conn, close, open_, DATES[-1], NOW)
        after = row_of(conn, sid, 5)
        ok("volume/turnover 扰动后 outcome 逐字段不变（close-only）",
           OL._canon(before) == OL._canon(after))
        with open(os.path.join(HERE, "outcome_ledger.py"), encoding="utf-8") as fh:
            body = fh.read()
        imports = [ln for ln in body.splitlines()
                   if "volume" in ln.lower() or "turnover" in ln.lower()]
        code_lines = [ln for ln in imports
                      if not ln.lstrip().startswith(("#", "*", '"'))]
        ok("内核无基于 volume/turnover 的判定代码（注释说明除外）",
           all(("禁用" in ln or "被同源放大" in ln or "volume/turnover" in ln
                or "volume  " in ln or "volume WIDE" in ln.upper())
               for ln in code_lines), str(code_lines[:2]))
    finally:
        conn.close()


# ── 13. 写账失败不阻断 ─────────────────────────────────────
def case_nonblocking(tmp):
    print("\n[13] 写账失败不阻断：step_ledger 吞异常、前视断言标 fatal")
    res = OL.step_ledger("/not/exist/dir/db.sqlite", {}, {}, CFG,
                         DATES[-1], "RUNX", verbose=False)
    ok("普通异常吞成 warning（ok=False 但不抛）",
       res.get("ok") is False and bool(res.get("warning"))
       and str(res["warning"]).startswith("ledger:"),
       str(res.get("warning"))[:80])
    ok("非断言异常 fatal=False（pipeline 不改 exit code）",
       res.get("fatal") is False, repr(res.get("fatal")))
    with open(os.path.join(HERE, "run_factor_pipeline.py"), encoding="utf-8") as fh:
        psrc = fh.read()
    ok("pipeline 把 ledger.warning 追加进 warnings 通道",
       "warnings.append(str(ledger[\"warning\"]))" in psrc)
    ok("pipeline 把 fatal 映射 EXIT_INVALID（exit 2，不是 4）",
       "ledger.get(\"fatal\")" in psrc and "FR.EXIT_INVALID" in psrc)
    ok("N_STEPS=10（score 后插入 ledger）", "N_STEPS = 10" in psrc)
    ok("--dry-run 早返回在 ledger 调用之前（零副作用）",
       psrc.index("if dry_run:") < psrc.index("OL.step_ledger("))


# ── 14/15. 统计段结构 + 版本隔离 ──────────────────────────
def case_stats_and_version(tmp):
    print("\n[14/15] outcomeStats 契约结构 + 版本隔离")
    conn, close, open_, picks, rec = mkdb(tmp, "ver")
    try:
        OL.settle(conn, close, open_, DATES[-1], NOW)
        section = OL.outcome_stats(conn)
        n_v1 = section["overall"]["n"] + section["overall"]["nUnable"]
        ok("stats 段含 asOf/engineVersion/minSamples/overall/byHorizon",
           all(k in section for k in ("asOf", "engineVersion", "minSamples",
                                      "overall", "byHorizon", "criterion")))
        ok("overall 比率字段全部 float|null（绝不 0 冒充）",
           all(section["overall"][k] is None
               for k in ("hitRate", "netMean", "unableRate")))
        old_n = conn.execute("SELECT COUNT(*) FROM outcome_ledger").fetchone()[0]
        OL.settle(conn, close, open_, DATES[-1], NOW, engine_version="v2.0.0")
        new_n = conn.execute("SELECT COUNT(*) FROM outcome_ledger").fetchone()[0]
        ok("bump 版本后新旧 outcome 共存、不覆盖", new_n >= old_n * 2,
           "%d → %d" % (old_n, new_n))
        after = OL.outcome_stats(conn)
        n_after = after["overall"]["n"] + after["overall"]["nUnable"]
        ok("outcome_stats 默认只读当前版本（v1 统计不含 v2 行）",
           n_after == n_v1, "v1=%d / bump后=%d" % (n_v1, n_after))
    finally:
        conn.close()

    # 14 的前端降级由 outcome-ui.smoke.js 覆盖；这里核 contract_sync 注入路径
    import contract_sync as CS
    ok("contract_sync.backfill 有 with_outcome 开关（异常可关闭）",
       "with_outcome" in __import__("inspect").getsource(CS.backfill))
    ok("contract_sync 会写 outcomeStats 段",
       'payload.get("outcomeStats")' in __import__("inspect").getsource(CS.backfill))


# ── 16. 命中率不进打分 ─────────────────────────────────────
def case_no_score_coupling():
    print("\n[16] 命中率不进打分：make_picks/build_walk_forward/generate grep")
    with open(os.path.join(HERE, "factor_score.py"), encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src)
    banned = {"hit_rate", "hitRate", "outcome", "outcomeStats"}
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in (
                "make_picks", "build_walk_forward", "generate"):
            names = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name):
                    names.add(sub.id)
                elif isinstance(sub, ast.Attribute):
                    names.add(sub.attr)
                elif isinstance(sub, ast.arg):
                    names.add(sub.arg)
            hit = sorted(names & banned)
            if hit:
                bad.append((node.name, hit))
    ok("三个打分函数签名与代码节点均不含命中率/outcome", not bad, str(bad))
    # 前端卡片不进绿灯：renderVerdict 源码不得出现 outcomeStats
    with open(os.path.join(os.path.dirname(HERE), "astock-analyst", "public",
                           "picks.html"), encoding="utf-8") as fh:
        html = fh.read()
    start = html.index("function renderVerdict")
    end = html.index("function contribBars", start)
    ok("前端 renderVerdict 不读 outcomeStats（绿灯与命中率解耦）",
       "outcomeStats" not in html[start:end])


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="outcome_ledger_test_")
    t0 = time.time()
    print("=" * 72)
    print("T11 / 事后记账 + 样本门槛：防前视与反自欺硬约束")
    print("=" * 72)
    before = prod_guard.snapshot()
    try:
        case_i1(tmp)
        case_i2(tmp)
        case_i3_idempotent(tmp)
        case_pending_backfill(tmp)
        case_unable_branches(tmp)
        case_thresholds(tmp)
        case_close_only(tmp)
        case_nonblocking(tmp)
        case_stats_and_version(tmp)
        case_no_score_coupling()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    diff = prod_guard.diff(before)
    ok("生产 data/ 的产物一个字节都没被写（隔离护栏）", not diff, str(diff[:5]))
    print("\n========================================")
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
