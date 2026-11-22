# -*- coding: utf-8 -*-
"""V1-5/6 + V4-10/11 演练：写盘目标隔离 + 阶段A写满 + 旧表哈希不变 + 面板端到端。"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = r"D:\program\投资记录\sequoia-service"
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
TEMP = tempfile.gettempdir()
SENT = os.path.join(TEMP, "prod_rebuild_e2e")
_PASS = 0
_FAIL = 0


def ok(name, cond, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print("  ✓ %s%s" % (name, ("  — " + detail) if detail else ""))
    else:
        _FAIL += 1
        print("  ✗ %s%s" % (name, ("  — " + detail) if detail else ""))


def mk_pair(sym, dates):
    bars = []
    for i, d in enumerate(dates):
        raw_c = 8.0 + i
        hfq_c = raw_c * 40.0
        bars.append({
            "date": d,
            "raw_open": raw_c, "raw_high": raw_c + 0.2, "raw_low": raw_c - 0.2,
            "raw_close": raw_c,
            "open": hfq_c, "high": hfq_c + 8, "low": hfq_c - 8, "close": hfq_c,
            "volume": 1000.0 + i, "turnover": 218804074.0 + i,
            "adjFactor": 40.0,
        })
    return {"symbol": sym, "bars": bars,
            "audit": [{"date": b["date"], "raw_close": b["raw_close"],
                       "hfq_close": b["close"], "adjFactor": 40.0} for b in bars]}


def make_db(with_old=True, with_panel=False):
    if os.path.isdir(SENT):
        shutil.rmtree(SENT)
    os.makedirs(SENT)
    db = os.path.join(SENT, "sequoia_v2.db")
    c = sqlite3.connect(db)
    if with_old:
        c.execute("CREATE TABLE stock_daily (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT, "
                  "open REAL, high REAL, low REAL, close REAL, volume REAL, turnover REAL, "
                  "UNIQUE(symbol,date))")
        rows = [(s, "2021-01-%02d" % i, 1.0, 1.0, 1.0, 8.9 + i, 1000.0, 218804074.0 + i)
                for s in ("600066", "601919", "300750") for i in range(1, 6)]
        c.executemany("INSERT INTO stock_daily(symbol,date,open,high,low,close,volume,turnover) "
                      "VALUES(?,?,?,?,?,?,?,?)", rows)
    if with_panel:
        c.execute("CREATE TABLE factor_panel (date TEXT, symbol TEXT, factor TEXT, value REAL, "
                  "PRIMARY KEY(date,symbol,factor))")
        c.execute("CREATE INDEX IF NOT EXISTS idx_factor_date ON factor_panel(factor,date)")
        c.execute("INSERT INTO factor_panel VALUES('2020-01-01','600066','mom20',0.1)")
    c.commit(); c.close()
    return db


def hash_table(db, table):
    c = sqlite3.connect(db)
    try:
        rows = c.execute("SELECT * FROM %s ORDER BY 1,2,3" % table).fetchall()
        return hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()
    finally:
        c.close()


def case_v1_6_phase_a():
    print("\n[V1-5/6] 阶段A写盘目标注入：影子表有数据、旧 stock_daily 哈希不变")
    import prod_rebuild as PR
    import rebuild_daily as RD
    db = make_db(with_old=True)
    old_hash = hash_table(db, "stock_daily")
    _c0 = sqlite3.connect(db)
    old_rows = _c0.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
    _c0.close()

    # mock 联网抓取：patch 两边模块里的 fetch_pair
    dates = ["2021-01-0%d" % i for i in range(1, 6)]
    def fake_fetch(symbol, bs_code, start, end, guard):
        return mk_pair(symbol, dates)
    RD.fetch_pair = fake_fetch

    from types import SimpleNamespace
    ledger = PR.AuditLedger(
        path=os.path.join(SENT, "prod_rebuild_audit.jsonl"),
        lock_id="e2elock1", db_abs=db, operator="tester", git_user="tester",
        git_commit="x", cmd="e2e", quota_path=os.path.join(SENT, "bs_quota_prod.json"),
        symbols_planned=3)
    ledger.start()
    args = SimpleNamespace(symbols="600066,601919,300750", start="2021-01-01",
                           end_date="2021-01-05", tolerance=15, quota_path="")
    paths = PR._resolve_paths(db)
    res = PR.run_phase_a(args, ledger, paths)

    c = sqlite3.connect(db)
    raw_new = c.execute("SELECT COUNT(*) FROM stock_daily_raw_new").fetchone()[0]
    adj = c.execute("SELECT COUNT(*) FROM stock_daily_adj").fetchone()[0]
    cols = [r[1] for r in c.execute("PRAGMA table_info(stock_daily_adj)")]
    old_rows_after = c.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
    c.close()
    ok("V1-6a 影子表 stock_daily_raw_new 有数据", raw_new == 15, "rows=%d" % raw_new)
    ok("V1-6b 影子表 stock_daily_adj 有数据", adj == 15, "rows=%d" % adj)
    ok("V1-6c 两影表行数相等（L1）", raw_new == adj)
    ok("V1-6d adj 表金额列是 turnover", "turnover" in cols and "amount" not in cols,
       "cols=%s" % cols)
    ok("V1-6e 旧 stock_daily 行数不变", old_rows_after == old_rows,
       "%d→%d" % (old_rows, old_rows_after))
    ok("V1-6f 旧 stock_daily 内容哈希不变（一个字节未改）",
       hash_table(db, "stock_daily") == old_hash)
    ok("V1-6g 阶段A完成判定 ok=True", res["ok"] is True,
       "l1=%s l2missing=%d l3gaps=%d" % (res["verdict"]["l1"]["ok"],
          len(res["verdict"]["l2"]["missing"]), len(res["verdict"]["l3"]["gap_symbols"])))
    recs = PR.AuditLedger.read_all(paths["audit"])
    sd = [r for r in recs if r.get("event") == "SYMBOL_DONE"]
    ok("V1-6h SYMBOL_DONE 携带 write_targets（事后可核写进哪张表）",
       len(sd) == 3 and all(r.get("write_targets", {}).get("raw") == "stock_daily_raw_new"
                            for r in sd), "SYMBOL_DONE数=%d" % len(sd))


def run_rebuild_panel_sentinel(db):
    """用正式（未改表名）factor_panel.py + rebuild_panel.py，不带 --no-swap。"""
    e = os.environ.copy()
    e["SEQUOIA_PROD_REBUILD"] = ""  # 确保不触发 prod 语义
    cmd = [sys.executable, "-B", os.path.join(ROOT, "rebuild_panel.py"),
           "--db", db, "--start", "2021-01-01", "--end", "2021-01-05",
           "--symbols", "600066,601919,300750", "--workers", "1", "--commit-every", "1000"]
    p = subprocess.run(cmd, env=e, cwd=ROOT, capture_output=True, text=True, timeout=120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def case_v4_10_11_panel():
    print("\n[V4-10/11] 面板端到端：预置旧 factor_panel → 正式替换链 + 校验失败不替换")
    db = make_db(with_old=True, with_panel=True)
    rc, out = run_rebuild_panel_sentinel(db)
    c = sqlite3.connect(db)
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    idx = {r[1] for r in c.execute("PRAGMA index_list(factor_panel)")}
    fp_rows = c.execute("SELECT COUNT(*) FROM factor_panel").fetchone()[0]
    new_exists = "factor_panel_new" in tables
    c.close()
    info_path = os.path.join(SENT, "panel_rebuild.json")
    info = json.load(open(info_path, encoding="utf-8")) if os.path.exists(info_path) else {}
    ok("V4-10a rebuild_panel 正式路径 exit=0", rc == 0,
       "rc=%d tail=%s" % (rc, out.strip().splitlines()[-1] if out.strip() else ""))
    ok("V4-10b factor_panel 存在且行数>0", "factor_panel" in tables and fp_rows > 0,
       "rows=%d" % fp_rows)
    ok("V4-10c factor_panel_new 已不存在（RENAME 完成）", not new_exists)
    ok("V4-10d idx_factor_date 索引存在", "idx_factor_date" in idx, "indexes=%s" % sorted(idx))
    ok("V4-10e panelRebuildId 已登记（factor_ts 可命中）", bool(info.get("rebuildId")),
       "rebuildId=%s" % info.get("rebuildId"))

    # V4-11 负向：真的走到 :262 校验分支（n_new==0）→ 放弃替换、旧表不动。
    # 构造：symbol 存在（list_symbols 能选到），但只有 1 根 bar → 24 个滚动因子全 NaN
    #       → rows=[] → factor_panel_new 写 0 行 → n_new==0 命中放弃替换分支。
    db2 = make_db(with_old=True, with_panel=True)
    c = sqlite3.connect(db2)
    c.execute("DELETE FROM stock_daily")
    c.execute("INSERT INTO stock_daily(symbol,date,open,high,low,close,volume,turnover) "
              "VALUES('600066','2021-01-01',8.0,8.1,7.9,8.0,1000.0,2.1e8)")
    c.commit(); c.close()
    before_hash = hash_table(db2, "factor_panel")
    rc2, out2 = run_rebuild_panel_sentinel_nan(db2)
    after_hash = hash_table(db2, "factor_panel")
    c = sqlite3.connect(db2)
    tables2 = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    c.close()
    ok("V4-11a 真走到 n_new==0 校验分支（放弃替换）",
       "放弃替换" in out2, "rc=%d tail=%s" % (rc2, out2.strip().splitlines()[-1] if out2.strip() else ""))
    ok("V4-11b 校验不通过时旧 factor_panel 保持不动（哈希一致）",
       after_hash == before_hash, "hash_equal=%s" % (after_hash == before_hash))
    ok("V4-11c 校验不通过时 factor_panel_new 未被 RENAME 成 factor_panel",
       "factor_panel_new" in tables2 and "factor_panel" in tables2)


def run_rebuild_panel_sentinel_nan(db):
    e = os.environ.copy()
    cmd = [sys.executable, "-B", os.path.join(ROOT, "rebuild_panel.py"),
           "--db", db, "--start", "2021-01-01", "--end", "2021-01-05",
           "--symbols", "600066", "--workers", "1"]
    p = subprocess.run(cmd, env=e, cwd=ROOT, capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    print("=" * 68)
    print("V1-5/6 + V4-10/11 隔离端到端演练")
    print("=" * 68)
    case_v1_6_phase_a()
    case_v4_10_11_panel()
    print("\n" + "=" * 68)
    print("RESULT: pass=%d fail=%d" % (_PASS, _FAIL))
    print("=" * 68)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
