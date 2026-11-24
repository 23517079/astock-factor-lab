#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_incremental_price_pair.py — 每日增量「两表同源同批配对」验收。

病根（为什么需要这套测试）
--------------------------
`bulk_backfill.py` 只有一条写入口：`INSERT OR REPLACE INTO stock_daily`，**完全不碰**
`stock_daily_adj`。切表之后如果每日增量还走它，行情表天天前进、计算价表原地不动，
`stock_daily_adj` 会越来越旧 —— 因子链锚在过期价格上却毫无报错。这是「静默错数」，
不是崩溃，所以只能靠测试钉住。

四条硬要求（team-lead 点名）
----------------------------
  G1 正常增量：两表新增**同一批 date**，且 `adj.close != raw.close`（量级差 > 1.5 倍）
  G2 `adjFactor` 存在且 `== hfq_close / raw_close`（容差 1e-6）
  M1 注入「只写 raw 不写 adj」→ **必须判红**
  M2 注入「adj 写成 raw 同一份数据」→ **必须判红**
  M3 `cfg.source="tencent"` + `_adj` 表存在 → `run_sync` 拒绝且**零写入**
  M4 断点续传：中途失败后重跑，只补没成的，不重抓已成的
  M5 连续 20 次网络错（10002007）→ 必须重登一次 baostock
  M6 重登 2 次后仍连续 20 次 → 中断，且不再拉取后续票（不许静默撞到底）
  M7 `_is_net_err` 只认网络错，黑名单/退市不算（否则重登=又送一次封禁探测）
  M8 进度文件 `failed` 新旧格式兼容（旧：纯票号字符串）

必红必绿的写法
--------------
G1/G2 与 M1/M2 共用**同一个** `check_pair()` 判据函数：
真源码跑出来的数据必须绿，注入 bug 的数据必须红。只有两条都成立才算「判据有牙齿」，
绝不拿手写假串充数。

全程不联网、不登 baostock：`fetch_pair` 用假数据替换（它本来就是唯一的取数出口）。
所有库都在 `tempfile.mkdtemp()` 里，`prod_guard` 在开头/结尾各拍一次快照，
证明生产 `data/` 一个字节都没被写。

运行：
    python tests/test_incremental_price_pair.py
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import prod_guard                                  # noqa: E402
import rebuild_daily as RD                         # noqa: E402
import scheduler as S                              # noqa: E402

PASS = 0
FAIL = 0
FAILS = []

# 假 bar 的日期（增量区间）与后复权倍数
DATES = ("2026-11-19", "2026-11-20")
HFQ_FACTOR = 44.28
BASE_RAW_CLOSE = 7.00
RAW_LAST = "2026-11-18"
ADJ_LAST = "2026-11-18"

RATIO_MIN = 1.5          # adj/raw 量级差门槛（G1）
FACTOR_TOL = 1e-6        # adjFactor 容差（G2）

TODAY = "2026-11-16"     # 周一工作日（调度器用例固定时刻）
NOW_1705 = datetime(2026, 11, 16, 17, 5, 0)


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s%s" % (name, ("  " + extra) if extra else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  [FAIL] %s%s" % (name, ("  " + extra) if extra else ""))


# ══════════════════════════════════════════════════════════════
# 假取数：raw + hfq 同批配对（唯一出口 fetch_pair 的替身）
# ══════════════════════════════════════════════════════════════
class FakeGuard:
    """`bs_guard.Guard` 的替身：只记账，不碰真实额度文件。"""

    MIN_INTERVAL = 0.0

    def __init__(self, remaining=10000):
        self._remaining = int(remaining)
        self.spent = 0
        self.calls = 0

    def require_can_run(self, planned=0):
        if self._remaining <= 0:
            raise RuntimeError("测试替身：额度不足")

    def remaining(self):
        return self._remaining

    def spend(self, n=1):
        self.spent += int(n)
        self._remaining -= int(n)


def fake_fetch_pair(symbol, bs_code, start, end, guard):
    """构造一对 raw(不复权) + hfq(后复权) bar：hfq = raw × HFQ_FACTOR。

    金额（turnover）两表同源同一份 —— 这正是「真实成交额」的口径：它不随复权变。
    """
    guard.spend(2)                     # raw / hfq 各一次，与真实 fetch_pair 一致
    guard.calls += 1
    bars = []
    audit = []
    for i, d in enumerate(DATES):
        raw_close = BASE_RAW_CLOSE + 0.10 * i
        hfq_close = raw_close * HFQ_FACTOR
        bars.append({
            "date": d,
            "raw_open": raw_close - 0.05, "raw_high": raw_close + 0.10,
            "raw_low": raw_close - 0.10, "raw_close": raw_close,
            "open": hfq_close - 0.50, "high": hfq_close + 1.00,
            "low": hfq_close - 1.00, "close": hfq_close,
            "volume": 1000.0 + i, "turnover": 12345.0 + i,
            "adjFactor": HFQ_FACTOR,
        })
        audit.append({"date": d, "raw_close": raw_close,
                      "hfq_close": hfq_close, "adjFactor": HFQ_FACTOR})
    return {"symbol": symbol, "bs_code": bs_code, "bars": bars, "audit": audit,
            "n_raw": len(DATES), "n_hfq": len(DATES), "n_common": len(DATES)}


def failing_fetch(symbols_to_fail):
    """返回一个「对指定票抛错、其余正常」的 fetch_pair 替身（M4 用）。"""
    bad = set(symbols_to_fail)

    def _fetch(symbol, bs_code, start, end, guard):
        if symbol in bad:
            raise RuntimeError("测试注入：%s 抓取失败" % symbol)
        return fake_fetch_pair(symbol, bs_code, start, end, guard)

    return _fetch


