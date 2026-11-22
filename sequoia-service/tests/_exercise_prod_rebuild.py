# -*- coding: utf-8 -*-
"""隔离流程层演练主脚本（方案 R4，V1/V3/V4）。

哨兵库全部在 C 盘 temp；通过 monkeypatch PROD_DB 指向哨兵，绝碰生产 data/。
每个用例打印 PASS/FAIL + 真实数字，失败不中断，最后汇总。
"""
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
SENT = os.path.join(TEMP, "prod_rebuild_sentinel")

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


def fresh_sentinel(with_old_tables=True, with_old_panel=False):
    if os.path.isdir(SENT):
        shutil.rmtree(SENT)
    os.makedirs(SENT, exist_ok=True)
    db = os.path.join(SENT, "sequoia_v2.db")
    c = sqlite3.connect(db)
    if with_old_tables:
        c.execute("CREATE TABLE stock_daily (id INTEGER PRIMARY KEY, symbol TEXT, "
                  "date TEXT, open REAL, high REAL, low REAL, close REAL, "
                  "volume REAL, turnover REAL, UNIQUE(symbol,date))")
        # 预置旧 qfq 表 3 票若干行（内容用于哈希比对）
        rows = []
        for sym in ("600066", "601919", "300750"):
            for i in range(1, 6):
                rows.append((sym, "2021-01-%02d" % i, 1.0, 1.0, 1.0,
                             8.9 + i, 1000.0, 218804074.0 + i))
        c.executemany("INSERT INTO stock_daily(symbol,date,open,high,low,close,volume,turnover) "
                      "VALUES(?,?,?,?,?,?,?,?)", rows)
    if with_old_panel:
        c.execute("CREATE TABLE factor_panel (date TEXT, symbol TEXT, factor TEXT, "
                  "value REAL, PRIMARY KEY(date,symbol,factor))")
        c.execute("INSERT INTO factor_panel VALUES('2020-01-01','600066','mom20',0.1)")
    c.commit()
    c.close()
    return db


