#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_t13_cli_isolation.py — T13「独立 CLI 写生产」9 项缺口的单测。

背景（QA T13 静态审计）
----------------------
`run_factor_pipeline` 那条主链已经被 `io_bindings` 隔离了，但**独立 CLI** 没有：
它们各自 `add_argument("--db")`，产物路径却写死在模块常量里。于是
`python xxx.py --db /tmp/probe.db` 只换了主库，产物照样写进生产 `data/` ——
最狠的一条是 `panel_cache.py --clear`：它在绑定**之前**调 `clear()`，
一条命令删掉生产 24 个 npy（约 84 分钟重建量）。

本文件全部**纯单元**：所有目录都是 `tempfile`，「生产」也是假生产（monkeypatch
到临时目录），因此不碰真实 `data/`，也不受后台 `--build-all` 影响。
每条断言都成对：**该被改的变了** + **不该被碰的没变**。

覆盖
----
  A  panel_cache --clear：只在绑定目录里删，假生产逐字节不变
  B  panel_cache --clear：db=:memory: / 绑定失效 → 直接拒绝，一个字都不删
  C  _main_db_path(:memory:) 必须返回 None（原 bug：返回 cwd）
  D  contract_sync.main：两个回写目标跟随 --db
  E  factor_eval.main：--out 默认是绝对生产路径，必须跟随 --db
  F  corr_only.main：--eval / --out 跟随 --db
  G  segment_ic.main / check_panel.main：--out 跟随 --db
  H  merge_picks.main（原本连 --db 都没有）
  I  rebuild_panel：登记文件 panel_rebuild.json 的换算 + 写入点接线
  J  真实产出的 6 个 JSON 在这次测试期间逐字节不变
  K  write_prod 防呆：非交互环境必须 --yes
  L  AST 护栏（9 个入口）+ 元测试（假源码必须判红）
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_panel as CP                        # noqa: E402
import contract_sync as CS                      # noqa: E402
import corr_only as CO                          # noqa: E402
import factor_eval as FE                        # noqa: E402
import io_bindings as IB                        # noqa: E402
import merge_picks as MP                        # noqa: E402
import panel_cache as PC                        # noqa: E402
import rebuild_panel as RP                      # noqa: E402
import segment_ic as SI                         # noqa: E402

PASS = 0
FAIL = 0
FAILS: List[str] = []

# 真实生产里「本测试绝不碰、也必须验证没被碰」的产物。
# 刻意**不含** data/panel_cache/*：后台 --build-all 正在改写它，把它纳入
# 「逐字节不变」会得到假红；panel_cache 的隔离由 A/B 用**假生产**目录覆盖。
REAL_PROD_WATCH: Tuple[str, ...] = (
    "data/factor_eval.json",
    "data/segment_ic.json",
    "data/factor_score.json",
    "data/factor_api.json",
    "data/panel_check.json",
    "data/panel_rebuild.json",
)


def ok(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  ✗ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))


def sig(path: str) -> Optional[Tuple[int, str]]:
    """(size, sha256)；不存在 → None（「从无到有」也算变化）。"""
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except OSError:
        return None
    return (len(blob), hashlib.sha256(blob).hexdigest())


def real_prod_state() -> Dict[str, Any]:
    return {rel: sig(os.path.join(HERE, rel)) for rel in REAL_PROD_WATCH}