# ══════════════════════════════════════════════════════════════
# 判据：两表配对一致性（G1/G2 与 M1/M2 共用同一个函数）
# ══════════════════════════════════════════════════════════════
def check_pair(conn, symbols):
    """两表配对一致性判据。返回 `{ok, problems, rows, minRatio, factorMaxErr}`。

    检查项（每条都能被一种真实 bug 触发）：
      1. 两表都有数据（漏写整表 → M1 的一种极端）
      2. 两表 date 集合**完全一致**（只写 raw 不写 adj → M1）
      3. 同一 date 的 `adj.close / raw.close` 量级 > RATIO_MIN
         （adj 塞了 raw 的同一份数据 → 比值 1.0 → M2）
      4. `adjFactor` 非空，且 `|adjFactor − adj.close/raw.close| ≤ FACTOR_TOL`（G2）
    """
    problems = []
    rows = {"raw": 0, "adj": 0}
    min_ratio = None
    factor_max_err = 0.0

    for sym in symbols:
        raw = dict(conn.execute(
            "SELECT date, close FROM %s WHERE symbol=?" % RD.TABLE_RAW, (sym,)).fetchall())
        adj = {}
        for d, c, f in conn.execute(
                "SELECT date, close, adjFactor FROM %s WHERE symbol=?" % RD.TABLE_ADJ,
                (sym,)).fetchall():
            adj[d] = (c, f)
        rows["raw"] += len(raw)
        rows["adj"] += len(adj)

        if not raw:
            problems.append("%s: %s 无数据" % (sym, RD.TABLE_RAW))
            continue
        if not adj:
            problems.append("%s: %s 无数据（漏写计算表）" % (sym, RD.TABLE_ADJ))
            continue

        missing = sorted(set(raw) - set(adj))
        extra = sorted(set(adj) - set(raw))
        if missing:
            problems.append("%s: 计算表漏写 %d 个 date（%s）"
                            % (sym, len(missing), ",".join(missing[:3])))
        if extra:
            problems.append("%s: 计算表多出 %d 个 date（%s）"
                            % (sym, len(extra), ",".join(extra[:3])))

        for d in sorted(set(raw) & set(adj)):
            raw_close = raw[d]
            adj_close, adj_factor = adj[d]
            if raw_close is None or raw_close <= 0:
                problems.append("%s %s: raw.close=%r 非正" % (sym, d, raw_close))
                continue
            if adj_close is None:
                problems.append("%s %s: adj.close 为空" % (sym, d))
                continue
            ratio = float(adj_close) / float(raw_close)
            min_ratio = ratio if min_ratio is None else min(min_ratio, ratio)
            if ratio < RATIO_MIN:
                problems.append("%s %s: adj/raw=%.3f < %.1f（计算表疑似写成 raw 同一份数据）"
                                % (sym, d, ratio, RATIO_MIN))
            if adj_factor is None:
                problems.append("%s %s: adjFactor 为空（审计列缺失）" % (sym, d))
            else:
                factor_max_err = max(factor_max_err, abs(float(adj_factor) - ratio))

    if factor_max_err > FACTOR_TOL:
        problems.append("adjFactor 与 hfq/raw 不一致：max|Δ|=%.3e > %.0e"
                        % (factor_max_err, FACTOR_TOL))

    return {"ok": not problems, "problems": problems, "rows": rows,
            "minRatio": min_ratio, "factorMaxErr": factor_max_err}


# ══════════════════════════════════════════════════════════════
# 隔离库工具
# ══════════════════════════════════════════════════════════════
def seed_history(conn, symbols, raw_last=RAW_LAST, adj_last=ADJ_LAST, with_adj=True):
    """给每票塞 1 行历史（raw 7.00 / hfq 7.00×44.28，两者比值恰为 HFQ_FACTOR）。"""
    hfq = BASE_RAW_CLOSE * HFQ_FACTOR
    for sym in symbols:
        conn.execute(
            "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover) "
            "VALUES(?,?,?,?,?,?,?,?)" % RD.TABLE_RAW,
            (sym, raw_last, BASE_RAW_CLOSE, BASE_RAW_CLOSE, BASE_RAW_CLOSE,
             BASE_RAW_CLOSE, 1.0, 1.0))
        if with_adj:
            conn.execute(
                "INSERT OR REPLACE INTO %s"
                "(symbol,date,open,high,low,close,volume,turnover,adjFactor) "
                "VALUES(?,?,?,?,?,?,?,?,?)" % RD.TABLE_ADJ,
                (sym, adj_last, hfq, hfq, hfq, hfq, 1.0, 1.0, HFQ_FACTOR))
    conn.commit()


def make_iso_db(dir_path, name="iso.db", symbols=("600066",),
                raw_last=RAW_LAST, adj_last=ADJ_LAST, with_adj=True):
    """建一个隔离库：两表建好、每票各有 1 行历史（截止 11-18）。"""
    os.makedirs(dir_path, exist_ok=True)
    db = os.path.join(dir_path, name)
    conn = sqlite3.connect(db)
    conn.execute(RD.DDL_RAW)
    if with_adj:
        conn.execute(RD.DDL_ADJ)
    seed_history(conn, symbols, raw_last=raw_last, adj_last=adj_last,
                 with_adj=with_adj)
    return db, conn


