#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_scan_error_visibility.py — 扫描结果「部分策略异常」必须可见。

病根
----
策略把异常吞成 `return []` 时，`server.do_scan()` 拿到的是 `count=0` 且没有 error
字段，页面就写"XX策略 0 只"——用户读成"今天没有机会"，实际是功能不可用。
2026-11-24 生产日志里的 `No module named 'akshare'` 就是这么被藏起来的。

两处修改的验收：
  * `server.do_scan()` 汇总结果级 `result["error"]` / `result["errorStrategies"]`
    （前端 strategy.html 的总行读的是 `res.error`，行内读的是 item 级 `s.error`）；
  * `rps_breakout.run()` 读库失败改为 `raise RuntimeError`（原来 `return []`）。

隔离（本文件最要紧的一条）
--------------------------
`server.py` 模块级会建 `DataEngine`，而 `sequoia_x/data/engine.py` 的 `_init_db()`
每次都执行 `CREATE TABLE IF NOT EXISTS` + `commit()` —— **任何 `import server` 都会在
目标库上开一次写事务**。所以本测试在 import 之前把 `SEQUOIA_DB` 指到 temp 目录的
隔离库（`DB_PATH` / `DATA_DIR` / `RESULTS_PATH` 都由它派生），全程不碰生产库、
不碰生产 `data/scan_results.json`。

运行：
    python tests/test_scan_error_visibility.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PASS = 0
FAIL = 0
FAILS = []

# ⚠️ 必须在 import server **之前**设定：DB_PATH / DATA_DIR / RESULTS_PATH 都由它派生。
_TMP = tempfile.mkdtemp(prefix="scan_error_vis_")
ISO_DB = os.path.join(_TMP, "iso.db")
os.environ["SEQUOIA_DB"] = ISO_DB

import server                                        # noqa: E402
from sequoia_x.strategy.base import BaseStrategy      # noqa: E402
from sequoia_x.strategy.rps_breakout import RpsBreakoutStrategy   # noqa: E402


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s%s" % (name, ("  " + extra) if extra else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  [FAIL] %s%s" % (name, ("  " + extra) if extra else ""))


# ── 假策略：registry 是 5 元组 (key, cls, 显示名, 分组, 说明) ──
class _OkStrategy(BaseStrategy):
    webhook_key = "fake_ok"

    def run(self):
        return []


class _BoomStrategy(BaseStrategy):
    webhook_key = "fake_boom"

    def run(self):
        raise RuntimeError("模拟：数据源不可用")


def _patch_registry(entries):
    """替换 server.STRATEGY_REGISTRY，返回还原函数。"""
    saved = server.STRATEGY_REGISTRY
    server.STRATEGY_REGISTRY = entries
    return lambda: setattr(server, "STRATEGY_REGISTRY", saved)


def case_isolation():
    print("\n[I] 隔离：所有落点都在 temp 内（生产库/生产 scan_results.json 一律不碰）")
    prod_db = os.path.join(HERE, "data", "sequoia_v2.db")
    prod_results = os.path.join(HERE, "data", "scan_results.json")
    ok("I1 server.DB_PATH 指向 temp 隔离库（不是生产库）",
       os.path.abspath(server.DB_PATH).startswith(os.path.abspath(_TMP))
       and os.path.abspath(server.DB_PATH) != os.path.abspath(prod_db),
       server.DB_PATH)
    ok("I2 server.RESULTS_PATH 落在 temp（不是生产 data/scan_results.json）",
       os.path.abspath(server.RESULTS_PATH).startswith(os.path.abspath(_TMP))
       and os.path.abspath(server.RESULTS_PATH) != os.path.abspath(prod_results),
       server.RESULTS_PATH)
    ok("I3 隔离库已由 DataEngine 初始化（stock_daily 表存在、0 行）",
       _table_exists("stock_daily") and _count("stock_daily") == 0)


def _table_exists(name):
    con = sqlite3.connect(server.DB_PATH)
    try:
        return con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone() is not None
    finally:
        con.close()