@contextlib.contextmanager
def patched(obj: Any, **attrs: Any):
    """临时替换若干属性（模块常量 / 函数打桩），退出必还原。"""
    saved = {k: getattr(obj, k) for k in attrs}
    try:
        for k, v in attrs.items():
            setattr(obj, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(obj, k, v)


@contextlib.contextmanager
def argv(values: List[str]):
    """替换 sys.argv（`def main()` 没有 argv 形参的老脚本只能用这个）。"""
    saved = sys.argv
    sys.argv = values
    try:
        yield
    finally:
        sys.argv = saved


def _touch(path: str, payload: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(payload)


def _fake_cache(root: str, names=("mom20", "vol20")) -> str:
    """在 root 下造一个「像样」的缓存目录：meta.json + 若干 npy。返回目录。"""
    os.makedirs(root, exist_ok=True)
    meta = {"sig": "fake-sig", "factors": {n: {"rows": 1, "cols": 1} for n in names}}
    _touch(os.path.join(root, "meta.json"), json.dumps(meta).encode("utf-8"))
    for n in names:
        _touch(os.path.join(root, n + ".npy"), b"NPY-FAKE-" + n.encode())
    return root


# ══════════════════════════════════════════════════════════════
# A. panel_cache --clear 的真实隔离
# ══════════════════════════════════════════════════════════════
def case_clear_isolated(tmp: str) -> None:
    print("\n[A] panel_cache --clear：只删绑定目录，假生产逐字节不变")
    fake_prod = _fake_cache(os.path.join(tmp, "FAKE_PROD", "panel_cache"))
    fake_prod_db = os.path.join(tmp, "FAKE_PROD", "sequoia_v2.db")
    iso_db = os.path.join(tmp, "iso", "probe.db")
    iso_cache = _fake_cache(os.path.join(tmp, "iso", "panel_cache"))

    before_prod = {n: sig(os.path.join(fake_prod, n))
                   for n in ("meta.json", "mom20.npy", "vol20.npy")}
    before_iso = {n: sig(os.path.join(iso_cache, n))
                  for n in ("meta.json", "mom20.npy", "vol20.npy")}

    # 把「生产坐标」换成假生产，这样断言与后台重建完全解耦
    with patched(PC, PROD_CACHE_DIR=fake_prod, PROD_DB=fake_prod_db,
                 CACHE_DIR=fake_prod):
        PC._ACTIVE_CACHE_DIR.set(None)
        rc = PC.main(["--clear", "--db", iso_db])
        PC._ACTIVE_CACHE_DIR.set(None)

    after_iso = {n: sig(os.path.join(iso_cache, n))
                 for n in ("meta.json", "mom20.npy", "vol20.npy")}
    after_prod = {n: sig(os.path.join(fake_prod, n))
                  for n in ("meta.json", "mom20.npy", "vol20.npy")}

    ok("A1 --clear --db <隔离库> 退出码为 0", rc == 0, "rc=%r" % (rc,))
    ok("A2 隔离库同级的 meta.json 被删了（说明它真的清的是这一份）",
       after_iso["meta.json"] is None)
    ok("A3 隔离库同级的 npy 全被删了",
       after_iso["mom20.npy"] is None and after_iso["vol20.npy"] is None)
    ok("A4 **假生产的 meta.json 逐字节不变**（旧代码会把它删掉）",
       before_prod["meta.json"] == after_prod["meta.json"],
       "%s → %s" % (before_prod["meta.json"], after_prod["meta.json"]))
    ok("A5 **假生产的 npy 逐字节不变**", 
       before_prod["mom20.npy"] == after_prod["mom20.npy"]
       and before_prod["vol20.npy"] == after_prod["vol20.npy"])

    # 真机：db 就是生产库 → 允许清生产（这是 --build-all 的合法用法）
    prod2 = _fake_cache(os.path.join(tmp, "FAKE_PROD2", "panel_cache"))
    prod2_db = os.path.join(tmp, "FAKE_PROD2", "sequoia_v2.db")
    with patched(PC, PROD_CACHE_DIR=prod2, PROD_DB=prod2_db, CACHE_DIR=prod2):
        PC._ACTIVE_CACHE_DIR.set(None)
        rc2 = PC.main(["--clear", "--db", prod2_db])
        PC._ACTIVE_CACHE_DIR.set(None)
    ok("A6 db == 生产库时允许清生产（真机路径未被误伤）",
       rc2 == 0 and sig(os.path.join(prod2, "meta.json")) is None, "rc=%r" % (rc2,))


# ══════════════════════════════════════════════════════════════
# B. fail-closed：解析不出目录 / 绑定没生效 → 拒绝
# ══════════════════════════════════════════════════════════════
def case_clear_fail_closed(tmp: str) -> None:
    print("\n[B] panel_cache --clear 的 fail-closed（拒绝执行，绝不按默认删）")
    fake_prod = _fake_cache(os.path.join(tmp, "FAKE_P", "panel_cache"))
    fake_prod_db = os.path.join(tmp, "FAKE_P", "sequoia_v2.db")
    before = {n: sig(os.path.join(fake_prod, n))
              for n in ("meta.json", "mom20.npy", "vol20.npy")}

    with patched(PC, PROD_CACHE_DIR=fake_prod, PROD_DB=fake_prod_db,
                 CACHE_DIR=fake_prod):
        PC._ACTIVE_CACHE_DIR.set(None)
        rc_mem = PC.main(["--clear", "--db", ":memory:"])
        rc_empty = PC.main(["--clear", "--db", ""])
        PC._ACTIVE_CACHE_DIR.set(None)

    after = {n: sig(os.path.join(fake_prod, n))
             for n in ("meta.json", "mom20.npy", "vol20.npy")}
    ok("B1 --db :memory: 被拒绝（退出码 2）", rc_mem == 2, "rc=%r" % (rc_mem,))
    ok("B2 --db 空串被拒绝（退出码 2）", rc_empty == 2, "rc=%r" % (rc_empty,))
    ok("B3 两次拒绝后生产缓存逐字节不变（没有「绑不上就按默认删」）",
       before == after)

    # 元测试：把绑定打成 no-op，模拟「bind 静默失效」→ 必须拒绝而不是照删
    fake_prod3 = _fake_cache(os.path.join(tmp, "FAKE_P3", "panel_cache"))
    fake_prod3_db = os.path.join(tmp, "FAKE_P3", "sequoia_v2.db")
    before3 = sig(os.path.join(fake_prod3, "meta.json"))
    iso_db = os.path.join(tmp, "iso3", "probe.db")
    with patched(PC, PROD_CACHE_DIR=fake_prod3, PROD_DB=fake_prod3_db,
                 CACHE_DIR=fake_prod3,
                 bind_cache_dir_for_run=lambda db: None):
        PC._ACTIVE_CACHE_DIR.set(None)
        rc_noop = PC.main(["--clear", "--db", iso_db])
        PC._ACTIVE_CACHE_DIR.set(None)
    ok("B4 元测试：绑定失效（返回 None）+ db 非生产 → 拒绝执行",
       rc_noop == 2, "rc=%r" % (rc_noop,))
    ok("B5 元测试：该情形下生产缓存也没被删", sig(os.path.join(fake_prod3,
                                                              "meta.json")) == before3)


# ══════════════════════════════════════════════════════════════
# C. _main_db_path(:memory:) 修复
# ══════════════════════════════════════════════════════════════
def case_main_db_path(tmp: str) -> None:
    print("\n[C] _main_db_path：内存库必须返回 None（原 bug 返回 cwd）")
    mem = sqlite3.connect(":memory:")
    try:
        val = PC._main_db_path(mem)
    finally:
        mem.close()
    ok("C1 :memory: 返回 None（返回 cwd 会让缓存绑到 <cwd>/panel_cache）",
       val is None, repr(val))

    p = os.path.join(tmp, "real.db")
    real = sqlite3.connect(p)
    try:
        val2 = PC._main_db_path(real)
    finally:
        real.close()
    ok("C2 真实库仍返回绝对路径（没把正常路径也打成 None）",
       val2 is not None and os.path.isabs(val2), repr(val2))

    mem2 = sqlite3.connect(":memory:")
    try:
        ok("C3 cache_dir_for_conn 对内存库不返回任何目录（不误绑）",
           PC.cache_dir_for_conn(mem2) is None, repr(PC.cache_dir_for_conn(mem2)))
    finally:
        mem2.close()


# ══════════════════════════════════════════════════════════════
# D. contract_sync.main
# ══════════════════════════════════════════════════════════════
def case_contract_sync(tmp: str) -> None:
    print("\n[D] contract_sync.main：两个回写目标必须跟随 --db")
    iso_db = os.path.join(tmp, "iso_d", "probe.db")
    os.makedirs(os.path.dirname(iso_db), exist_ok=True)   # sqlite 不会自己建父目录
    captured: Dict[str, Any] = {}

    def fake_backfill(conn, paths, **kwargs):
        captured["paths"] = list(paths)
        return {"ok": True, "reason": None, "patched": [], "unchanged": [],
                "missing": []}

    with patched(CS, backfill=fake_backfill):
        rc = CS.main(["--db", iso_db])
    paths = captured.get("paths") or []
    iso_dir = os.path.dirname(os.path.abspath(iso_db))
    ok("D1 main 正常返回 0", rc == 0, "rc=%r" % (rc,))
    ok("D2 backfill 收到 2 个目标（factor_score.json + factor_api.json）",
       len(paths) == 2, str(paths))
    ok("D3 两个目标都落在 --db 的同级目录（不再是生产 data/）",
       paths and all(os.path.abspath(os.path.dirname(p)) == iso_dir for p in paths),
       str(paths))
    ok("D4 文件名没被改坏",
       sorted(os.path.basename(p) for p in paths)
       == ["factor_api.json", "factor_score.json"],
       str([os.path.basename(p) for p in paths]))
    ok("D5 目标里没有任何一个指向真实生产 data/",
       not any(os.path.abspath(p).startswith(os.path.join(HERE, "data"))
               for p in paths), str(paths))


# ══════════════════════════════════════════════════════════════
# E. factor_eval.main
# ══════════════════════════════════════════════════════════════
def case_factor_eval(tmp: str) -> None:
    print("\n[E] factor_eval.main：--out 默认是绝对生产路径")
    iso_db = os.path.join(tmp, "iso_e", "probe.db")
    captured: Dict[str, Any] = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {"factors": {"mom20": {"rank_ic": 0.01}}}

    with patched(FE, run=fake_run, print_table=lambda *a, **k: None,
                 print_single=lambda *a, **k: None):
        with argv(["factor_eval.py", "--db", iso_db, "--factor", "mom20"]):
            rc = FE.main()
    out = captured.get("out") or ""
    ok("E1 main 正常返回 0", rc == 0, "rc=%r" % (rc,))
    ok("E2 run() 收到的 out 落在 --db 同级目录",
       os.path.abspath(os.path.dirname(out))
       == os.path.dirname(os.path.abspath(iso_db)), out)
    ok("E3 out 文件名叫 factor_eval.json（换算只换目录不换名）",
       os.path.basename(out) == "factor_eval.json", out)
    ok("E4 out 不再指向真实生产 data/factor_eval.json",
       os.path.abspath(out) != os.path.abspath(FE.DEFAULT_OUT), out)

    # 用户显式指定 --out 时必须尊重，不能被改
    captured.clear()
    explicit = os.path.join(tmp, "explicit_e", "custom.json")
    with patched(FE, run=fake_run, print_table=lambda *a, **k: None,
                 print_single=lambda *a, **k: None):
        with argv(["factor_eval.py", "--db", iso_db, "--factor", "mom20",
                   "--out", explicit]):
            FE.main()
    ok("E5 用户显式 --out 被原样尊重（不变式 2）",
       os.path.abspath(captured.get("out") or "") == os.path.abspath(explicit),
       captured.get("out"))


# ══════════════════════════════════════════════════════════════
# F. corr_only.main
# ══════════════════════════════════════════════════════════════
def case_corr_only(tmp: str) -> None:
    print("\n[F] corr_only.main：--eval 与 --out 都跟随 --db")
    iso_dir = os.path.join(tmp, "iso_f")
    os.makedirs(iso_dir, exist_ok=True)
    iso_db = os.path.join(iso_dir, "probe.db")
    # 在「db 同级」预置一份 eval：若 main 真的把 --eval 换算到 db 同级，
    # 它就读到这一份；否则会去读生产那份（下面用「读不到就抛」来证伪）。
    iso_eval = os.path.join(iso_dir, "factor_eval.json")
    with open(iso_eval, "w", encoding="utf-8") as fh:
        json.dump({"factors": {"mom20": {"rank_ic": 0.01},
                               "vol20": {"rank_ic": -0.02}}}, fh)

    calls: Dict[str, Any] = {}

    def fake_load(conn, factors, days=60):
        calls["loaded"] = list(factors)
        return {"mom20": None, "vol20": None}

    def fake_corr(panels, max_dates=60):
        return {"mom20": {"mom20": 1.0, "vol20": 0.1},
                "vol20": {"mom20": 0.1, "vol20": 1.0}}

    with patched(CO, load_recent_panels=fake_load):
        with patched(FE, corr_matrix=fake_corr):
            with argv(["corr_only.py", "--db", iso_db]):
                rc = CO.main()
    ok("F1 main 正常返回 0（对角线为 1）", rc == 0, "rc=%r" % (rc,))
    ok("F2 它确实读到了「db 同级」的 eval（说明 --eval 被换算过）",
       len(calls.get("loaded") or []) == 2, str(calls.get("loaded")))
    ok("F3 写回的是 db 同级的 factor_eval.json",
       os.path.exists(iso_eval), iso_eval)
    payload = {}
    try:
        with open(iso_eval, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        payload = {}
    ok("F4 写回内容里带上了 corr_matrix（确认这是本次写的那一份）",
       "corr_matrix" in payload, str(sorted(payload)[:4]))


# ══════════════════════════════════════════════════════════════
# G. segment_ic / check_panel
# ══════════════════════════════════════════════════════════════
def case_segment_ic(tmp: str) -> None:
    print("\n[G] segment_ic.main：--out 跟随 --db")
    import pandas as pd
    iso_dir = os.path.join(tmp, "iso_g")
    os.makedirs(iso_dir, exist_ok=True)
    iso_db = os.path.join(iso_dir, "probe.db")
    with patched(SI, load_segment_symbols=lambda conn: {"板块A": ["000001"]},
                 prepare_forward=lambda conn, pools, h, e: {"全市场": None}):
        with patched(FE, load_panel_wide=lambda conn, f: pd.DataFrame()):
            with argv(["segment_ic.py", "--db", iso_db, "--factors", "mom20"]):
                rc = SI.main()
    iso_out = os.path.join(iso_dir, "segment_ic.json")
    ok("G1 main 正常返回 0", rc == 0, "rc=%r" % (rc,))
    ok("G2 产物写到 db 同级的 segment_ic.json",
       os.path.exists(iso_out), iso_out)
    payload = {}
    try:
        with open(iso_out, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        payload = {}
    ok("G3 产物内容是本次生成的（有 meta / rows 两个键）",
       set(payload) >= {"meta", "rows"}, str(sorted(payload)))


def case_check_panel(tmp: str) -> None:
    print("\n[G] check_panel.main：--out 跟随 --db")
    iso_dir = os.path.join(tmp, "iso_h")
    os.makedirs(iso_dir, exist_ok=True)
    iso_db = os.path.join(iso_dir, "probe.db")
    st = {"panel_rows": 0, "panel_symbols": 0, "panel_factors": 0,
          "date_min": "", "date_max": "", "dup_pk": 0, "out_of_range": 0,
          "orphan_symbols": 0, "nan_rows": 0, "inf_rows": 0}
    cov = {"universe": 0, "covered": 0, "missing_count": 0, "per_factor": [],
           "missing_sample": []}
    vf = {"sampled": 0, "cells_compared": 0, "mismatch_cells": 0, "details": []}
    cl = {"sig": "s", "sigSaved": "s", "sigOk": True,
          "structure": {"ok": True, "dbChecked": 0, "registry": 0},
          "coverage": {"axis": {}, "present": [], "required": [], "missing": [],
                       "badShape": [], "orphans": [], "stage": {}}}
    with patched(CP, structure=lambda conn: st, coverage=lambda conn: cov,
                 verify_values=lambda conn, n: vf, cache_layer=lambda conn: cl):
        with argv(["check_panel.py", "--db", iso_db]):
            rc = CP.main()
    iso_out = os.path.join(iso_dir, "panel_check.json")
    ok("G4 main 正常返回 0（无 problems）", rc == 0, "rc=%r" % (rc,))
    ok("G5 体检报告写到 db 同级的 panel_check.json",
       os.path.exists(iso_out), iso_out)
    ok("G6 报告里含 problems 键（确认是本次写的）",
       os.path.exists(iso_out)
       and "problems" in json.load(open(iso_out, encoding="utf-8")))


# ══════════════════════════════════════════════════════════════
# H. merge_picks
# ══════════════════════════════════════════════════════════════
def case_merge_picks(tmp: str) -> None:
    print("\n[H] merge_picks.main：--main / --recent 跟随 --db")
    iso_dir = os.path.join(tmp, "iso_i")
    os.makedirs(iso_dir, exist_ok=True)
    iso_db = os.path.join(iso_dir, "probe.db")
    seen: Dict[str, Any] = {}

    def fake_merge(main_path, recent_path):
        seen["main"] = main_path
        seen["recent"] = recent_path
        return {"ok": True, "merged": False, "reason": "stub", "factors": 0,
                "dropped": []}

    with patched(MP, merge=fake_merge):
        with argv(["merge_picks.py", "--db", iso_db]):
            rc = MP.main()
    ok("H1 main 正常返回 0", rc == 0, "rc=%r" % (rc,))
    ok("H2 --main 被换算到 db 同级（不再写生产 factor_score.json）",
       os.path.abspath(os.path.dirname(seen.get("main") or ""))
       == os.path.abspath(iso_dir), seen.get("main"))
    ok("H3 --recent 同样换算到 db 同级",
       os.path.abspath(os.path.dirname(seen.get("recent") or ""))
       == os.path.abspath(iso_dir), seen.get("recent"))

    # 显式指定 + 「--recent ''」显式跳过，都必须被尊重
    seen.clear()
    with patched(MP, merge=fake_merge):
        with argv(["merge_picks.py", "--db", iso_db,
                   "--main", os.path.join(tmp, "custom.json"), "--recent", ""]):
            MP.main()
    ok("H4 显式 --main 被尊重",
       os.path.abspath(seen.get("main") or "") == os.path.abspath(
           os.path.join(tmp, "custom.json")), seen.get("main"))
    ok("H5 `--recent \"\"`（显式跳过合并）被尊重，没有被改写成路径",
       seen.get("recent") == "", repr(seen.get("recent")))


# ══════════════════════════════════════════════════════════════
# I. rebuild_panel 的登记文件换算
# ══════════════════════════════════════════════════════════════
def case_rebuild_panel(tmp: str) -> None:
    print("\n[I] rebuild_panel：panel_rebuild.json 必须跟随 --db")
    iso_dir = os.path.join(tmp, "iso_j")
    iso_db = os.path.join(iso_dir, "probe.db")
    got = IB.resolve_out(iso_db, RP.REBUILD_INFO_PATH)
    ok("I1 隔离库 → 登记文件换算到 db 同级 panel_rebuild.json",
       os.path.abspath(os.path.dirname(got)) == os.path.abspath(iso_dir)
       and os.path.basename(got) == "panel_rebuild.json", got)
    ok("I2 真机（db == 生产库）→ 原样返回生产路径，行为零变化",
       IB.resolve_out(IB.PROD_DB, RP.REBUILD_INFO_PATH) == RP.REBUILD_INFO_PATH)
    # 接线：write_rebuild_info 必须收到 path=_info_path（AST 见 L 组）
    src = open(os.path.join(HERE, "rebuild_panel.py"), encoding="utf-8").read()
    ok("I3 写入点显式传了 path=_info_path（不是靠模块常量兜底）",
       "start=args.start, db=args.db, path=_info_path" in src)
    ok("I4 _info_path 由 resolve_out 算出",
       "_info_path = io_bindings.resolve_out(args.db, REBUILD_INFO_PATH)" in src)


# ══════════════════════════════════════════════════════════════
# K. write_prod 防呆
# ══════════════════════════════════════════════════════════════
def case_confirm_gate() -> None:
    print("\n[K] 写生产防呆：非交互环境必须 --yes")
    ok("K1 非交互 + 无 --yes → 拒绝",
       IB.confirm_prod_write(["data/sequoia_v2.db"], prog="t.py", yes=False) is False)
    ok("K2 显式 --yes → 放行",
       IB.confirm_prod_write(["data/sequoia_v2.db"], prog="t.py", yes=True) is True)
    ok("K3 空目标列表不会崩（targets 允许空）",
       IB.confirm_prod_write([], prog="t.py", yes=True) is True)


# ══════════════════════════════════════════════════════════════
# L. AST 护栏 + 元测试
# ══════════════════════════════════════════════════════════════
def _module_fn(path: str, name: str) -> Optional[ast.AST]:
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _call_names(node: ast.AST) -> set:
    out = set()
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            out.add("%s.%s" % (f.value.id, f.attr))
        elif isinstance(f, ast.Name):
            out.add(f.id)
    return out


def _guarded_main(fn: ast.AST) -> bool:
    """main 里有 bind_for_db + 一段 try/finally、finally 里 unbind。"""
    if "io_bindings.bind_for_db" not in _call_names(fn):
        return False
    for node in ast.walk(fn):
        if not isinstance(node, ast.Try) or not node.finalbody:
            continue
        body = set()
        for stmt in node.body:
            body |= _call_names(stmt)
        fin = set()
        for stmt in node.finalbody:
            fin |= _call_names(stmt)
        if "io_bindings.bind_for_db" in _call_names(fn) and "io_bindings.unbind" in fin:
            return True
    return False


def _bind_arg_is_args_db(fn: ast.AST) -> bool:
    found = False
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Call)
                and getattr(node.func, "attr", "") == "bind_for_db"):
            continue
        if not node.args:
            return False
        arg = node.args[0]
        if not (isinstance(arg, ast.Attribute) and arg.attr == "db"):
            return False
        found = True
    return found


def _first_call_line(fn: ast.AST, pred) -> Optional[int]:
    hits = [n.lineno for n in ast.walk(fn)
            if isinstance(n, ast.Call) and pred(n)]
    return min(hits) if hits else None


def _cli_clear_is_ordered(fn: ast.AST) -> bool:
    """`_cli_clear` 里 bind 必须发生在 clear() 之前（T13 P0-1 的核心顺序）。"""
    if fn is None:
        return False
    bind_line = _first_call_line(
        fn, lambda n: getattr(n.func, "id", "") == "bind_cache_dir_for_run")
    # 只认「不带 conn 实参」的 clear()：`clear()` 本身没有参数
    clear_lines = [n.lineno for n in ast.walk(fn)
                   if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "clear"
                   and not n.args and not n.keywords]
    if bind_line is None or not clear_lines:
        return False
    return bind_line < min(clear_lines)


def case_ast_guard() -> None:
    print("\n[L] AST 护栏：9 个入口都已接线 + 元测试")
    wrapped = ("contract_sync.py", "factor_eval.py", "corr_only.py",
               "segment_ic.py", "check_panel.py", "rebuild_panel.py",
               "merge_picks.py")
    for mod in wrapped:
        fn = _module_fn(os.path.join(HERE, mod), "main")
        ok("L %s：main 里 bind_for_db(args.db) + try/finally unbind" % mod,
           fn is not None and _guarded_main(fn) and _bind_arg_is_args_db(fn))
        names = _call_names(fn) if fn is not None else set()
        ok("L %s：main 里调用了 resolve_out（输出路径换算）" % mod,
           "io_bindings.resolve_out" in names or "resolve_out" in names)

    fn_clear = _module_fn(os.path.join(HERE, "panel_cache.py"), "_cli_clear")
    ok("L panel_cache：存在 _cli_clear（--clear 的绑定后执行体）", fn_clear is not None)
    ok("L panel_cache：_cli_clear 里 bind 在 clear() 之前（关键顺序）",
       _cli_clear_is_ordered(fn_clear))
    ok("L panel_cache：_cli_clear 里有 fail-closed 的 return 2 分支",
       fn_clear is not None and any(
           isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)
           and n.value.value == 2 for n in ast.walk(fn_clear)))
    main_pc = _module_fn(os.path.join(HERE, "panel_cache.py"), "main")
    ok("L panel_cache：main 的 --clear 分支委派给 _cli_clear（不再裸调 clear）",
       main_pc is not None and "_cli_clear" in _call_names(main_pc))

    # ── 元测试：检测器不是永真式 ──
    fake_bad = ast.parse(
        "def main():\n"
        "    args = 1\n"
        "    clear()\n"
        "    return 0\n")
    fn = fake_bad.body[0]
    ok("L 元测试：无 bind 的假 main 会被判红", not _guarded_main(fn))
    ok("L 元测试：bind 实参不是 args.db 的假 main 会被判红",
       not _bind_arg_is_args_db(ast.parse(
           "def main():\n"
           "    io_bindings.bind_for_db('data/sequoia_v2.db')\n"
           "    try:\n"
           "        return 0\n"
           "    finally:\n"
           "        io_bindings.unbind(None)\n").body[0]))
    fake_order = ast.parse(
        "def _cli_clear(db):\n"
        "    removed = clear()\n"
        "    token = bind_cache_dir_for_run(db)\n"
        "    return removed\n").body[0]
    ok("L 元测试：clear() 先于 bind 的假 _cli_clear 会被判红（正是旧 bug 的顺序）",
       not _cli_clear_is_ordered(fake_order))
    fake_ok = ast.parse(
        "def _cli_clear(db):\n"
        "    token = bind_cache_dir_for_run(db)\n"
        "    removed = clear()\n"
        "    return removed\n").body[0]
    ok("L 元测试：正确顺序（bind 先）会被判绿", _cli_clear_is_ordered(fake_ok))


# ══════════════════════════════════════════════════════════════
def case_real_prod_untouched(tmp: str, before: Dict[str, Any]) -> None:
    print("\n[J] 真实生产的 6 个 JSON 产物：全程逐字节不变")
    after = real_prod_state()
    changed = [k for k in REAL_PROD_WATCH if before.get(k) != after.get(k)]
    ok("J1 真实 data/ 下的产出 JSON 一个字节都没变（%d 个）" % len(REAL_PROD_WATCH),
       not changed, str(changed))


def main() -> int:
    import time
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="t13_cli_isolation_")
    guard_before = real_prod_state()
    print("=" * 74)
    print("T13 独立 CLI 写生产缺口（9 项）单测 —— 全程 tempfile，不碰真实 data/")
    print("=" * 74)
    try:
        case_clear_isolated(tmp)
        case_clear_fail_closed(tmp)
        case_main_db_path(tmp)
        case_contract_sync(tmp)
        case_factor_eval(tmp)
        case_corr_only(tmp)
        case_segment_ic(tmp)
        case_check_panel(tmp)
        case_merge_picks(tmp)
        case_rebuild_panel(tmp)
        case_confirm_gate()
        case_ast_guard()
    finally:
        case_real_prod_untouched(tmp, guard_before)
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n========================================")
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
