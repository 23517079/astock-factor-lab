# -*- coding: utf-8 -*-
"""test_prod_fetch_window — 真机 bug 2026-11-22 的回归测试。

bug 根因：prod_rebuild.run_phase_a 旧代码 `start = args.start or (end_date or ...)`
在真机 CLI 不传 --start 时把 start 退化成 end_date（旧表 MAX），导致 start==end_date、
每票只抓 1 行、影子表灌垃圾、断点续传误判"已完成"。流程层演练都显式传了 --start
所以没覆盖到。本测试专门钉死这条真机默认路径。

用例：
  W1 CLI 不传 --start/--end → start=旧表 MIN(date)、end=旧表 MAX(date)（非 MAX!!）
  W2 显式传 start/end → 尊重显式值
  W3 start==end_date（同日）→ ValueError 必红
  W4 start>end_date（倒挂）→ ValueError 必红
  W5 旧表无日期且不传 --start → ValueError 必红（不退化成 end_date）
  W6 端到端：CLI 不传 start 跑 run_phase_a，断言 fetch_pair 收到的 start=旧表 MIN、
     每票 n_bars 远大于 1（真机 bug 时=1）

用法：python tests/test_prod_fetch_window.py
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import prod_rebuild as PR  # noqa: E402
import rebuild_daily as RD  # noqa: E402

_PASS = 0
_FAIL = 0


def ok(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print("  ✓ %s%s" % (name, ("  — " + detail) if detail else ""))
    else:
        _FAIL += 1
        print("  ✗ %s%s" % (name, ("  — " + detail) if detail else ""))


def _mk_db(dates, with_old=True):
    d = os.path.join(tempfile.gettempdir(), "test_fetch_window")
    if os.path.isdir(d):
        shutil.rmtree(d)
    os.makedirs(d)
    db = os.path.join(d, "sequoia_v2.db")
    c = sqlite3.connect(db)
    if with_old:
        c.execute("CREATE TABLE stock_daily (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT, "
                  "open REAL, high REAL, low REAL, close REAL, volume REAL, turnover REAL, "
                  "UNIQUE(symbol,date))")
        rows = [("600066", dt, 8.0, 8.2, 7.8, 8.1, 1000.0, 2.1e8) for dt in dates]
        c.executemany("INSERT INTO stock_daily(symbol,date,open,high,low,close,volume,turnover) "
                      "VALUES(?,?,?,?,?,?,?,?)", rows)
    c.commit(); c.close()
    return db


def _biz_dates(n):
    """生成 n 个 YYYY-MM-DD（连续自然日足够测试用）。"""
    import datetime as dt
    d0 = dt.date(2021, 1, 4)
    return [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)]


def case_default_window():
    print("\n[W] 抓取窗口解析（resolve_fetch_window）")
    dates = _biz_dates(120)
    db = _mk_db(dates)
    c = sqlite3.connect(db)
    # W1：CLI 不传 start/end → MIN..MAX（关键：不是 MAX..MAX）
    s, e = PR.resolve_fetch_window(c, start_arg="", end_arg="")
    ok("W1 CLI 不传 --start → start=旧表 MIN(date)（非 MAX）",
       s == dates[0] and e == dates[-1] and s != e,
       "start=%s end=%s (MIN=%s MAX=%s)" % (s, e, dates[0], dates[-1]))
    # W2：显式尊重
    s2, e2 = PR.resolve_fetch_window(c, start_arg=dates[10], end_arg=dates[20])
    ok("W2 显式 --start/--end → 尊重", s2 == dates[10] and e2 == dates[20],
       "start=%s end=%s" % (s2, e2))
    # W3：起止同日必红
    try:
        PR.resolve_fetch_window(c, start_arg=dates[5], end_arg=dates[5])
        ok("W3 start==end_date → ValueError 必红", False, "未抛错")
    except ValueError as ex:
        ok("W3 start==end_date → ValueError 必红", "非法抓取窗口" in str(ex),
           str(ex)[:90])
    # W4：倒挂必红
    try:
        PR.resolve_fetch_window(c, start_arg=dates[20], end_arg=dates[10])
        ok("W4 start>end_date → ValueError 必红", False, "未抛错")
    except ValueError as ex:
        ok("W4 start>end_date → ValueError 必红", "非法抓取窗口" in str(ex),
           str(ex)[:90])
    c.close()
    # W5：旧表无日期且不传 start → 必红（不退化）
    db2 = _mk_db([], with_old=True)
    c2 = sqlite3.connect(db2)
    try:
        PR.resolve_fetch_window(c2, start_arg="", end_arg="")
        ok("W5 旧表无日期且不传 --start → ValueError 必红（不退化）", False, "未抛错")
    except ValueError as ex:
        ok("W5 旧表无日期且不传 --start → ValueError 必红（不退化）",
           "MIN(date)" in str(ex) or "拒绝" in str(ex), str(ex)[:90])
    c2.close()


def case_e2e_no_start():
    print("\n[W6] 端到端：CLI 不传 --start 跑阶段A，每票 n_bars 远大于 1")
    dates = _biz_dates(120)
    db = _mk_db(dates)
    old_min, old_max = dates[0], dates[-1]

    # mock fetch_pair：断言收到的 start=旧表MIN，按窗口天数返回 bars（bug 时 start==end 只1行）
    captured = {"start": None, "end": None}
    def fake_fetch(symbol, bs_code, start, end, guard):
        captured["start"], captured["end"] = start, end
        eff = [d for d in dates if start <= d <= end]
        bars = []
        for i, d in enumerate(eff):
            raw_c = 8.0 + i
            bars.append({"date": d, "raw_open": raw_c, "raw_high": raw_c + .2,
                         "raw_low": raw_c - .2, "raw_close": raw_c,
                         "open": raw_c * 40, "high": raw_c * 40 + 8,
                         "low": raw_c * 40 - 8, "close": raw_c * 40,
                         "volume": 1000.0, "turnover": 2.1e8, "adjFactor": 40.0})
        return {"symbol": symbol, "bars": bars,
                "audit": [{"date": b["date"], "raw_close": b["raw_close"],
                           "hfq_close": b["close"], "adjFactor": 40.0} for b in bars]}
    RD.fetch_pair = fake_fetch

    ledger = PR.AuditLedger(
        path=os.path.join(os.path.dirname(db), "prod_rebuild_audit.jsonl"),
        lock_id="winlock", db_abs=db, operator="t", git_user="t", git_commit="x",
        cmd="e2e-no-start", quota_path=os.path.join(os.path.dirname(db), "q.json"),
        symbols_planned=1)
    ledger.start()
    args = SimpleNamespace(symbols="600066", start="", end_date="", tolerance=15)
    paths = PR._resolve_paths(db)
    res = PR.run_phase_a(args, ledger, paths)
    c = sqlite3.connect(db)
    n = c.execute("SELECT COUNT(*) FROM stock_daily_adj").fetchone()[0]
    c.close()
    ok("W6a fetch_pair 收到的 start=旧表 MIN(date)（非 MAX）",
       captured["start"] == old_min, "start=%s MIN=%s" % (captured["start"], old_min))
    ok("W6b 每票 n_bars 远大于 1（真机 bug 时=1）", n > 100,
       "n_bars=%d" % n)
    ok("W6c 阶段A完成判定 ok=True", res["ok"] is True)
    # fetch_window 审计含来源标注
    recs = PR.AuditLedger.read_all(paths["audit"])
    fw = [r for r in recs if r.get("name") == "fetch_window"]
    ok("W6d 审计记录 fetch_window 且 start_source=old_table_min",
       len(fw) == 1 and fw[0].get("start_source") == "old_table_min",
       "rec=%s" % ({k: fw[0].get(k) for k in ("start", "end_date", "start_source")} if fw else None))


def main():
    print("=" * 64)
    print("test_prod_fetch_window — 真机 start 默认值 bug 回归")
    print("=" * 64)
    case_default_window()
    case_e2e_no_start()
    print("\n" + "=" * 64)
    print("RESULT: pass=%d fail=%d" % (_PASS, _FAIL))
    print("=" * 64)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