def _count(name):
    con = sqlite3.connect(server.DB_PATH)
    try:
        return con.execute("SELECT COUNT(*) FROM %s" % name).fetchone()[0]
    finally:
        con.close()


def case_g3_empty_db_not_error():
    print("\n[G3] 空库（表里就是没数据）→ count=0 且**没有** error 字段（不误报）")
    res = server.do_scan("rps_breakout")
    item = res["strategies"][0]
    ok("G3a rps_breakout 在空库上正常返回（不抛、不记 error）",
       "error" not in item, str(item.get("error")))
    ok("G3b count=0（\"今天没有数据\"是正常结果，不该报错）",
       item["count"] == 0, "count=%s" % item["count"])
    ok("G3c 结果级也没有 error（空结果 ≠ 部分策略异常）",
       "error" not in res, str(res.get("error")))
    on_disk = json.load(open(server.RESULTS_PATH, encoding="utf-8"))
    ok("G3d 落盘文件同样没有 error 字段", "error" not in on_disk)


def case_g2_normal_picks():
    print("\n[G2] 有数据 → rps_breakout 正常选出 picks（改 raise 没把正常路径搞坏）")
    _seed_rising(5, 150)
    ok("G2a 合成数据已落隔离库（5 票 × 150 天）", _count("stock_daily") == 750,
       "rows=%d" % _count("stock_daily"))
    res = server.do_scan("rps_breakout")
    item = res["strategies"][0]
    ok("G2b 正常返回命中（count>=1）且 picks 是列表",
       item["count"] >= 1 and isinstance(item["picks"], list)
       and len(item["picks"]) == item["count"],
       "count=%s picks=%s" % (item["count"], [p.get("symbol") for p in item["picks"]][:3]))
    ok("G2c 正常路径**没有** error 字段（不误报）",
       "error" not in item and "error" not in res, str(item.get("error")))
    ok("G2d 精选到最陡的那只（合成数据里 600004 斜率最大 → RPS 最高 + 突破）",
       bool(item["picks"]) and item["picks"][0]["symbol"] == "600004",
       str([p.get("symbol") for p in item["picks"]]))
    ok("G2e 直接调 RpsBreakoutStrategy.run() 也不抛", _direct_rps_run() is not None)


def _direct_rps_run():
    try:
        out = RpsBreakoutStrategy(engine=server.engine, settings=server.settings).run()
    except Exception as exc:                          # noqa: BLE001
        return None
    return out if isinstance(out, list) else None