def db_fingerprint(db_path):
    """库文件指纹：主库 sha256 + 各表行数（用于证明「零写入」）。"""
    with open(db_path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    counts = {}
    conn = sqlite3.connect(db_path)
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for name in names:
            counts[name] = conn.execute("SELECT COUNT(*) FROM %s" % name).fetchone()[0]
    finally:
        conn.close()
    return {"sha256": digest, "bytes": os.path.getsize(db_path), "counts": counts}


# ══════════════════════════════════════════════════════════════
# G1 / G2：正常增量
# ══════════════════════════════════════════════════════════════
def case_g1_g2_incremental(root):
    print("\n[G] 正常增量：两表同批 date、adj/raw 量级差 > 1.5、adjFactor == hfq/raw")
    db, conn = make_iso_db(os.path.join(root, "g1"), symbols=("600066", "000001"))
    saved_fetch = RD.fetch_pair
    try:
        # 起点必须按「每票 MAX(两表) + 1 天」算
        starts = RD.incremental_start_map(conn)
        ok("G0 起点 = MAX(两表 MAX(date)) + 1 天（每票一条 GROUP BY，不逐票查）",
           starts == {"600066": "2026-11-19", "000001": "2026-11-19"}, str(starts))

        tasks, skipped = RD.plan_incremental(conn, [], "2026-11-22")
        ok("G0b 计划：2 只待抓 / 0 只跳过，起点 2026-11-19 → end 2026-11-22",
           len(tasks) == 2 and not skipped
           and all(t["start"] == "2026-11-19" and t["end"] == "2026-11-22" for t in tasks),
           str(tasks))

        RD.fetch_pair = fake_fetch_pair
        guard = FakeGuard()
        res = RD.run_incremental(conn, tasks, skipped, db_abs=db,
                                 guard=guard, end_date="2026-11-22", emit=lambda *a: None)
        ok("G0c run_incremental 报告 updated=2 / failed=0 / 写入两表各 4 行",
           len(res["updated"]) == 2 and not res["failed"]
           and res["rows"]["adj"] == 4 and res["rows"]["raw"] == 4,
           str(res["rows"]))
        ok("G0d 每票 2 次请求（raw+hfq 各 spend(1)），共 4 次",
           guard.spent == 4, "spent=%d" % guard.spent)

        rep = check_pair(conn, ("600066", "000001"))
        # 每票：1 行历史（11-18）+ 2 行新增（11-19/11-20）= 3 行
        ok("G1 两表新增同一批 date（%s）且 adj/raw 量级差 > 1.5 倍"
           % ",".join(DATES),
           rep["ok"] and rep["rows"]["adj"] == rep["rows"]["raw"] == 6
           and (rep["minRatio"] or 0) > RATIO_MIN,
           "rows=%s minRatio=%.3f problems=%s"
           % (rep["rows"], rep["minRatio"] or 0, rep["problems"][:2]))

        ok("G2 adjFactor == hfq_close/raw_close（max|Δ|=%.2e ≤ 1e-6）"
           % rep["factorMaxErr"], rep["factorMaxErr"] <= FACTOR_TOL,
           "maxErr=%.3e" % rep["factorMaxErr"])

        # 再跑一次：INSERT OR REPLACE 幂等，行数不变（重跑不会翻倍写）
        before = dict(conn.execute("SELECT symbol, COUNT(*) FROM %s GROUP BY symbol"
                                   % RD.TABLE_ADJ).fetchall())
        close_before = conn.execute(
            "SELECT symbol, date, close FROM %s ORDER BY symbol, date"
            % RD.TABLE_ADJ).fetchall()
        guard2 = FakeGuard()
        tasks2, skipped2 = RD.plan_incremental(conn, [], "2026-11-22")
        res2 = RD.run_incremental(conn, tasks2, skipped2, db_abs=db, guard=guard2,
                                  end_date="2026-11-22", emit=lambda *a: None)
        after = dict(conn.execute("SELECT symbol, COUNT(*) FROM %s GROUP BY symbol"
                                  % RD.TABLE_ADJ).fetchall())
        close_after = conn.execute(
            "SELECT symbol, date, close FROM %s ORDER BY symbol, date"
            % RD.TABLE_ADJ).fetchall()
        ok("G3 幂等：同一天重跑不新增行、内容不变（不会把两表写翻倍）",
           before == after and close_before == close_after
           and res2["rows"] == {"adj": 0, "raw": 0}
           and sorted(res2["resumed"]) == ["000001", "600066"],
           "%s vs %s / rows=%s resumed=%s"
           % (before, after, res2["rows"], res2["resumed"]))
        ok("G3b 重跑没有新增数据（起点已推进到 11-21，不是重抓 11-19/11-20 的老路）",
           all(t["start"] == "2026-11-21" for t in tasks2),
           str([(t["symbol"], t["start"]) for t in tasks2]))
    finally:
        RD.fetch_pair = saved_fetch
        conn.close()


# ══════════════════════════════════════════════════════════════
# M1 / M2：注入 bug 必须判红（与 G1/G2 同一个判据函数）
# ══════════════════════════════════════════════════════════════
def _clear_tables(conn):
    conn.execute("DELETE FROM %s" % RD.TABLE_RAW)
    conn.execute("DELETE FROM %s" % RD.TABLE_ADJ)
    conn.commit()


def _write_raw_only(conn, pair):
    """注入 bug ①：只写行情表，不写计算价表（bulk_backfill 的真实行为）。"""
    rows = [(pair["symbol"], b["date"], b["raw_open"], b["raw_high"], b["raw_low"],
             b["raw_close"], b["volume"], b["turnover"]) for b in pair["bars"]]
    conn.executemany(
        "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover) "
        "VALUES(?,?,?,?,?,?,?,?)" % RD.TABLE_RAW, rows)
    conn.commit()


def _write_adj_as_raw(conn, pair):
    """注入 bug ②：计算表塞了行情表的同一份数据（adjFactor 跟着算成 1.0）。"""
    raw_rows = [(pair["symbol"], b["date"], b["raw_open"], b["raw_high"], b["raw_low"],
                 b["raw_close"], b["volume"], b["turnover"]) for b in pair["bars"]]
    conn.executemany(
        "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover) "
        "VALUES(?,?,?,?,?,?,?,?)" % RD.TABLE_RAW, raw_rows)
    # 同一个 raw_close 既进 raw 表也进 adj 表 → adjFactor 自然是 1.0
    adj_rows = [(pair["symbol"], b["date"], b["raw_open"], b["raw_high"], b["raw_low"],
                 b["raw_close"], b["volume"], b["turnover"], 1.0) for b in pair["bars"]]
    conn.executemany(
        "INSERT OR REPLACE INTO %s"
        "(symbol,date,open,high,low,close,volume,turnover,adjFactor) "
        "VALUES(?,?,?,?,?,?,?,?,?)" % RD.TABLE_ADJ, adj_rows)
    conn.commit()


def case_m1_m2_must_be_red(root):
    print("\n[M1/M2] 注入 bug 后同一判据必须判红（必红必绿）")
    db, conn = make_iso_db(os.path.join(root, "m12"), symbols=("600066",))
    try:
        pair = fake_fetch_pair("600066", "sh.600066", "2026-11-19", "2026-11-22", FakeGuard())

        # M1：只写 raw 不写 adj
        _clear_tables(conn)
        _write_raw_only(conn, pair)
        rep = check_pair(conn, ("600066",))
        ok("M1 注入「只写 raw 不写 adj」→ 判据 RED，且点明计算表漏写",
           rep["ok"] is False
           and any(("漏写" in p or "无数据" in p) for p in rep["problems"]),
           str(rep["problems"][:2]))

        # M2：adj 写成 raw 的同一份数据
        _clear_tables(conn)
        _write_adj_as_raw(conn, pair)
        rep = check_pair(conn, ("600066",))
        ok("M2 注入「adj 写成 raw 同一份数据」→ 判据 RED，且点明量级差不足",
           rep["ok"] is False
           and any("1.5" in p for p in rep["problems"]),
           "minRatio=%.3f problems=%s" % (rep["minRatio"] or 0, rep["problems"][:2]))

        # 反向守卫：真实 run_incremental 写入的数据必须绿（证明红来自注入，不是判据恒假）
        _clear_tables(conn)
        seed_history(conn, ("600066",))
        saved_fetch = RD.fetch_pair
        try:
            RD.fetch_pair = fake_fetch_pair
            tasks, skipped = RD.plan_incremental(conn, ["600066"], "2026-11-22")
            RD.run_incremental(conn, tasks, skipped, db_abs=db, guard=FakeGuard(),
                               end_date="2026-11-22", emit=lambda *a: None)
        finally:
            RD.fetch_pair = saved_fetch
        rep = check_pair(conn, ("600066",))
        ok("M2b 反向守卫：正品写入后同一判据 GREEN（红来自注入本身）",
           rep["ok"] is True, str(rep["problems"][:2]))
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════
# M4：断点续传
# ══════════════════════════════════════════════════════════════
def case_m4_resume(root):
    print("\n[M4] 断点续传：中途失败 → 重跑只补没成的，已成的跳过")
    db, conn = make_iso_db(os.path.join(root, "m4"),
                           symbols=("600066", "000001", "300750"))
    saved_fetch = RD.fetch_pair
    try:
        RD.fetch_pair = failing_fetch({"000001"})
        tasks, skipped = RD.plan_incremental(conn, [], "2026-11-22")
        res1 = RD.run_incremental(conn, tasks, skipped, db_abs=db, guard=FakeGuard(),
                                  end_date="2026-11-22", commit_every=1,
                                  emit=lambda *a: None)
        ok("M4a 第一轮：2 只成功 / 1 只失败，失败票号+原因逐条列出（不静默吞错）",
           len(res1["updated"]) == 2 and len(res1["failed"]) == 1
           and res1["failed"][0]["symbol"] == "000001"
           and "抓取失败" in res1["failed"][0]["reason"],
           str(res1["failed"]))
        prog_path = RD.progress_path_for(db)
        with open(prog_path, encoding="utf-8") as fh:
            prog = json.load(fh)
        ok("M4b progress 落盘：done 里是已成的 2 只（000001 不在）",
           sorted(prog["done"]) == ["300750", "600066"], str(prog["done"]))
        # progress 里的 total 是「今日计划票数」，供 /api/sync-progress 判「跑完了没有」。
        # 写 5030 常量会让退市/停牌导致 universe 变小的日子永远判不完成；写 len(tasks)
        # 又会在断点重跑时被缩小（见 M4h）。
        ok("M4g progress 里写 total=3（今日计划票数）",
           prog.get("total") == 3, str(prog.get("total")))

        # 第二轮：000001 恢复，另两只已在 done 里 → 只应再抓 1 只
        RD.fetch_pair = fake_fetch_pair
        guard2 = FakeGuard()
        tasks2, skipped2 = RD.plan_incremental(conn, [], "2026-11-22")
        ok("M4c 库里三只都到 11-20，起点各为 11-21，计划里仍是 3 只",
           len(tasks2) == 3, str([t["symbol"] for t in tasks2]))
        res2 = RD.run_incremental(conn, tasks2, skipped2, db_abs=db, guard=guard2,
                                  end_date="2026-11-22", commit_every=1,
                                  emit=lambda *a: None)
        ok("M4d 第二轮只抓 1 只（断点续传跳过今日已成的 2 只）",
           len(res2["updated"]) == 1 and res2["updated"][0]["symbol"] == "000001"
           and sorted(res2["resumed"]) == ["300750", "600066"],
           "updated=%s resumed=%s" % ([u["symbol"] for u in res2["updated"]], res2["resumed"]))
        ok("M4e 第二轮只花了 2 次请求（1 票 × raw+hfq）",
           guard2.spent == 2, "spent=%d" % guard2.spent)
        rep = check_pair(conn, ("600066", "000001", "300750"))
        ok("M4f 补完后三只票两表全部配对一致", rep["ok"] is True, str(rep["problems"][:2]))

        # M4h：total 的口径陷阱。断点重跑时 `plan_incremental()` 会把「今天已经写过」
        # 的票判成「已最新」扔进 skipped，tasks 只剩没做的那几只；而 progress 里的 done
        # 是累计的。若把 total 写成 len(tasks)，前端会拿到 done(3) >= total(1) 立刻判
        # 「增量完成」—— 一次中断重跑就能骗过进度条。换干净库单独验证。
        db2, conn2 = make_iso_db(os.path.join(root, "m4_total"),
                                 symbols=("600066", "000001", "300750"))
        try:
            RD.fetch_pair = failing_fetch({"000001"})
            t2, s2 = RD.plan_incremental(conn2, [], "2026-11-22")
            RD.run_incremental(conn2, t2, s2, db_abs=db2, guard=FakeGuard(),
                               end_date="2026-11-22", commit_every=1,
                               emit=lambda *a: None)
            RD.fetch_pair = fake_fetch_pair
            only_one = [t for t in t2 if t["symbol"] == "000001"]
            skipped_done = [{"symbol": s, "reason": "已最新（start=2026-11-22 > end=2026-11-22）"}
                            for s in ("600066", "300750")]
            RD.run_incremental(conn2, only_one, skipped_done, db_abs=db2, guard=FakeGuard(),
                               end_date="2026-11-22", commit_every=1,
                               emit=lambda *a: None)
            with open(RD.progress_path_for(db2), encoding="utf-8") as fh:
                prog2 = json.load(fh)
            ok("M4h 断点重跑后 progress.total 仍是 3（写成 len(tasks)=1 会让 done(3)>=total(1) 假判完成）",
               prog2.get("total") == 3 and len(prog2["done"]) == 3,
               "total=%s done=%d" % (prog2.get("total"), len(prog2["done"])))
        finally:
            conn2.close()
    finally:
        RD.fetch_pair = saved_fetch
        conn.close()


# ══════════════════════════════════════════════════════════════
# M5-M9：网络错误自愈与熔断
# （2026-11-24 事故回归：连续 1263 只 10002007，0 写入、白烧约 2500 次额度）
# ══════════════════════════════════════════════════════════════
NET_ERR_MSG = "baostock query 失败 10002007 网络接收错误。"


class CountingGuard(FakeGuard):
    """在 FakeGuard 之上记 note_failure / note_login 次数（账本可观测性断言用）。"""

    def __init__(self, remaining=1000000):
        FakeGuard.__init__(self, remaining=remaining)
        self.failures = 0
        self.logins = 0

    def note_failure(self, n=1):
        self.failures += int(n)

    def note_login(self):
        self.logins += 1


def _synthetic_tasks(n, start="2026-11-21", end="2026-11-22"):
    """直接造任务清单（不依赖库内历史），方便把「连续 N 只网络错」压缩成几十行。"""
    return [{"symbol": "S%04d" % i, "bs_code": "sh.600000",
             "start": start, "end": end} for i in range(n)]


def _run_net_err(root, n_tasks, relogin_stub, counter):
    """在隔离库跑一串「全部网络错」的任务，返回 (res, guard, prog)。"""
    db, conn = make_iso_db(os.path.join(root, "net%d_%d" % (n_tasks, time.time() * 1e6)),
                           symbols=("600066",))
    saved_fetch = RD.fetch_pair
    saved_relogin = RD._bs_relogin
    saved_sleep = RD.RELOGIN_SLEEP_SEC
    try:
        RD.RELOGIN_SLEEP_SEC = 0.0          # 真 sleep 2 秒会让测试白等
        RD._bs_relogin = relogin_stub

        def _boom(symbol, bs_code, start, end, guard):
            counter["fetch"] = counter.get("fetch", 0) + 1
            raise RuntimeError(NET_ERR_MSG)

        RD.fetch_pair = _boom
        guard = CountingGuard()
        res = RD.run_incremental(conn, _synthetic_tasks(n_tasks), [], db_abs=db,
                                 guard=guard, end_date="2026-11-22",
                                 commit_every=10 ** 6, emit=lambda *a: None)
        with open(RD.progress_path_for(db), encoding="utf-8") as fh:
            prog = json.load(fh)
        return res, guard, prog
    finally:
        RD.fetch_pair = saved_fetch
        RD._bs_relogin = saved_relogin
        RD.RELOGIN_SLEEP_SEC = saved_sleep
        conn.close()


def case_m5_relogin_once(root):
    print("\n[M5] 连续 20 次网络错 → 必须重登一次（不是继续静默撞）")
    counter = {"fetch": 0}
    calls = {"n": 0, "at": []}

    def _stub(emit=print):
        calls["n"] += 1
        calls["at"].append(counter["fetch"])     # 重登发生在第几只之后
        return True

    res, guard, prog = _run_net_err(root, 25, _stub, counter)
    ok("M5a 25 只全网络错：重登被调用 1 次", calls["n"] == 1, "relogin=%d" % calls["n"])
    ok("M5b 重登发生在第 20 只之后（不是第 1 只就重登）",
       calls["at"] == [RD.NET_ERR_RELOGIN_AFTER],
       "at=%s 阈值=%d" % (calls["at"], RD.NET_ERR_RELOGIN_AFTER))
    ok("M5c 25 只都被尝试过（阈值是 20，不是「一到 20 就停」）",
       counter["fetch"] == 25, "fetch=%d" % counter["fetch"])
    ok("M5d guard.failures 记到 25 次（旧代码恒为 0，事后无法复盘）",
       guard.failures == 25, "failures=%d" % guard.failures)
    ok("M5e guard.note_login 记到 1 次重登", guard.logins == 1, "logins=%d" % guard.logins)
    ok("M5f 未中断（只触发过一次重登）",
       not res["aborted"] and res["relogin"] == 1, "aborted=%r relogin=%s" % (res["aborted"], res["relogin"]))
    ok("M5g 进度文件 failed 带原因（不是只剩票号）",
       all(isinstance(f, dict) and "网络接收错误" in RD._fail_reason(f)
           for f in (prog.get("failed") or [])),
       str((prog.get("failed") or [])[:1]))


def case_m5b_relogin_really_logs_in():
    print("\n[M5] _bs_relogin 真的会 logout + 重新 login（假 baostock 模块，不联网）")
    class _Res(object):
        error_code = "0"
        error_msg = ""

    class FakeBS(object):
        def __init__(self):
            self.logins = 0
            self.logouts = 0

        def login(self):
            self.logins += 1
            return _Res()

        def logout(self):
            self.logouts += 1
            return _Res()

    fake = FakeBS()
    saved_mod = sys.modules.get("baostock")
    saved_state = dict(RD._BS_STATE)
    saved_sleep = RD.RELOGIN_SLEEP_SEC
    try:
        sys.modules["baostock"] = fake
        RD._BS_STATE.update({"ready": False, "blacklist": False})
        RD.RELOGIN_SLEEP_SEC = 0.0
        first = RD._bs_login_once()
        ok("M5h 初次登录：login 调 1 次", first is True and fake.logins == 1,
           "logins=%d" % fake.logins)
        # 会话被服务端掐掉：_BS_STATE 仍 ready=True，光重试 query 不会好
        again = RD._bs_relogin(lambda *a: None)
        ok("M5i 重登：login 累计 2 次（初次 + 重登）", fake.logins == 2,
           "logins=%d" % fake.logins)
        ok("M5j 重登前先 logout 丢掉已废的会话", fake.logouts == 1,
           "logouts=%d" % fake.logouts)
        ok("M5k 重登后 _BS_STATE['ready'] 复位可用", again is True and RD._BS_STATE["ready"] is True)
    finally:
        if saved_mod is None:
            sys.modules.pop("baostock", None)
        else:
            sys.modules["baostock"] = saved_mod
        RD._BS_STATE.update(saved_state)
        RD.RELOGIN_SLEEP_SEC = saved_sleep


def case_m6_abort_after_two_relogins(root):
    print("\n[M6] 重登 2 次后仍连续 20 次网络错 → 中断，后续票一次都不许再拉")
    counter = {"fetch": 0}
    calls = {"n": 0}

    def _stub(emit=print):
        calls["n"] += 1
        return False        # 重登也救不回来（服务端持续不可用）

    res, guard, prog = _run_net_err(root, 200, _stub, counter)
    ok("M6a 已中断：res['aborted'] 含「已中断」",
       "已中断" in (res.get("aborted") or ""), str(res.get("aborted"))[:90])
    ok("M6b fetch 只调了 60 次（20+20+20），剩下 140 只一次没碰",
       counter["fetch"] == 60, "fetch=%d" % counter["fetch"])
    ok("M6c 重登调用 2 次（NET_ERR_MAX_RELOGIN），之后放弃",
       calls["n"] == RD.NET_ERR_MAX_RELOGIN, "relogin=%d" % calls["n"])
    ok("M6d 进度文件 message 含「已中断」且 aborted=true（前端/事后能复盘）",
       "已中断" in str(prog.get("message")) and prog.get("aborted") is True,
       str(prog.get("message"))[:90])
    ok("M6e 中断后 failed 只有真撞过的 60 只，没把没跑的票伪造成失败",
       len(prog.get("failed") or []) == 60, "failed=%d" % len(prog.get("failed") or []))
    ok("M6f 中断也不假装写完：updated 为空",
       len(res["updated"]) == 0)


def case_m7_is_net_err():
    print("\n[M7] _is_net_err 只认网络错（把黑名单/退市当网络错会诱发二次封禁）")
    true_cases = [
        "baostock query 失败 10002007 网络接收错误。",
        "网络接收错误",
        "报错码 10002007",
    ]
    false_cases = [
        "baostock 黑名单 10001011，立即停止",
        "baostock query 失败 10001011 你的IP被禁止",
        "该股已退市，无数据",
        "",
        None,
    ]
    ok("M7a 10002007 / 「网络接收错误」→ 判真",
       all(RD._is_net_err(m) is True for m in true_cases))
    ok("M7b 黑名单 10001011 / 退市 / 空 → 判假",
       all(RD._is_net_err(m) is False for m in false_cases))


def case_m8_old_progress_format(root):
    print("\n[M8] 进度文件 failed 新旧格式兼容（生产上正在用的是旧格式）")
    ok("M8a 旧格式纯票号：_fail_symbol 取到票号、_fail_reason 给空串且不抛",
       RD._fail_symbol("600722") == "600722" and RD._fail_reason("600722") == "")
    ok("M8b 新格式 dict：reason / error 两种键都认",
       RD._fail_reason({"symbol": "600722", "reason": "x"}) == "x"
       and RD._fail_reason({"symbol": "600722", "error": "y"}) == "y")

    db, conn = make_iso_db(os.path.join(root, "m8"), symbols=("600066",))
    saved_fetch = RD.fetch_pair
    try:
        RD.fetch_pair = fake_fetch_pair
        with open(RD.progress_path_for(db), "w", encoding="utf-8") as fh:
            json.dump({"runDate": RD._dt.now().strftime("%Y-%m-%d"),
                       "done": [], "updated": [], "skipped": [],
                       "failed": ["600722", "600724"]}, fh)   # ← 旧格式
        tasks, skipped = RD.plan_incremental(conn, [], "2026-11-22")
        res = RD.run_incremental(conn, tasks, skipped, db_abs=db, guard=FakeGuard(),
                                 end_date="2026-11-22", commit_every=10 ** 6,
                                 emit=lambda *a: None)
        ok("M8c 读到旧格式 failed 不炸，且正常跑完", isinstance(res, dict) and res["updated"],
           "updated=%d" % len(res.get("updated") or []))
        with open(RD.progress_path_for(db), encoding="utf-8") as fh:
            prog = json.load(fh)
        ok("M8d 旧格式记录原样保留（不丢历史失败）",
           [RD._fail_symbol(x) for x in prog["failed"]] == ["600722", "600724"],
           str(prog["failed"]))
    finally:
        RD.fetch_pair = saved_fetch
        conn.close()


def case_m9_threshold_is_load_bearing(root):
    print("\n[M9] 必红：把「连续 N 次就重登」的阈值调到不可能达到（=删掉该判断）")
    saved = RD.NET_ERR_RELOGIN_AFTER
    counter = {"fetch": 0}
    calls = {"n": 0}

    def _stub(emit=print):
        calls["n"] += 1
        return True

    try:
        RD.NET_ERR_RELOGIN_AFTER = 10 ** 6      # 等价于「阈值判断被删掉」
        res, guard, prog = _run_net_err(root, 25, _stub, counter)
        ok("M9a 必红证据：阈值失效时 25 只全网络错也不会重登一次 → M5a 会判红",
           calls["n"] == 0 and counter["fetch"] == 25,
           "relogin=%d fetch=%d" % (calls["n"], counter["fetch"]))
        ok("M9b 且会一路撞到底（正是事故形态：0 写入、每只烧 2 次额度）",
           not res["aborted"] and len(res["failed"]) == 25)
        ok("M9c 源码里确实拿 NET_ERR_RELOGIN_AFTER 做判定（不是摆设常量）",
           "NET_ERR_RELOGIN_AFTER" in inspect.getsource(RD.run_incremental))
    finally:
        RD.NET_ERR_RELOGIN_AFTER = saved


# ══════════════════════════════════════════════════════════════
# 调度器：M3 fail-closed / M5 未切表保留旧路径 / G5 追平门禁
# ══════════════════════════════════════════════════════════════
class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class SchedHarness:
    """调度器重定向：state/log/DATA_DIR/时钟/子进程全部打到临时目录与假实现。"""

    def __init__(self, dir_path, cfg=None, state=None, now=NOW_1705):
        self.dir = dir_path
        os.makedirs(self.dir, exist_ok=True)
        self._saved = (S.STATE_PATH, S.LOG_PATH, S.DATA_DIR, S._now)
        self._saved_run = S.subprocess.run
        self._saved_env = os.environ.get("FACTOR_RUN_PATH")
        S.STATE_PATH = os.path.join(self.dir, "scheduler_state.json")
        S.LOG_PATH = os.path.join(self.dir, "scheduler.log")
        S.DATA_DIR = self.dir
        S._now = lambda: now
        # 门禁拦住时会写 factor_run.json（页面要看原因）→ 必须重定向，不写生产
        os.environ["FACTOR_RUN_PATH"] = os.path.join(self.dir, "factor_run.json")
        if state is not None:
            with open(S.STATE_PATH, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
        self.sched = S.Scheduler(cfg_path=os.path.join(self.dir, "scheduler_config.json"))
        for k, v in (cfg or {}).items():
            self.sched.cfg[k] = v
        self.calls = []
        S._PARITY_CACHE.update({"key": None, "at": 0.0, "val": None})

    def db_path(self):
        return os.path.join(self.dir, "sequoia_v2.db")

    def patch_run(self, returncode=0,
                  stdout="增量汇总：updated=2 skipped=0 failed=0；写入 adj=4 / raw=4\n"
                         "INCR_RESULT updated=2 skipped=0 failed=0 failedSymbols=-\n"):
        def fake(cmd, **kwargs):
            self.calls.append(list(cmd))
            return FakeProc(returncode, stdout, "" if returncode == 0 else "假失败原因\n")
        S.subprocess.run = fake

    def cleanup(self):
        S.subprocess.run = self._saved_run
        S.STATE_PATH, S.LOG_PATH, S.DATA_DIR, S._now = self._saved
        if self._saved_env is None:
            os.environ.pop("FACTOR_RUN_PATH", None)
        else:
            os.environ["FACTOR_RUN_PATH"] = self._saved_env
        S._PARITY_CACHE.update({"key": None, "at": 0.0, "val": None})


def case_m3_failclosed(root):
    print("\n[M3] cfg.source=tencent + _adj 存在 → run_sync 拒绝，且零写入、零子进程")
    h = SchedHarness(os.path.join(root, "m3"), cfg={"source": "tencent"})
    try:
        db, conn = make_iso_db(h.dir, name="sequoia_v2.db", symbols=("600066",))
        conn.close()
        before = db_fingerprint(db)
        h.patch_run()
        res = h.sched.run_sync()
        after = db_fingerprint(db)

        ok("M3a run_sync 返回 ok=False 且标 refused",
           res.get("ok") is False and res.get("refused") is True, str(res)[:160])
        msg = str(res.get("message") or "")
        ok("M3b 明文写清「tencent 前复权禁止写入 stock_daily，请用 baostock 配对增量」",
           "禁止写入 stock_daily" in msg and "baostock 配对增量" in msg, msg[:160])
        ok("M3c 一个子进程都没起（绝不 fallback 到 bulk_backfill）",
           not h.calls, "调用 %d 次" % len(h.calls))
        ok("M3d 目标库零写入：主库 sha256 + 各表行数完全不变",
           before == after,
           "sha %s→%s counts %s→%s" % (before["sha256"][:8], after["sha256"][:8],
                                        before["counts"], after["counts"]))
        ok("M3e state 记成失败并留下原因（页面/排障一眼可见）",
           h.sched.state.get("last_sync_ok") is False
           and "禁止写入" in str(h.sched.state.get("last_sync_error")),
           str(h.sched.state.get("last_sync_error"))[:120])
    finally:
        h.cleanup()


def case_m5_legacy_path_kept(root):
    print("\n[M5] 未切表（无 _adj）→ 保留原 bulk_backfill 逻辑（不误伤旧环境）")
    h = SchedHarness(os.path.join(root, "m5"), cfg={"source": "tencent"})
    try:
        db, conn = make_iso_db(h.dir, name="sequoia_v2.db", symbols=("600066",),
                               with_adj=False)
        conn.close()
        ok("M5a 库内确实没有 stock_daily_adj", not S.read_price_tables(db)["has_adj"])
        h.patch_run(returncode=0, stdout="      全部已是最新，无需回填。\n")
        res = h.sched.run_sync()
        cmd = " ".join(h.calls[0][1:]) if h.calls else ""
        ok("M5b 无 _adj 时起的是 bulk_backfill.py --incremental --source tencent",
           len(h.calls) == 1 and "bulk_backfill.py" in cmd
           and "--source tencent" in cmd and "rebuild_daily" not in cmd, cmd[:160])
        ok("M5c 旧路径成功照常记 ok=True", res.get("ok") is True, str(res)[:120])
    finally:
        h.cleanup()


def case_m6_scheduler_uses_paired(root):
    print("\n[M6] 切表后（有 _adj + source=baostock）→ run_sync 必须走 rebuild_daily 配对增量")
    h = SchedHarness(os.path.join(root, "m6"), cfg={"source": "baostock"})
    try:
        db, conn = make_iso_db(h.dir, name="sequoia_v2.db", symbols=("600066",))
        conn.close()
        h.patch_run()
        res = h.sched.run_sync()
        cmd = " ".join(h.calls[0][1:]) if h.calls else ""
        ok("M6a 起的是 rebuild_daily.py --incremental（含 --db 目标库 + --execute --yes 两锁）",
           len(h.calls) == 1 and "rebuild_daily.py" in cmd
           and "--incremental" in cmd and "--execute" in cmd and "--yes" in cmd
           and "bulk_backfill" not in cmd, cmd[:200])
        ok("M6b 增量计数写进 state（页面能看出今天补了几只、几只失败）",
           h.sched.state.get("last_sync_updated") == 2
           and h.sched.state.get("last_sync_failed") == 0,
           "updated=%s failed=%s" % (h.sched.state.get("last_sync_updated"),
                                     h.sched.state.get("last_sync_failed")))
        ok("M6c ok=True 且 --db 指向本次的库", res.get("ok") is True and db in cmd,
           str(res)[:120])
    finally:
        h.cleanup()


def case_g5_parity_gate(root):
    print("\n[G5] 因子前置检查：计算价表未追平行情表 → 跳过并写明原因；追平 → 放行")
    state = {"last_sync_date": TODAY, "last_sync_ok": True,
             "last_sync_at": "%sT15:45:00" % TODAY}
    h = SchedHarness(os.path.join(root, "g5"), cfg={"factor_time": "17:00"},
                     state=dict(state))
    try:
        db, conn = make_iso_db(h.dir, name="sequoia_v2.db", symbols=("600066",),
                               raw_last="2026-11-20", adj_last="2026-11-18")
        conn.close()
        par = S.price_parity(db, use_cache=False)
        ok("G5a 探测到 adj=2026-11-18 < raw=2026-11-20 → stale",
           par["checked"] is True and par["stale"] is True
           and par["adj"] == "2026-11-18" and par["raw"] == "2026-11-20", str(par))

        h.patch_run()
        gate = h.sched._factor_gate(S._now(), TODAY)
        ok("G5b 门禁判 block，原因写明「计算价表未追平行情表（adj=… / raw=…）」",
           gate.get("block") is True and gate.get("why") == "price_parity_stale"
           and "计算价表未追平行情表" in str(gate.get("reason"))
           and "2026-11-18" in str(gate.get("reason")), str(gate)[:200])
        ok("G5c 未起任何子进程", not h.calls, "调用 %d 次" % len(h.calls))

        # 落状态 + 页面可见的 skipped 原因
        h.sched._record_factor_blocked(TODAY, gate)
        with open(os.path.join(h.dir, "factor_run.json"), encoding="utf-8") as fh:
            ledger = json.load(fh)
        ok("G5d 把 skipped 原因写进 factor_run.json（页面说得出为什么没算）",
           "计算价表未追平行情表" in str((ledger.get("skipped") or {}).get("reason")),
           str(ledger.get("skipped"))[:160])

        # 追平后放行
        conn = sqlite3.connect(db)
        conn.execute("INSERT OR REPLACE INTO %s"
                     "(symbol,date,open,high,low,close,volume,turnover,adjFactor) "
                     "VALUES('600066','2026-11-20',310,310,310,310.0,1,1,44.28)"
                     % RD.TABLE_ADJ)
        conn.commit()
        conn.close()
        S._PARITY_CACHE.update({"key": None, "at": 0.0, "val": None})
        par2 = S.price_parity(db, use_cache=False)
        h.sched.state = dict(state)          # 门禁状态复位（同一 sync sig）
        h.sched.state.pop("last_factor_sig", None)
        gate2 = h.sched._factor_gate(S._now(), TODAY)
        ok("G5e 追平后 (adj=raw=2026-11-20) 门禁放行",
           par2["stale"] is False and gate2.get("run") is True,
           "%s / %s" % (par2, gate2))
    finally:
        h.cleanup()


def case_defaults():
    print("\n[D] 默认配置随切表一起改（不留旧口径默认值）")
    # 2026-11-23 对齐：baostock 当日日线约 17:30 才发布，默认 sync 必须排在它之后。
    # 旧默认 15:40 会「跑到当日数据还没发布」，只补到 T-1 且页面照样显示已更新 —— 静默错误。
    ok("D0 默认时刻链 18:00 → 19:40 → 20:00（sync 在 baostock 17:30 发布之后）",
       S.DEFAULT_CFG["sync_time"] == "18:00"
       and S.DEFAULT_CFG["scan_time"] == "19:40"
       and S.DEFAULT_CFG["factor_time"] == "20:00",
       "%s / %s / %s" % (S.DEFAULT_CFG["sync_time"], S.DEFAULT_CFG["scan_time"],
                         S.DEFAULT_CFG["factor_time"]))
    ok("D1 factor_time 默认 20:00（78 分钟配对增量 + scan 之后再算因子）",
       S.DEFAULT_CFG["factor_time"] == "20:00", S.DEFAULT_CFG["factor_time"])
    ok("D2 source 默认 baostock（切表后唯一合法的配对增量源）",
       S.DEFAULT_CFG["source"] == "baostock", S.DEFAULT_CFG["source"])
    ok("D3 增量走生产库需要 --execute + --yes 两道令牌（缺一即 RefuseError）",
       _refuse_when_missing_token())


def _refuse_when_missing_token():
    """令牌语义：一条负例（要写生产却没 --yes）+ 两条正例（隔离库 / 生产 dry-run）。

    把 stderr 收集掉：`confirm_prod_write` 会打印「将写入生产」的提示，这里**并没有**
    任何写入（它只是一个布尔判定），别让日志吓到看测试输出的人。
    """
    import contextlib
    import io

    prod = RD.PROD_DB
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        # 负例：--execute 但没 --yes → 拒绝
        try:
            RD.resolve_incremental_target(prod, execute=True, yes=False)
            write_refused = False
        except RD.RefuseError:
            write_refused = True
        # 正例 1：隔离库照旧由 assert_isolated_db 把关（不受增量两锁影响）
        try:
            RD.resolve_incremental_target("/tmp/iso_not_prod.db", execute=True, yes=True)
            isolated_ok = True
        except RD.RefuseError:
            isolated_ok = False
        # 正例 2：生产库 dry-run（execute=False）只读预览，不该被拒
        try:
            dry_abs = RD.resolve_incremental_target(prod, execute=False, yes=False)
            dry_ok = os.path.abspath(prod) == dry_abs
        except RD.RefuseError:
            dry_ok = False
        # 正例 3：--execute + --yes 齐 → 放行
        try:
            RD.resolve_incremental_target(prod, execute=True, yes=True)
            prod_ok = True
        except RD.RefuseError:
            prod_ok = False
    return write_refused and isolated_ok and dry_ok and prod_ok


def main() -> int:
    t0 = time.time()
    root = tempfile.mkdtemp(prefix="incr_pair_test_")
    print("=" * 74)
    print("每日增量「两表同源同批配对」验收（离线：假 fetch_pair，不登 baostock）")
    print("=" * 74)
    before = prod_guard.snapshot()
    try:
        case_defaults()
        case_g1_g2_incremental(root)
        case_m1_m2_must_be_red(root)
        case_m4_resume(root)
        case_m5_relogin_once(root)
        case_m5b_relogin_really_logs_in()
        case_m6_abort_after_two_relogins(root)
        case_m7_is_net_err()
        case_m8_old_progress_format(root)
        case_m9_threshold_is_load_bearing(root)
        case_m3_failclosed(root)
        case_m5_legacy_path_kept(root)
        case_m6_scheduler_uses_paired(root)
        case_g5_parity_gate(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    diff = prod_guard.diff(before)
    ok("生产 data/ 的产物一个字节都没被写（隔离护栏）", not diff, str(diff[:6]))

    print("\n========================================")
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