def run_cli(env, *args):
    """子进程跑 prod_rebuild.py CLI，返回 (rc, stdout+stderr)。"""
    e = os.environ.copy()
    for k in ("SEQUOIA_PROD_REBUILD",):
        e.pop(k, None)
    e.update(env or {})
    cmd = [sys.executable, "-B", os.path.join(ROOT, "prod_rebuild.py")] + list(args)
    p = subprocess.run(cmd, env=e, cwd=ROOT, capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def audit_records(db):
    path = os.path.join(os.path.dirname(db), "prod_rebuild_audit.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(x) for x in open(path, encoding="utf-8") if x.strip()]


def case_v1_3_four_locks():
    print("\n[V1-3] 四把锁三负向用例（缺一即 exit≠0 且不写库、不写 START）")
    sentinel_db = fresh_sentinel()

    # 用环境变量把 PROD_DB 指到哨兵：prod_rebuild._resolve_paths 读模块常量，
    # 这里用 -c 注入 PR.PROD_DB 后调 main（等价于哨兵场景，不碰生产）。
    def probe(env_patch, cli_args, label):
        code = (
            "import sys;sys.path.insert(0,r'%s');import prod_rebuild as PR;"
            "PR.PROD_DB=r'%s';sys.exit(PR.main(%r))"
            % (ROOT, sentinel_db, list(cli_args)))
        e = os.environ.copy()
        e.pop("SEQUOIA_PROD_REBUILD", None)
        e.update(env_patch)
        p = subprocess.run([sys.executable, "-B", "-c", code], env=e,
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        recs = audit_records(sentinel_db)
        return p.returncode, (p.stdout or "") + (p.stderr or ""), recs

    # 负向1：缺 --i-know-prod（env 齐、--yes 齐）
    rc, out, recs = probe({"SEQUOIA_PROD_REBUILD": "1"},
                          ["--yes", "--phase", "a"], "no-flag")
    ok("V1-3a 缺 --i-know-prod → exit≠0 且无 START",
       rc != 0 and len(recs) == 0, "rc=%d START数=%d" % (rc, len(recs)))

    # 负向2：缺 --yes（env 齐、flag 齐；非交互）
    rc, out, recs = probe({"SEQUOIA_PROD_REBUILD": "1"},
                          ["--i-know-prod", "--phase", "a"], "no-yes")
    ok("V1-3b 缺 --yes（非交互）→ exit≠0 且无 START",
       rc != 0 and len(recs) == 0, "rc=%d START数=%d" % (rc, len(recs)))

    # 负向3：缺环境变量（flag 齐、--yes 齐）
    rc, out, recs = probe({}, ["--i-know-prod", "--yes", "--phase", "a"], "no-env")
    ok("V1-3c 缺 SEQUOIA_PROD_REBUILD=1 → exit≠0 且无 START",
       rc != 0 and len(recs) == 0, "rc=%d START数=%d" % (rc, len(recs)))

    # 写库也未发生：哨兵库行数仍 = 5×3=15
    c = sqlite3.connect(sentinel_db)
    n = c.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
    c.close()
    ok("V1-3d 三负向用例后哨兵旧表行数不变（=15）", n == 15, "rows=%d" % n)


def case_v1_4_sentinel_audit():
    print("\n[V1-4] 正向哨兵：三令牌齐备，审计 db 字段=哨兵真路径")
    sentinel_db = fresh_sentinel()
    code = (
        "import sys;sys.path.insert(0,r'%s');import prod_rebuild as PR;"
        "PR.PROD_DB=r'%s';sys.exit(PR.main(['--i-know-prod','--yes']))"
        % (ROOT, sentinel_db))
    e = os.environ.copy()
    e["SEQUOIA_PROD_REBUILD"] = "1"
    p = subprocess.run([sys.executable, "-B", "-c", code], env=e, cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    recs = audit_records(sentinel_db)
    starts = [r for r in recs if r.get("event") == "START"]
    ok("V1-4a 三令牌齐备 → exit=0", p.returncode == 0,
       "rc=%d out=%s" % (p.returncode, (p.stdout or "")[:80]))
    ok("V1-4b 恰好一条 START 且无写盘", len(starts) == 1, "START数=%d" % len(starts))
    if starts:
        ok("V1-4c 审计 db 字段 = 哨兵路径（非写死生产）",
           os.path.normcase(os.path.abspath(starts[0]["db"])) ==
           os.path.normcase(os.path.abspath(sentinel_db)),
           "db=%s" % starts[0]["db"])
        ok("V1-4d START 带 lock_id/operator/git_user/host/quota_path",
           all(k in starts[0] for k in ("lock_id", "operator", "git_user",
                                        "host", "quota_path", "tables")))


def case_v3_4_atomic():
    print("\n[V3-4] 原子性元测试：第二条 ALTER 失败 → ROLLBACK 后三表名一致、旧表可读")
    db = fresh_sentinel()
    c = sqlite3.connect(db)
    # 建影子表 + legacy 目标不存在，模拟阶段 B 前的三表态
    c.execute("CREATE TABLE stock_daily_raw_new (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT)")
    c.execute("CREATE TABLE stock_daily_adj (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT)")
    before = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    before_rows = c.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
    c.close()
    import prod_rebuild as PR
    c = sqlite3.connect(db)
    ok("V3-4a 注入 fail_at=2 → phase_b_switch 返回 False（已 ROLLBACK）",
       PR.phase_b_switch(c, None, fail_at=2) is False)
    after = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    after_rows = c.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
    ok("V3-4b ROLLBACK 后表名集合与事务前一致", before == after,
       "before=%s after=%s" % (sorted(before), sorted(after)))
    ok("V3-4c 旧 stock_daily 仍可读、行数不变", after_rows == before_rows,
       "rows=%d" % after_rows)
    ok("V3-4d 未产生 legacy 表（第二步前失败，第一步也回滚）",
       "stock_daily_legacy_qfq" not in after)
    c.close()


def case_v4_3_rollback():
    print("\n[V4-3] 回滚演练：阶段 B COMMIT 后反向改名 → 旧表行数/内容哈希回到切换前")
    import prod_rebuild as PR
    db = fresh_sentinel()
    c = sqlite3.connect(db)
    old_hash = c.execute("SELECT group_concat(symbol||date||close) FROM "
                         "(SELECT symbol,date,close FROM stock_daily ORDER BY symbol,date)").fetchone()[0]
    c.execute("CREATE TABLE stock_daily_raw_new (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT)")
    c.execute("CREATE TABLE stock_daily_adj (id INTEGER PRIMARY KEY, symbol TEXT, date TEXT)")
    c.commit()
    # 正常阶段 B
    ok("V4-3a phase_b_switch 成功", PR.phase_b_switch(c, None) is True)
    names_mid = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    ok("V4-3b 切换后 legacy 就位、raw_new 消失",
       "stock_daily_legacy_qfq" in names_mid and "stock_daily_raw_new" not in names_mid)
    # 反向回滚
    ok("V4-3c rollback_switch 成功", PR.rollback_switch(c, None) is True)
    names_back = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    new_hash = c.execute("SELECT group_concat(symbol||date||close) FROM "
                         "(SELECT symbol,date,close FROM stock_daily ORDER BY symbol,date)").fetchone()[0]
    ok("V4-3d 回滚后三表名回到切换前",
       "stock_daily" in names_back and "stock_daily_raw_new" in names_back
       and "stock_daily_legacy_qfq" not in names_back,
       "names=%s" % sorted(names_back))
    ok("V4-3e 旧 qfq 表内容哈希不变（一个字节未改）", old_hash == new_hash,
       "hash_equal=%s" % (old_hash == new_hash))
    c.close()


def case_v4_8_9_scheduler_tristate():
    print("\n[V4-8/9] 停调度三态：逐态存在性/字节一致，路径=scheduler_config.json")
    import prod_rebuild as PR
    for state in ("nonexistent", "enabled_true", "enabled_false"):
        cfg = os.path.join(SENT, "scheduler_config.json")
        if os.path.exists(cfg):
            os.remove(cfg)
        if state == "enabled_true":
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "sync_time": "16:00", "scan_time": "16:10",
                           "factor_time": "16:30"}, f)
            raw_before = open(cfg, "rb").read()
        elif state == "enabled_false":
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": False, "sync_time": "17:00"}, f)
            raw_before = open(cfg, "rb").read()
        else:
            raw_before = None

        backup = PR.pause_scheduler(cfg, None, check_inflight=False)
        existed_paused = os.path.exists(cfg)
        enabled_during = (json.load(open(cfg, encoding="utf-8")).get("enabled")
                          if existed_paused else None)
        ok("V4-8[%s] 暂停后 enabled=false（或文件不存在态特殊）" % state,
           (not existed_paused) or (enabled_during is False),
           "existed=%s enabled=%s" % (existed_paused, enabled_during))
        ok("V4-9[%s] 审计 config_path 指向 scheduler_config.json" % state,
           os.path.basename(backup["config_path"]) == "scheduler_config.json",
           "path=%s" % backup["config_path"])
        ok("V4-8[%s] config_existed 记录正确" % state,
           backup["config_existed"] == (state != "nonexistent"))
        ok("V4-8[%s] already_paused 记录正确" % state,
           backup["already_paused"] == (state == "enabled_false"))

        PR.resume_scheduler(backup, None)
        if state == "nonexistent":
            ok("V4-8[nonexistent] 恢复后文件必须不存在", not os.path.exists(cfg))
        else:
            raw_after = open(cfg, "rb").read()
            ok("V4-8[%s] 恢复后字节逐态一致" % state, raw_after == raw_before,
               "byte_equal=%s" % (raw_after == raw_before))


def case_v3_6_l1l2l3():
    print("\n[V3-6] L1/L2/L3 必红必绿（注入假缺口报红 + 正常样本报绿）")
    import prod_rebuild as PR
    base = dict(
        raw_count=10, adj_count=10,
        old_symbols={"A", "B", "C"}, new_symbols={"A", "B", "C"},
        skipped={}, gap_decisions={}, coverage={}, tolerance=15)
    # 绿
    g = PR.verify_three_levels(**base)
    ok("V3-6 正常样本 L1/L2/L3 全绿", g["ok"] is True,
       "l1=%s l2=%s l3=%s" % (g["l1"]["ok"], g["l2"]["ok"], g["l3"]["ok"]))
    # 红1：L1 行数不等
    r1 = PR.verify_three_levels(**{**base, "raw_count": 10, "adj_count": 9})
    ok("V3-6 注入 L1 行数不等 → 必红", r1["ok"] is False and r1["l1"]["ok"] is False)
    # 红2：L2 缺失票无结论
    r2 = PR.verify_three_levels(**{**base, "new_symbols": {"A", "B"}})
    ok("V3-6 注入缺失票 C 无结论 → 必红",
       r2["ok"] is False and r2["l2"]["ok"] is False,
       "undecided=%s" % [m["symbol"] for m in r2["l2"]["missing"] if not m["decided"]])
    # 绿2：缺失票给结论后 L2 转绿
    r2g = PR.verify_three_levels(**{**base, "new_symbols": {"A", "B"},
                                     "skipped": {"C": "退市，人工确认"}})
    ok("V3-6 缺失票 C 补结论 → L2 转绿", r2g["l2"]["ok"] is True)
    # 红3：L3 gap>15 无结论
    cov = {"A": {"new_max": "2021-01-01", "old_max": "2021-03-01"}}  # gap≈59
    r3 = PR.verify_three_levels(**{**base, "coverage": cov})
    ok("V3-6 注入 gap>15 无结论 → 必红",
       r3["ok"] is False and r3["l3"]["ok"] is False,
       "gaps=%s" % [x["gap_days"] for x in r3["l3"]["gap_symbols"]])
    # 绿3：给结论后 L3 转绿
    r3g = PR.verify_three_levels(**{**base, "coverage": cov,
                                     "gap_decisions": {"A": "确认正常，源端休市"}})
    ok("V3-6 gap 给结论 → L3 转绿", r3g["l3"]["ok"] is True)


def main():
    os.makedirs(SENT, exist_ok=True)
    print("=" * 68)
    print("隔离流程层演练（哨兵=%s）" % SENT)
    print("=" * 68)
    case_v1_3_four_locks()
    case_v1_4_sentinel_audit()
    case_v3_4_atomic()
    case_v4_3_rollback()
    case_v4_8_9_scheduler_tristate()
    case_v3_6_l1l2l3()
    print("\n" + "=" * 68)
    print("RESULT: pass=%d fail=%d" % (_PASS, _FAIL))
    print("=" * 68)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