def _seed_rising(n_sym, n_days):
    """造 n_sym 票 × n_days 天单调上涨数据（斜率递增，便于 RPS 区分名次）。"""
    con = sqlite3.connect(server.DB_PATH)
    rows = []
    syms = ["6000%02d" % i for i in range(n_sym)]
    for i, sym in enumerate(syms):
        close = 10.0
        for d in range(n_days):
            close *= (1.0 + 0.001 * (i + 1))
            rows.append((sym, "2026-%02d-%02d" % (1 + d // 28, 1 + d % 28),
                         close, close * 1.01, close, close, 1e6, 2e8))
    con.executemany(
        "INSERT OR REPLACE INTO stock_daily"
        "(symbol,date,open,high,low,close,volume,turnover) VALUES(?,?,?,?,?,?,?,?)",
        rows)
    con.commit()
    con.close()


def case_g1_all_ok_no_error():
    print("\n[G1] 全部策略正常 → 结果里**没有** error 字段（证明不误报）")
    restore = _patch_registry([
        ("fake_ok", _OkStrategy, "假正常策略", "测试组", "永远返回空列表"),
        ("fake_ok2", _OkStrategy, "假正常策略2", "测试组", "同上"),
    ])
    try:
        res = server.do_scan("all")
        ok("G1a 两个策略都出现在结果里", len(res["strategies"]) == 2,
           str([s["key"] for s in res["strategies"]]))
        ok("G1b 结果级没有 error / errorStrategies 字段",
           "error" not in res and "errorStrategies" not in res,
           str({k: res.get(k) for k in ("error", "errorStrategies")}))
        ok("G1c 每个 item 也没有 error",
           all("error" not in s for s in res["strategies"]))
        on_disk = json.load(open(server.RESULTS_PATH, encoding="utf-8"))
        ok("G1d 落盘文件里也没有 error 字段", "error" not in on_disk)
    finally:
        restore()


def case_m1_boom_visible():
    print("\n[M1] 注入一个 run() 抛 RuntimeError 的假策略 → error 必须可见（必红）")
    restore = _patch_registry([
        ("fake_ok", _OkStrategy, "假正常策略", "测试组", "永远返回空列表"),
        ("fake_boom", _BoomStrategy, "假炸裂策略", "测试组", "run() 直接抛错"),
    ])
    try:
        res = server.do_scan("all")
        by_key = {s["key"]: s for s in res["strategies"]}
        ok("M1a 炸裂策略的 item 带 error，且文案就是异常消息",
           "error" in by_key["fake_boom"]
           and "模拟：数据源不可用" in by_key["fake_boom"]["error"],
           str(by_key["fake_boom"].get("error")))
        ok("M1b 正常策略的 item 依旧没有 error（只有坏的被标红）",
           "error" not in by_key["fake_ok"])
        ok("M1c 结果级 error is True（前端总行才说得出\"部分策略异常\"）",
           res.get("error") is True, repr(res.get("error")))
        ok("M1d errorStrategies 含炸裂策略的**显示名**（便于日志排查）",
           res.get("errorStrategies") == ["假炸裂策略"],
           str(res.get("errorStrategies")))
        on_disk = json.load(open(server.RESULTS_PATH, encoding="utf-8"))
        ok("M1e **落盘文件**里也有 error=True + errorStrategies（证明赋值在写盘之前）",
           on_disk.get("error") is True
           and on_disk.get("errorStrategies") == ["假炸裂策略"],
           str({k: on_disk.get(k) for k in ("error", "errorStrategies")}))
        ok("M1f total 仍按实际命中累加（异常策略贡献 0，没被算进去）",
           res.get("total") == 0, "total=%s" % res.get("total"))
    finally:
        restore()


def case_m2_rps_db_failure_visible():
    print("\n[M2] rps_breakout 读库失败 → error 含「读取数据库失败」（证明 raise 真的冒到 do_scan）")
    broken = os.path.join(_TMP, "broken.db")
    os.makedirs(broken, exist_ok=True)          # 目录当库路径 → sqlite3.connect 必失败
    saved = server.engine.db_path
    server.engine.db_path = broken
    try:
        res = server.do_scan("rps_breakout")
        item = res["strategies"][0]
        ok("M2a item 带 error，且含「读取数据库失败」",
           "error" in item and "读取数据库失败" in str(item["error"]),
           str(item.get("error"))[:120])
        ok("M2b count=0 但**不再伪装成\"今天没有信号\"**（error 字段在场）",
           item["count"] == 0 and bool(item.get("error")), "count=%s" % item["count"])
        ok("M2c 结果级 error is True", res.get("error") is True, repr(res.get("error")))
        ok("M2d errorStrategies 含 rps_breakout 的显示名「欧奈尔RPS突破」",
           res.get("errorStrategies") == ["欧奈尔RPS突破"],
           str(res.get("errorStrategies")))
    finally:
        server.engine.db_path = saved


def main() -> int:
    global FAIL
    t0 = time.time()
    print("=" * 74)
    print("扫描结果「部分策略异常」可见性验收（隔离库：SEQUOIA_DB 指向 temp）")
    print("=" * 74)
    print("隔离库 : %s" % server.DB_PATH)
    print("结果文件: %s" % server.RESULTS_PATH)
    try:
        case_isolation()
        case_g3_empty_db_not_error()
        case_g2_normal_picks()
        case_g1_all_ok_no_error()
        case_m1_boom_visible()
        case_m2_rps_db_failure_visible()
    except Exception:                                  # noqa: BLE001
        FAILS.append("<未捕获异常>")
        print(traceback.format_exc())
        FAIL += 1
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)

    print("\n========================================")
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
