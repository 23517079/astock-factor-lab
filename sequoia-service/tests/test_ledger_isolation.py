#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_ledger_isolation.py — QA P0 护栏：探针全链路隔离（绝不写生产库/缓存）。

背景（QA 2026-11-19）：端到端探针用 `run_pipeline(db=<临时库>)` 跑真链路，
产物 JSON 全被重定向到临时目录，但 `step_ledger` 当时把 DSN 写死成模块常量
`DB`（生产库），导致 10 行合成决策穿进生产 `decision_ledger`。`prod_guard`
只快照 `data/*.json`，看不见 SQLite 账本，所以旧护栏全绿也拦不住。

本测试证明两件事，且都有牙齿：

  1. **行为**：把模块常量 `RP.DB` 改指向一个"哨兵生产库"（临时全量库，含
     stock_daily），再用 `run_pipeline(db=<隔离临时库>)` 跑真链路。断言
     - 账本写入落在隔离库（decision_ledger 有行）；
     - 哨兵生产库零写入（decision_ledger 仍为空）。
     若有人把 `step_ledger` 的 DSN 改回硬编码 `DB`，哨兵会被写 → 判红。
  2. **源码**：AST 断言 `run_factor_pipeline.py` 里 `step_ledger` 的第一个实参
     是 `db`（形参）而非 `DB`（模块常量），showStats 的 connect 同理；并附
     元测试——喂一段故意写死 `DB` 的假源码，断言该检查会判红（防永真式）。

3. **全写盘点隔离（2026-11-19 P0）**：`run_pipeline(db=<临时库>)` 时，不仅账本，
   panel_cache / factor_run / factor_ts / rolling / score / export 全都跟随 db。
   用"哨兵生产目录"承接所有生产默认路径，跑一次真链路后断言哨兵的
   panel_cache npy shape + meta.sig + 账本表 + JSON 全部逐字节不变；再故意把
   隔离函数打桩成 no-op 重跑，断言哨兵**确实被写**（证明断言有牙齿，不是永真式）。

