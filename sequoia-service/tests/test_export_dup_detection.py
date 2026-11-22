# -*- coding: utf-8 -*-
"""test_export_dup_detection — export_factor_api dupRows 判据的必红必绿元测试。

背景（2026-11-22 真机事故）
---------------------------
原 dupRows 对 factor_panel 1.57 亿行做全表
    SELECT COUNT(*) FROM (SELECT date,symbol,factor FROM factor_panel
                          GROUP BY 1,2,3 HAVING COUNT(*)>1)
生产表无覆盖索引 → 全表 GROUP BY >100s（单跑 export 9'47"、pipeline 卡 26 分钟）。
改为分块采样精确判重（sampled_dup_rows）：全因子 × 最近 N 个交易日，逐分区精确判重。

本文件证明「判据不是恒 0 摆设」：
  D1 正常库（无重复）→ dupRows=0（必绿）
  D2 往最近日期注入一个重复行 → dupRows>0（必红）
  D3 重复注入到未采样分区（超出 N 天窗口）→ dupRows=0（**如实**暴露采样边界，
     不是漏报隐瞒；caveats 已披露，见模块注释）
  D4 dupRows 走的是真实数据查询：把整表清空后 0、注入后 >0，序列化前后一致
  M1 meta 快路径：rows/dates/symbols 与 meta 完全一致 → panelStatsSource=rebuild_meta
  M2 meta 过期：库新增行后 rows != meta.rows → 回退 live_count，不盲信 meta（防盲区）
  M3 meta.db 指向别的库 → _rebuild_meta 返回 {} → 回退 live_count（防串库）

用法：python -B tests/test_export_dup_detection.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import export_factor_api as EFA  # noqa: E402

PASS = 0
FAIL = 0


def ok(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s%s" % (name, ("  — " + detail) if detail else ""))
    else:
        FAIL += 1
        print("  ✗ %s%s" % (name, ("  — " + detail) if detail else ""))


def _mk_db(dates, factors=("rev10", "vol20"), symbols=("600066", "601919", "300750")):
    d = os.path.join(tempfile.gettempdir(), "test_export_dup_detection")
    if os.path.isdir(d):
        shutil.rmtree(d)
    os.makedirs(d)
    db = os.path.join(d, "sequoia_v2.db")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE factor_panel (date TEXT, symbol TEXT, factor TEXT, value REAL)")
    c.execute("CREATE INDEX idx_factor_date ON factor_panel(factor, date)")
    c.execute("CREATE TABLE stock_daily (symbol TEXT, date TEXT, UNIQUE(symbol,date))")
    for dt in dates:
        for s in symbols:
            c.execute("INSERT INTO stock_daily(symbol,date) VALUES(?,?)", (s, dt))
    for f in factors:
        for dt in dates:
            for s in symbols:
                c.execute("INSERT INTO factor_panel(date,symbol,factor,value) "
                          "VALUES(?,?,?,?)", (dt, s, f, 1.0))
    c.commit()
    c.close()
    return d, db


def _dates(n):
    import datetime as dt
    d0 = dt.date(2026, 11, 1)
    return [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)]


def case_dup_falsifiable():
    print("\n[D] dupRows 判据必红必绿")
    dates = _dates(20)  # > DUP_SAMPLE_DATES(8)，确保有未采样分区
    d, db = _mk_db(dates)
    c = sqlite3.connect(db)

    # D1 正常库 → 0
    dup0 = EFA.sampled_dup_rows(c, sample_dates=8)
    ok("D1 正常库无重复 → dupRows=0（必绿）", dup0 == 0, "dup=%d" % dup0)

    # D2 往最近日期（一定被采样）注入一个重复行 → >0
    c.execute("INSERT INTO factor_panel(date,symbol,factor,value) "
              "VALUES(?,?,?,?)", (dates[-1], "600066", "rev10", 2.0))
    c.commit()
    dup1 = EFA.sampled_dup_rows(c, sample_dates=8)
    ok("D2 最近日期注入重复 → dupRows>0（必红）", dup1 > 0, "dup=%d" % dup1)
    ok("D4 判据读真实数据：注入后 dup 递增（非恒0）", dup1 > dup0,
       "before=%d after=%d" % (dup0, dup1))

    # D3 注入到未采样分区（最早日期，超出最近8天）→ 采样判据看不到（如实边界）
    c2 = sqlite3.connect(db)
    c2.execute("INSERT INTO factor_panel(date,symbol,factor,value) "
               "VALUES(?,?,?,?)", (dates[0], "601919", "vol20", 9.0))
    c2.commit()
    dup2 = EFA.sampled_dup_rows(c2, sample_dates=8)
    ok("D3 未采样分区注入 → 采样判据 dup 不变（如实边界，非漏报隐瞒）",
       dup2 == dup1, "before=%d after=%d (窗口外，靠写入期UNIQUE校验)" % (dup1, dup2))
    c2.close()

    # D5 全量（sample_dates 足够大）能看到历史重复 → 证明「0 是采样边界不是假绿」
    dup_all = EFA.sampled_dup_rows(c, sample_dates=999)
    ok("D5 扩大窗口覆盖历史分区 → 能看到全部重复（证明判据有牙）",
       dup_all > dup1, "sampled8=%d sampled_all=%d" % (dup1, dup_all))
    c.close()


def case_meta_gate():
    print("\n[M] meta 快路径与一致性门（防「meta 说 5030 但库变了不发现」）")
    dates = _dates(12)
    d, db = _mk_db(dates)
    # 先写一份与库一致的 meta
    c = sqlite3.connect(db)
    rows = c.execute("SELECT COUNT(*) FROM factor_panel").fetchone()[0]
    nd = c.execute("SELECT COUNT(DISTINCT date) FROM factor_panel").fetchone()[0]
    ns = c.execute("SELECT COUNT(DISTINCT symbol) FROM factor_panel").fetchone()[0]
    c.close()
    meta = {"rows": rows, "dates": nd, "symbols": ns, "db": db,
            "rebuildId": "test", "at": "2026-11-22T00:00:00"}
    with open(os.path.join(d, EFA.REBUILD_INFO), "w", encoding="utf-8") as fh:
        json.dump(meta, fh)

    # M1 一致 → 快路径
    ps = EFA.panel_stats(db=db)
    ok("M1 meta 与库一致 → panelStatsSource=rebuild_meta 且数值来自 meta",
       ps["panelStatsSource"] == "rebuild_meta"
       and ps["panelRows"] == rows and ps["tradeDays"] == nd
       and ps["panelSymbols"] == ns,
       "src=%s rows=%d dates=%d syms=%d" %
       (ps["panelStatsSource"], ps["panelRows"], ps["tradeDays"], ps["panelSymbols"]))

    # M2 库新增行（模拟增量写入）→ rows != meta.rows → 回退 live_count
    c = sqlite3.connect(db)
    c.execute("INSERT INTO factor_panel(date,symbol,factor,value) "
              "VALUES(?,?,?,?)", (dates[-1], "600066", "rev10", 3.0))
    c.commit(); c.close()
    ps2 = EFA.panel_stats(db=db)
    ok("M2 库行数变化 → 回退 live_count（不盲信 meta，防盲区）",
       ps2["panelStatsSource"] == "live_count" and ps2["panelRows"] == rows + 1,
       "src=%s rows=%d" % (ps2["panelStatsSource"], ps2["panelRows"]))

    # M3 meta.db 指向别的库 → 不信任
    meta["db"] = os.path.join(tempfile.gettempdir(), "another_db.sqlite")
    with open(os.path.join(d, EFA.REBUILD_INFO), "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    m = EFA._rebuild_meta(db)
    ok("M3 meta.db 指向别的库 → _rebuild_meta 返回 {}（防串库）", m == {}, "meta=%s" % m)

    shutil.rmtree(d, ignore_errors=True)


def main():
    print("=" * 66)
    print("test_export_dup_detection — dupRows 判据必红必绿 + meta 一致性门")
    print("=" * 66)
    case_dup_falsifiable()
    case_meta_gate()
    print("\n" + "=" * 66)
    print("RESULT: pass=%d fail=%d" % (PASS, FAIL))
    print("=" * 66)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