全程只读真实生产 `data/`（prod_guard.snapshot），从不 sqlite 连接生产库；所有
"生产默认路径"都被改成哨兵临时目录，绝不把合成样本写进真实生产。
"""

from __future__ import annotations

import ast
import os
import shutil
import sqlite3
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import outcome_ledger as OL                        # noqa: E402
import prod_guard                                  # noqa: E402
import run_factor_pipeline as RP                   # noqa: E402
import test_incremental_panel as IP                # noqa: E402 — 复用合成夹具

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


def ledger_count(path: str, table: str = "decision_ledger") -> int:
    """只读数行数；表不存在（从未被 ledger 打开）视为 0。"""
    if not os.path.isfile(path):
        return 0
    conn = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"),
                           uri=True, timeout=10)
    try:
        try:
            return int(conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0])
        except sqlite3.OperationalError:
            return 0
    finally:
        conn.close()


# ── 1. 源码级隔离断言（快、确定、有元测试牙齿） ──────────────
def _first_arg_is(call_node: ast.Call, want: str) -> bool:
    return bool(call_node.args) and isinstance(call_node.args[0], ast.Name) \
        and call_node.args[0].id == want


def _ledger_call_first_args(src: str) -> list:
    """返回源码中所有 `step_ledger(...)` 调用的第一个实参（Name id 或 repr）。"""
    out = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else "")
        if name == "step_ledger" and node.args:
            a = node.args[0]
            out.append(a.id if isinstance(a, ast.Name) else ast.dump(a))
    return out


def _connect_db_args(src: str) -> list:
    out = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "connect" and node.args:
            a = node.args[0]
            out.append(a.id if isinstance(a, ast.Name) else ast.dump(a))
    return out


def case_source_guard() -> None:
    print("\n[1] 源码护栏：step_ledger / showStats 用形参 db，不用模块常量 DB")
    with open(os.path.join(HERE, "run_factor_pipeline.py"), encoding="utf-8") as fh:
        src = fh.read()
    # 写盘点的绑定**实现**已抽到 io_bindings.py（T12 缺口 2）；调用点仍在
    # run_factor_pipeline.py。两文件都读，正文扫 io_bindings、调用点扫 pipeline。
    with open(os.path.join(HERE, "io_bindings.py"), encoding="utf-8") as fh:
        src_io = fh.read()
    firsts = _ledger_call_first_args(src)
    ok("step_ledger 调用的第一实参是 db（不是生产常量 DB）",
       bool(firsts) and all(a == "db" for a in firsts), str(firsts))
    ok("源码不存在 step_ledger(DB, ...) 写法", "DB" not in firsts, str(firsts))
    connects = _connect_db_args(src)
    ok("没有 sqlite3.connect(DB, ...)（showStats 也跟随本次 db）",
       "DB" not in connects, str(sorted(set(connects))))

    # 元测试：故意把 DSN 写死成 DB 的假源码，本检查必须判红（不是永真式）
    fake = ("def f(db):\n"
            "    OL.step_ledger(DB, score, fp, cfg, as_of, rid)\n"
            "    lconn = sqlite3.connect(DB)\n")
    fake_firsts = _ledger_call_first_args(fake)
    fake_connects = _connect_db_args(fake)
    ok("元测试：写死 DB 的假 step_ledger 调用会被判红",
       any(a != "db" for a in fake_firsts), str(fake_firsts))
    ok("元测试：写死 DB 的假 connect 会被判红",
       "DB" in fake_connects, str(fake_connects))

    # ── 关键：证明「扫描目标是真的、不是空壳」 ──
    # 1) io_bindings.py 必须真的定义 run_io_bindings 且含全部写盘点绑定；
    # 2) run_factor_pipeline.py 必须真的调用这三个 wrapper。
    # 若将来有人把实现又搬走/改空，下面第一条会先红（扫不到函数定义），
    # 而不是让逐项检查「因为没有内容所以碰巧满足不在」而空过。
    ok("io_bindings.py 定义了 run_io_bindings（正文非空，防空壳）",
       "def run_io_bindings(" in src_io, "len=%d" % len(src_io))
    ok("run_factor_pipeline.py 保留三个 wrapper 名（供本护栏扫描）",
       all(("def %s(" % n) in src for n in
           ("_run_io_bindings", "_apply_run_io_bindings", "_restore_run_io_bindings")))

    # 全写盘点：实现必须覆盖每个"模块常量/环境变量"写盘点（扫 io_bindings.py）。
    # 这是 2026-11-19 事故的直接原因（panel_cache 写盘点漏绑 → 24 npy 写坏）。
    # 源码里用的是 _attr(RE, "OUT_DEFAULT" ...) / _attr(FS, "EVAL" ...) 形式，
    # 逐个用子串核对；少任何一个（如 panel_cache）都判红。
    binding_checks = {
        "factor_run.json": 'FACTOR_RUN_PATH", "factor_run.json"' in src_io,
        "factor_run.lock": 'FACTOR_RUN_LOCK_PATH", "factor_run.lock"' in src_io,
        "factor_ts 目录": 'FACTOR_TS_DIR", "factor_ts"' in src_io,
        "panel_rebuild.json": 'PANEL_REBUILD_PATH", "panel_rebuild.json"' in src_io,
        "factor_eval.json": 'FACTOR_EVAL_PATH", "factor_eval.json"' in src_io,
        "rolling OUT_DEFAULT": '_attr(RE, "OUT_DEFAULT"' in src_io,
        "FS.EVAL": '_attr(FS, "EVAL"' in src_io,
        "FS.OUT": '_attr(FS, "OUT"' in src_io,
        "EFA.EVAL": '_attr(EFA, "EVAL"' in src_io,
        "EFA.SEG": '_attr(EFA, "SEG"' in src_io,
        "EFA.OUT": '_attr(EFA, "OUT"' in src_io,
        "panel_cache 隔离": 'PC.bind_cache_dir_for_run(db)' in src_io,
        "调用 _run_io_bindings": '_run_io_bindings(db)' in src,
        "调用 _apply": '_apply_run_io_bindings(io_swaps)' in src,
        "调用 _restore": '_restore_run_io_bindings(io_swaps, io_pc_token)' in src,
    }
    for label, present in binding_checks.items():
        ok("写盘点已绑定：%s" % label, present)
    # 元测试 1：故意删掉 io_bindings 里 panel_cache 绑定的源码，必须判红（防永真式）
    ok("元测试：缺 panel_cache 绑定的 io_bindings 源码会被判红",
       'PC.bind_cache_dir_for_run(db)' not in
       src_io.replace('pc_token = PC.bind_cache_dir_for_run(db)', 'pc_token = None'))
    # 元测试 2：把函数体搬空（只剩 def + return）时，写盘点检查必须红 —— 证明这些
    # 断言真的在扫函数体内容，而不是「因为文件里没有所以碰巧满足不在」。
    hollow = "def run_io_bindings(db, prod_db=None):\n    return [], None\n"
    hollow_present = ('FACTOR_RUN_PATH", "factor_run.json"' in hollow)
    ok("元测试：空壳 run_io_bindings 会让写盘点检查判红（非空壳化）",
       not hollow_present, "hollow 里应扫不到绑定串")


# ── 2. 行为护栏：真链路跑探针，哨兵生产库零写入 ───────────────
def case_behavior_guard(tmp: str) -> None:
    print("\n[2] 行为护栏：run_pipeline(db=<隔离库>) 跑真链路，哨兵生产库零写入")
    import factor_run as FR
    import panel_cache as PC
    import factor_ts as TS
    import rolling_eval as RE
    import factor_score as FS
    import export_factor_api as EFA

    isolated_db = os.path.join(tmp, "isolated_pipe.db")
    sentinel_db = os.path.join(tmp, "SENTINEL_prod.db")   # 冒充"生产库"

    # 两个完全同构的全量合成库（含 stock_daily + factor_panel）。
    # 哨兵必须有 stock_daily：这样万一有人把 DSN 改回 DB，settle 能成功
    # commit，哨兵就会真的多出行 —— 断言才会判红（牙齿）。
    conn, symbols, dates = IP.make_db(isolated_db, n_symbols=40,
                                       n_dates=IP.N_DATES, seed=7)
    sconn, _, _ = IP.make_db(sentinel_db, n_symbols=40,
                             n_dates=IP.N_DATES, seed=7)
    sconn.close()
    # 哨兵先建好账本表，保证下面数行数时表一定存在（0 也是明确证据）。
    sc = sqlite3.connect(sentinel_db)
    OL.init_schema(sc)
    sc.commit()
    sc.close()
    s_before = ledger_count(sentinel_db)
    i_before = ledger_count(isolated_db)
    ok("夹具前置：哨兵/隔离库账本初始都为空",
       s_before == 0 and i_before == 0, "sentinel=%d isolated=%d" % (s_before, i_before))

    iso = IP._isolate(tmp, "iso")
    paths = iso["paths"]
    before_prod = prod_guard.snapshot()
    old_db_const = RP.DB
    old_min = RP.DEFAULTS["minSymbolsPerDay"]
    old_stk = RP.DEFAULTS["minStocks"]
    old_step = OL.step_ledger
    captured: dict = {}

    # 合成的 1 因子小样本 score 只产 0 只票，会让"隔离目标有写入"变成空断言。
    # 这里在 **pipeline 调用 step_ledger 的那一刻**注入一份确定性 picks 载荷：
    # DSN 仍是流水线真实传进来的那个（这正是要测的 bug 点），只有载荷内容被
    # 换成一个"探针名单"。于是 DSN 选对→隔离库得 2 行、哨兵 0 行；DSN 选错
    # （写死 DB）→哨兵得 2 行 → "哨兵零写入"断言判红。牙齿在 DSN，不在载荷。
    probe_payload = {
        "picks": {"date": dates[-5], "picks": [
            {"symbol": symbols[0], "rank": 1, "score": 1.0, "close": 10.0,
             "universe": 40, "percentile": 0.1, "validFactors": 3},
            {"symbol": symbols[1], "rank": 2, "score": 0.9, "close": 20.0,
             "universe": 40, "percentile": 0.2, "validFactors": 3}]},
        "weights": {"mom20": 1.0}, "factorMeta": {},
        "evidenceGate": {"level": "insufficient", "passed": False},
    }

    def spy_step(conn_source_dsn, score_result, factor_score_json, config,
                 as_of, run_id, verbose=True):
        captured["dsn"] = str(conn_source_dsn)
        return old_step(conn_source_dsn, score_result, probe_payload,
                        config, as_of, run_id, verbose=verbose)

    try:
        # 把"生产库常量"改指向哨兵。修复后 step_ledger 用形参 db，
        # 这个值对账本目标没有任何影响 —— 哨兵应保持 0。
        RP.DB = sentinel_db
        OL.step_ledger = spy_step
        RP.DEFAULTS["minSymbolsPerDay"] = 10
        RP.DEFAULTS["minStocks"] = 10
        conn.executemany(IP.INSERT_PANEL,
                         [(dates[0], symbols[0], f, 0.0) for f in IP.all_names()])
        conn.commit()
        PC.reset_memo()
        PC.ensure(conn, IP.all_names(), min_rows=0, verbose=False)
        IP._write_eval(paths["eval"], IP.all_names(), dates)

        res = RP.run_pipeline(db=isolated_db, trigger="manual",
                              workers=1, verbose=False)
        print("      exit=%s ledger=%s" % (
            res.get("exit"),
            {k: v for k, v in (res.get("ledger") or {}).items()
             if k in ("ok", "decision", "warning")}))
        ok("探针确实跑到账本步并拿到合成名单（2 行决策）",
           (res.get("score") or {}).get("ok") is True
           and ((res.get("ledger") or {}).get("decision") or {}).get("inserted", 0) == 2
           and captured.get("dsn") == isolated_db,
           "exit=%s dsn=%s" % (res.get("exit"), os.path.basename(captured.get("dsn", ""))))

        s_after = ledger_count(sentinel_db)
        i_after = ledger_count(isolated_db)
        ok("隔离目标收到账本写入（decision_ledger +2）",
           i_after - i_before == 2, "isolated %d → %d" % (i_before, i_after))
        ok("哨兵生产库零写入（decision_ledger 行数不变）—— 隔离有效",
           s_after == s_before, "sentinel %d → %d" % (s_before, s_after))
        ok("哨兵 outcome_ledger 同样零写入",
           ledger_count(sentinel_db, "outcome_ledger") == 0)
        diff = prod_guard.diff(before_prod)
        ok("生产 data/*.json 一个字节都没被写", not diff, str(diff[:5]))
    finally:
        RP.DB = old_db_const
        OL.step_ledger = old_step
        RP.DEFAULTS["minSymbolsPerDay"] = old_min
        RP.DEFAULTS["minStocks"] = old_stk
        IP._restore(iso["saved"])
        conn.close()


def _snapshot_state() -> dict:
    """抓取所有会被隔离机制改写的模块全局 + 环境变量，供还原。"""
    import export_factor_api as EFA
    import factor_score as FS
    import factor_ts as TS
    import panel_cache as PC
    import rolling_eval as RE
    import run_factor_pipeline as RP

    env_keys = ("FACTOR_RUN_PATH", "FACTOR_RUN_LOCK_PATH", "FACTOR_TS_DIR",
                "PANEL_REBUILD_PATH", "FACTOR_EVAL_PATH")
    return {
        "env": {k: os.environ.get(k) for k in env_keys},
        "RP.DB": RP.DB,
        "PC.CACHE_DIR": PC.CACHE_DIR,
        "PC.PROD_DB": PC.PROD_DB,
        "PC.PROD_CACHE_DIR": PC.PROD_CACHE_DIR,
        "RE.OUT_DEFAULT": RE.OUT_DEFAULT,
        "FS.EVAL": FS.EVAL, "FS.OUT": FS.OUT,
        "EFA.EVAL": EFA.EVAL, "EFA.SEG": EFA.SEG, "EFA.OUT": EFA.OUT,
        "TS.TS_DIR_DEFAULT": TS.TS_DIR_DEFAULT,
        "TS.EVAL_PATH_DEFAULT": TS.EVAL_PATH_DEFAULT,
        "TS.REBUILD_INFO_DEFAULT": TS.REBUILD_INFO_DEFAULT,
    }


def _restore_state(saved: dict) -> None:
    import export_factor_api as EFA
    import factor_score as FS
    import factor_ts as TS
    import panel_cache as PC
    import rolling_eval as RE
    import run_factor_pipeline as RP

    for key, old in saved["env"].items():
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old
    RP.DB = saved["RP.DB"]
    PC.CACHE_DIR = saved["PC.CACHE_DIR"]
    PC.PROD_DB = saved["PC.PROD_DB"]
    PC.PROD_CACHE_DIR = saved["PC.PROD_CACHE_DIR"]
    RE.OUT_DEFAULT = saved["RE.OUT_DEFAULT"]
    FS.EVAL, FS.OUT = saved["FS.EVAL"], saved["FS.OUT"]
    EFA.EVAL, EFA.SEG, EFA.OUT = saved["EFA.EVAL"], saved["EFA.SEG"], saved["EFA.OUT"]
    TS.TS_DIR_DEFAULT = saved["TS.TS_DIR_DEFAULT"]
    TS.EVAL_PATH_DEFAULT = saved["TS.EVAL_PATH_DEFAULT"]
    TS.REBUILD_INFO_DEFAULT = saved["TS.REBUILD_INFO_DEFAULT"]
    PC.reset_memo()


def case_full_isolation(tmp: str) -> None:
    """[3] 全写盘点隔离：run_pipeline(db=<临时库>) 时哨兵生产目录零写入。

    哨兵做法：把所有"生产默认路径"（模块常量 + 环境变量 + prod_guard 的生产根）
    全部指向 <tmp>/SENTINEL_prod。跑真链路，断言哨兵快照（JSON + panel_cache
    npy shape/meta.sig + 两张账本表）逐字节不变；再把隔离打桩成 no-op 重跑，
    断言哨兵**确实被写** —— 证明断言有牙齿。
    """
    print("\n[3] 全写盘点隔离：run_pipeline(db=<临时库>) 时哨兵生产目录零写入")
    import export_factor_api as EFA
    import factor_score as FS
    import factor_ts as TS
    import panel_cache as PC
    import rolling_eval as RE
    import run_factor_pipeline as RP

    sentinel = os.path.join(tmp, "SENTINEL_prod")
    os.makedirs(sentinel, exist_ok=True)
    sentinel_db = os.path.join(sentinel, "sequoia_v2.db")

    # 哨兵库：结构、账本表齐备；填充一个"旧"面板，制造尾部缺口以触发 cache 写盘
    sconn, ssyms, sdates = IP.make_db(sentinel_db, n_symbols=40,
                                      n_dates=IP.N_DATES, seed=11)
    sc = sqlite3.connect(sentinel_db)
    OL.init_schema(sc)
    sc.commit()
    sc.close()

    isolated_db = os.path.join(tmp, "probe_iso.db")
    conn, symbols, dates = IP.make_db(isolated_db, n_symbols=40,
                                      n_dates=IP.N_DATES, seed=7)

    saved = _snapshot_state()
    saved_pg_prod_data = prod_guard.PROD_DATA
    saved_pg_prod_db = prod_guard.PROD_DB
    old_step = OL.step_ledger
    old_min_sym = RP.DEFAULTS["minSymbolsPerDay"]
    old_min_stk = RP.DEFAULTS["minStocks"]

    probe_payload = {
        "picks": {"date": dates[-5], "picks": [
            {"symbol": symbols[0], "rank": 1, "score": 1.0, "close": 10.0,
             "universe": 40, "percentile": 0.1, "validFactors": 3},
            {"symbol": symbols[1], "rank": 2, "score": 0.9, "close": 20.0,
             "universe": 40, "percentile": 0.2, "validFactors": 3}]},
        "weights": {"mom20": 1.0}, "factorMeta": {},
        "evidenceGate": {"level": "insufficient", "passed": False},
    }

    def spy_step(dsn, score_result, fp, cfg, as_of, run_id, verbose=True):
        return old_step(dsn, score_result, probe_payload, cfg, as_of, run_id,
                        verbose=verbose)

    def point_all_prod_to_sentinel() -> None:
        """把所有生产默认路径改指向哨兵目录。"""
        RP.DB = sentinel_db
        PC.PROD_DB = sentinel_db
        PC.PROD_CACHE_DIR = os.path.join(sentinel, "panel_cache")
        PC.CACHE_DIR = os.path.join(sentinel, "panel_cache")
        RE.OUT_DEFAULT = os.path.join(sentinel, "factor_rolling.json")
        FS.EVAL = os.path.join(sentinel, "factor_eval.json")
        FS.OUT = os.path.join(sentinel, "factor_score.json")
        EFA.EVAL = os.path.join(sentinel, "factor_eval.json")
        EFA.SEG = os.path.join(sentinel, "segment_ic.json")
        EFA.OUT = os.path.join(sentinel, "factor_api.json")
        TS.TS_DIR_DEFAULT = os.path.join(sentinel, "factor_ts")
        TS.EVAL_PATH_DEFAULT = os.path.join(sentinel, "factor_eval.json")
        TS.REBUILD_INFO_DEFAULT = os.path.join(sentinel, "panel_rebuild.json")
        for key, name in (("FACTOR_RUN_PATH", "factor_run.json"),
                          ("FACTOR_RUN_LOCK_PATH", "factor_run.lock")):
            os.environ[key] = os.path.join(sentinel, name)
        prod_guard.PROD_DATA = sentinel
        prod_guard.PROD_DB = sentinel_db
        PC.reset_memo()

    try:
        # 先给哨兵建一个合法的小缓存（24 因子，旧轴），使 plan 断言通过。
        point_all_prod_to_sentinel()
        os.makedirs(PC.CACHE_DIR, exist_ok=True)
        sconn.executemany(IP.INSERT_PANEL,
                          [(sdates[0], ssyms[0], f, 0.0) for f in IP.all_names()])
        sconn.commit()
        PC.reset_memo()
        PC.ensure(sconn, IP.all_names(), min_rows=0, verbose=False)
        IP._write_eval(FS.EVAL, IP.all_names(), sdates)
        sconn.close()

        # 隔离库侧：给一个合法小缓存 + eval，保证 plan/score 都能跑。
        # 缓存目录必须是 cache_dir_for_db(isolated_db) = <db 同级>/panel_cache，
        # 因为 _run_io_bindings 会把隔离 run 的缓存绑到那里。
        iso_cache = os.path.join(os.path.dirname(isolated_db), "panel_cache")
        old_pc_cache = PC.CACHE_DIR
        PC.CACHE_DIR = iso_cache
        os.makedirs(iso_cache, exist_ok=True)
        conn.executemany(IP.INSERT_PANEL,
                         [(dates[0], symbols[0], f, 0.0) for f in IP.all_names()])
        conn.commit()
        PC.reset_memo()
        PC.ensure(conn, IP.all_names(), min_rows=0, verbose=False)
        PC.CACHE_DIR = old_pc_cache
        PC.reset_memo()
        # 隔离库侧的 eval 必须写到 _run_io_bindings 会用的 db 同级目录
        # （FACTOR_EVAL_PATH / FS.EVAL 会被绑到 <db_dir>/factor_eval.json）。
        IP._write_eval(os.path.join(tmp, "factor_eval.json"), IP.all_names(), dates)

        OL.step_ledger = spy_step
        RP.DEFAULTS["minSymbolsPerDay"] = 10
        RP.DEFAULTS["minStocks"] = 10

        # ---- 第一次：隔离生效，哨兵零写入 ----
        point_all_prod_to_sentinel()
        before = prod_guard.snapshot(deep=True)
        res = RP.run_pipeline(db=isolated_db, workers=1, verbose=False)
        diff = prod_guard.diff(before, deep=True)
        cache_diff = [k for k in diff if k.startswith("panel_cache/")]
        ledger_diff = [k for k in diff if k.startswith("ledger/")]
        print("      exit=%s diff=%d（cache=%d ledger=%d）"
              % (res.get("exit"), len(diff), len(cache_diff), len(ledger_diff)))
        ok("真链路 db=<临时库> 跑到账本步并成功落决策",
           (res.get("exit") == 0)
           and ((res.get("ledger") or {}).get("decision") or {}).get("inserted", 0) == 2,
           "exit=%s ledger=%s" % (res.get("exit"),
                                  (res.get("ledger") or {}).get("decision")))
        ok("哨兵 panel_cache npy shape + meta.sig 逐字节不变", not cache_diff,
           str(cache_diff[:8]))
        ok("哨兵 decision_ledger / outcome_ledger 零写入", not ledger_diff,
           str(ledger_diff[:8]))
        ok("哨兵所有 JSON 产物零写入", not diff, str(diff[:8]))

        # ---- 第二次（元验证/牙齿）：把隔离打桩成 no-op，哨兵必须被写 ----
        saved_bindings = RP._run_io_bindings
        saved_apply = RP._apply_run_io_bindings
        saved_pc_bind = PC.bind_cache_dir_for_run
        try:
            RP._run_io_bindings = lambda db: ([], None)
            RP._apply_run_io_bindings = lambda swaps: None
            PC.bind_cache_dir_for_run = lambda db: None
            point_all_prod_to_sentinel()
            before_bad = prod_guard.snapshot(deep=True)
            RP.run_pipeline(db=isolated_db, workers=1, verbose=False)
            bad_diff = prod_guard.diff(before_bad, deep=True)
            bad_cache = [k for k in bad_diff if k.startswith("panel_cache/")]
            bad_json = [k for k in bad_diff
                        if not k.startswith("ledger/") and not k.startswith("panel_cache/")]
            ok("元验证：撤掉隔离后哨兵 panel_cache 确实被写（断言有牙齿，不是永真式）",
               bool(bad_cache), str(bad_cache[:6]))
            ok("元验证：撤掉隔离后哨兵 JSON 产物确实被写",
               bool(bad_json), str(bad_json[:6]))
        finally:
            RP._run_io_bindings = saved_bindings
            RP._apply_run_io_bindings = saved_apply
            PC.bind_cache_dir_for_run = saved_pc_bind
    finally:
        OL.step_ledger = old_step
        RP.DEFAULTS["minSymbolsPerDay"] = old_min_sym
        RP.DEFAULTS["minStocks"] = old_min_stk
        prod_guard.PROD_DATA = saved_pg_prod_data
        prod_guard.PROD_DB = saved_pg_prod_db
        _restore_state(saved)
        conn.close()


def main() -> int:
    import time
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="ledger_isolation_test_")
    print("=" * 72)
    print("T11-QA+ / 探针全链路隔离护栏（哨兵生产 + 源码 AST + 元验证牙齿）")
    print("=" * 72)
    try:
        case_source_guard()
        case_behavior_guard(tmp)
        case_full_isolation(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n========================================")
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
