#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rebuild_daily — 价格口径修复：raw / hfq 两表物理分离重抓（§8.9 I / §8.4）。

这个脚本做什么
--------------
根因（`docs/价格数据缺陷诊断.md`）：现有 `stock_daily` 是腾讯**减法 qfq**
（`qfq = raw − offset`），raw 逼近 offset 时百分比收益的分母趋零 → `+2006%`
那一类天文收益。定案修复（方案 A）：baostock `adjustflag=1` **后复权**，
并做两张物理表分离：

    stock_daily      raw 真实成交价 + 真实成交额 turnover —— 展示 / API / picks 展示价
    stock_daily_adj  同列 + adjFactor（hfq 计算价）        —— 所有计算

    金额列必须叫 `turnover`（不是 baostock 源字段 `amount`）：生产库与所有计算/
    展示函数（factor_panel.load_ohlcv / check_panel / server）都读 `stock_daily.turnover`，
    新表保留同名列、只把值从 qfq 污染的估算额换成厂商真实成交额，切表后路径零改动即可读。
    stock_daily_legacy_qfq  旧 qfq 表改名留证              —— 只读对照

三张表的名字写死在本文件顶部常量里，**禁止参数化**（§8.4 硬约束 2）：漏传一次
表名就是静默错数。计算写入路径只准引用 `TABLE_ADJ`，展示只准引用 `TABLE_RAW`，
`adjFactor` 只准在审计函数里出现、绝不参与任何价格计算。`tests/test_price_table_binding.py`
用 AST 断言把这两条钉死（必红必绿）。

红线（改代码前先读）
--------------------
1. **本脚本默认 dry-run**：不写任何库、不连 baostock。只有显式 `--execute` 才落盘。
2. **只允许隔离库**：`--db` 指向的路径若是生产 `data/sequoia_v2.db`（或与出厂 data/ 同
   目录），fail-closed 直接拒绝 —— 复刻 `io_bindings._reject_inplace` 的判定。生产库全量
   重抓属于 §8.9 第 11 步，本批不执行。
3. **baostock 单进程串行 + bs_guard 守额度**：`Guard(path=<独立额度文件>)`，绝不并发。
   小样本额度文件走 `--quota-path`（默认 temp 目录），不碰生产 `data/bs_quota.json`。
4. `adjFactor = hfq_close / raw_close`，**只作乘性/台阶审计**，任何计算路径拿它乘价格
   都算违规（§8.4 硬约束 3）。

用法
----
    # 小样本 dry-run（默认，什么都不写）
    python rebuild_daily.py --db /tmp/iso.db --symbols 600066,601919,300750

    # 隔离库小样本真跑（写 /tmp/iso.db，用 temp 额度文件）
    python rebuild_daily.py --db /tmp/iso.db --symbols 600066,601919,300750 --execute

    # 旧表改名留证方案演示（只对隔离库；默认 dry-run）
    python rebuild_daily.py --db /tmp/iso.db --rename-legacy --execute
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
PROD_DB = os.path.join(HERE, "data", "sequoia_v2.db")
HERE_DATA = os.path.join(HERE, "data")

# ── 表名常量：写死，禁止参数化（§8.4 硬约束 2）──
TABLE_RAW = "stock_daily"
TABLE_ADJ = "stock_daily_adj"
TABLE_LEGACY = "stock_daily_legacy_qfq"

# 计算写入路径引用的表名（AST 断言：必须 == TABLE_ADJ，出现 TABLE_RAW 即红）。
COMPUTE_WRITE_TABLE = TABLE_ADJ
DISPLAY_READ_TABLE = TABLE_RAW

# baostock 字段：一次 raw（adjustflag=3）+ 一次 hfq（adjustflag=1），同批 bar 配对。
BS_FIELDS = "date,open,high,low,close,volume,amount,turn"
BS_RAW_ADJUSTFLAG = "3"      # 不复权（baostock 合法值 1=后复权/2=前复权/3=不复权）
BS_HFQ_ADJUSTFLAG = "1"      # 后复权：计算价

# 旧表留证的行数（§8.9 第 3 项验收，arch-equity 实测）。
LEGACY_EXPECTED_ROWS = 6577120

# 列定义：两表同列，adj 表多一个 adjFactor（仅审计）。
# 金额列列名固定 `turnover`（与生产库/计算函数一致），值取 baostock 真实 amount。
_COLS = ("symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, "
         "volume REAL, turnover REAL")
DDL_RAW = ("CREATE TABLE IF NOT EXISTS %s (id INTEGER PRIMARY KEY AUTOINCREMENT, "
           "%s, UNIQUE(symbol,date))" % (TABLE_RAW, _COLS))
DDL_ADJ = ("CREATE TABLE IF NOT EXISTS %s (id INTEGER PRIMARY KEY AUTOINCREMENT, "
           "%s, adjFactor REAL, UNIQUE(symbol,date))" % (TABLE_ADJ, _COLS))

# ── 全量规模估算常量（来源：docs/价格数据缺陷诊断.md §5 表，arch-equity 实测/估）──
# 这些只用于 `--show-plan` 的纯计算估算，不联网、不写库、不代表已执行。
FULL_SYMBOLS = 5030              # 全市场 A 股（新浪清单 5000+，§5）
REQUESTS_PER_SYMBOL = 2          # raw + hfq 两次串行
FULL_BAR_ROWS = LEGACY_EXPECTED_ROWS   # 旧表行数 ≈ 全量 bar 数（§8.9 第3项实测）
BS_SAFE_LIMIT = 42000            # bs_guard.SAFE_LIMIT（独立额度文件）
FETCH_HOURS = (3.3, 5.6)         # baostock 串行双口径（§5 表：1.2~2s/次 × 10060）
REBUILD_HOURS = (2.2, 3.9)       # 全链重算（§5 表：panel/build-all/ts/pipeline）
SCHEDULE_HOURS = (6.5, 9.5)      # §5 表排期留余量


def full_plan_estimate() -> str:
    """纯计算的全量执行规模估算（不联网、不读库、不写库）。

    所有数字来自 `docs/价格数据缺陷诊断.md` §5 表；这里只做算术呈现，便于放行前
    一眼看清代价。不是实测，也不是「已经抓了这么多」。
    """
    requests = FULL_SYMBOLS * REQUESTS_PER_SYMBOL
    quota_pct = requests / BS_SAFE_LIMIT * 100.0
    quota_left = BS_SAFE_LIMIT - requests
    total_lo = FETCH_HOURS[0] + REBUILD_HOURS[0]
    total_hi = FETCH_HOURS[1] + REBUILD_HOURS[1]
    bars_per_symbol = FULL_BAR_ROWS / FULL_SYMBOLS
    return """\n全量执行规模估算（纯计算；来源 docs/价格数据缺陷诊断.md §5 表；未联网、未写库、未执行）
  · 抓取 bar 数      : {bars:,} 行（旧表 stock_daily 行数；约 {bps:,.0f} 行/票 × {syms:,} 票）
  · 两表写入          : 各 {bars:,} 行（raw 表 + adj 表配对写入）
  · baostock 请求数  : {syms:,} 票 × {rps} 口径 = {req:,} 次（单进程串行，禁止并发）
  · 独立 quota 占用  : {req:,} / {safe:,} = {pct:.1f}%（SAFE_LIMIT）；余量 {left:,} 次
  · 抓取耗时          : {f0}~{f1} h（1.2~2s/次 × {req:,} 次）
  · 全链重算          : {r0}~{r1} h（factor_panel + build-all + verify + ts + pipeline）
  · 合计              : {t0:.1f}~{t1:.1f} h；排期按 {s0}~{s1} h 留余量
  ⚠️ 以上为估算，不是实测；本批只在隔离库跑了 3 票 × 2 口径 = 6 次的小样本。
""".format(bars=FULL_BAR_ROWS, bps=bars_per_symbol, syms=FULL_SYMBOLS,
           rps=REQUESTS_PER_SYMBOL, req=requests, safe=BS_SAFE_LIMIT,
           pct=quota_pct, left=quota_left,
           f0=FETCH_HOURS[0], f1=FETCH_HOURS[1],
           r0=REBUILD_HOURS[0], r1=REBUILD_HOURS[1],
           t0=total_lo, t1=total_hi, s0=SCHEDULE_HOURS[0], s1=SCHEDULE_HOURS[1])


class RefuseError(RuntimeError):
    """fail-closed：目标库不满足隔离要求，拒绝执行。"""


RED_LINES = """\n执行红线（§8.9 VII，硬）：\n  · factor_panel 1.54 亿行全量重算不在本批，只写并行度/断点续传方案；\n  · baostock 单进程串行 + bs_guard 独立额度，源打挂了整条路就断；\n  · 旧表 stock_daily_legacy_qfq 现有字节一个不许改，只做改名方案；\n  · 第 11 步 8 步只写清单，本批一步都不跑（--show-plan 查看）。\n"""


def show_plan() -> str:
    """§8.9 第 11 步的 8 步执行顺序 + 第 12 项硬验收（只展示，不执行）。"""
    return """\n§8.9 生产库执行顺序（8 步，不可颠倒；本批一步都不执行）\n  ① 重抓 stock_daily / stock_daily_adj（--reset，非 incremental）\n  ② rebuild_panel.py 重算 factor_panel（先小样本验证通过才全量）\n  ③ panel_cache.py --clear（必须显式；不清则命中旧缓存，24 个 npy 全跳过）\n  ④ --build-all（84 min）\n  ⑤ --verify --verify-mode full（25 s 闸门；故意不清缓存时必须报警）\n  ⑥ python run_factor_pipeline.py（此时 factor_ts 因 rebuildId 变化走全量）\n  ⑦ 手动跑 factor_eval.py（pipeline 明确不跑它）\n  ⑧ 下游 rolling / export / equity_curve\n\n硬验收（§8.9 第 12 项）：picks 名单前后 diff 必须非空。\n  若一字不差 = 缓存没清（故障信号，不是「策略稳健」），必须与第 ⑤ 步\n  --verify 输出同时提交，缺一不算完成。\n\n暂缓（§8.9 第 13 项，硬）：factor_panel 1.54 亿行全量重算只写并行度/断点\n  续传方案，等 ①② 小样本验证通过、评审放行后再对生产库执行。\n""" + RED_LINES


# ══════════════════════════════════════════════════════════════
# 隔离守卫（复刻 io_bindings._reject_inplace 的判定，独立实现避免循环导入）
# ══════════════════════════════════════════════════════════════
def _abspath(value: str) -> str:
    return os.path.normcase(os.path.abspath(value))


def assert_isolated_db(db_path: str) -> str:
    """db 必须落在生产 data/ 之外，否则 fail-closed。

    Args:
        db_path: 目标 sqlite 文件路径。

    Returns:
        规范化绝对路径。

    Raises:
        RefuseError: db 落在生产 data/ 目录内，或与出厂 `data/sequoia_v2.db` 同路径。
    """
    ap = _abspath(db_path)
    prod_db = _abspath(PROD_DB)
    prod_dir = _abspath(HERE_DATA)
    if ap == prod_db or os.path.dirname(ap) == prod_dir:
        raise RefuseError(
            "拒绝：--db=%s 落在生产 data/ 目录内（生产库=%s）。重抓全库属于 §8.9 第 11 步，"
            "本批只在隔离临时库跑小样本；不试图绕过 fail-closed。" % (db_path, PROD_DB))
    return ap


# ══════════════════════════════════════════════════════════════
# 旧表改名留证（§8.9 第 3 项）—— 只生成 SQL / dry-run，不改旧表字节
# ══════════════════════════════════════════════════════════════
def rename_legacy_sql() -> str:
    """返回旧表改名留证的 SQL（不执行）。

    `ALTER TABLE ... RENAME TO ...` 在 SQLite 里只改 schema 中的表名，不触碰行数据
    字节 —— 满足 team-lead「旧表现有字节一个不许改」的红线。新 `stock_daily` 随后从
    空表重建（见 `create_tables`）。
    """
    return "ALTER TABLE %s RENAME TO %s" % (TABLE_RAW, TABLE_LEGACY)


def verify_legacy_rows(conn: sqlite3.Connection) -> Tuple[int, bool]:
    """改名后复核旧表行数 == LEGACY_EXPECTED_ROWS（§8.9 第 3 项验收）。

    Returns:
        (实际行数, 是否等于验收值)。表不存在时返回 (-1, False)。
    """
    try:
        n = conn.execute("SELECT COUNT(*) FROM %s" % TABLE_LEGACY).fetchone()[0]
    except sqlite3.OperationalError:
        return -1, False
    return int(n), int(n) == LEGACY_EXPECTED_ROWS


# ══════════════════════════════════════════════════════════════
# 建表（reset）
# ══════════════════════════════════════════════════════════════
def create_tables(conn: sqlite3.Connection, *, reset: bool = False) -> Dict[str, Any]:
    """建两张新表（raw + adj）；`reset` 时先 DROP 再建（仅隔离库）。"""
    did_reset = False
    if reset:
        conn.execute("DROP TABLE IF EXISTS %s" % TABLE_RAW)
        conn.execute("DROP TABLE IF EXISTS %s" % TABLE_ADJ)
        did_reset = True
    conn.execute(DDL_RAW)
    conn.execute(DDL_ADJ)
    conn.commit()
    return {"reset": did_reset, "raw": TABLE_RAW, "adj": TABLE_ADJ}


# ══════════════════════════════════════════════════════════════
# baostock 取数：raw + hfq 同批配对（单进程串行 + bs_guard）
# ══════════════════════════════════════════════════════════════
_BS_STATE: Dict[str, bool] = {"ready": False, "blacklist": False}


def _bs_login_once() -> bool:
    """登录一次复用；命中黑名单 10001011 立刻置位短路。"""
    if _BS_STATE["ready"]:
        return True
    if _BS_STATE["blacklist"]:
        return False
    import baostock as bs
    lg = bs.login()
    if getattr(lg, "error_code", "0") == "10001011":
        _BS_STATE["blacklist"] = True
        return False
    if getattr(lg, "error_code", "0") != "0":
        return False
    _BS_STATE["ready"] = True
    return True


def _query_adjust(bs_code: str, start: str, end: str, adjustflag: str
                  ) -> List[List[str]]:
    """按 adjustflag 取一批日线；返回行列表（每行 8 字段，顺序见 BS_FIELDS）。"""
    import baostock as bs
    rs = bs.query_history_k_data_plus(
        bs_code, BS_FIELDS, start_date=start, end_date=end,
        frequency="d", adjustflag=adjustflag)
    code = getattr(rs, "error_code", "0")
    if code == "10001011":
        _BS_STATE["blacklist"] = True
        raise RefuseError("baostock 黑名单 10001011，立即停止")
    if code != "0":
        raise RuntimeError("baostock query 失败 %s %s"
                           % (code, getattr(rs, "error_msg", "")))
    rows: List[List[str]] = []
    while rs.next():
        rows.append(rs.get_row_data())
    return rows


def fetch_pair(symbol: str, bs_code: str, start: str, end: str,
               guard: Any) -> Dict[str, Any]:
    """取一只票的 raw + hfq 配对，并计算 adjFactor（仅审计）。

    每次 query 前 `guard.spend(1)` + 节流 `time.sleep` —— 两次请求（raw/hfq）各记一次。
    adjFactor = hfq_close / raw_close，**只在审计输出里返回**，不写进任何计算。
    """
    if not _bs_login_once():
        raise RuntimeError("baostock 登录失败/黑名单，symbol=%s" % symbol)
    guard.spend(1)
    time.sleep(getattr(guard, "MIN_INTERVAL", 0.2) if hasattr(guard, "MIN_INTERVAL")
               else 0.2)
    raw_rows = _query_adjust(bs_code, start, end, BS_RAW_ADJUSTFLAG)
    guard.spend(1)
    time.sleep(0.2)
    hfq_rows = _query_adjust(bs_code, start, end, BS_HFQ_ADJUSTFLAG)

    raw_by_date = {r[0]: r for r in raw_rows}
    hfq_by_date = {r[0]: r for r in hfq_rows}
    common = sorted(set(raw_by_date) & set(hfq_by_date))
    bars: List[Dict[str, Any]] = []
    audit: List[Dict[str, Any]] = []
    for d in common:
        rr, hr = raw_by_date[d], hfq_by_date[d]
        raw_close = float(rr[4]) if rr[4] else 0.0
        hfq_close = float(hr[4]) if hr[4] else 0.0
        factor = (hfq_close / raw_close) if raw_close > 0 else None
        # 金额字段：两份都返回真实 amount（baostock amount 不随复权变），取 raw 的。
        bars.append({
            "date": d,
            # 展示表用 raw OHLC；计算表用 hfq OHLC。两份同批配对，绝不混用。
            "raw_open": float(rr[1]) if rr[1] else None,
            "raw_high": float(rr[2]) if rr[2] else None,
            "raw_low": float(rr[3]) if rr[3] else None,
            "raw_close": raw_close,
            "open": float(hr[1]) if hr[1] else None,
            "high": float(hr[2]) if hr[2] else None,
            "low": float(hr[3]) if hr[3] else None,
            "close": hfq_close, "volume": float(hr[5]) if hr[5] else None,
            "turnover": float(rr[6]) if rr[6] else None,
            "adjFactor": factor,
        })
        audit.append({"date": d, "raw_close": raw_close, "hfq_close": hfq_close,
                      "adjFactor": factor})
    return {"symbol": symbol, "bs_code": bs_code, "bars": bars, "audit": audit,
            "n_raw": len(raw_rows), "n_hfq": len(hfq_rows), "n_common": len(common)}


# ══════════════════════════════════════════════════════════════
# 写入：计算表写死 TABLE_ADJ，展示表写死 TABLE_RAW
# ══════════════════════════════════════════════════════════════
def write_pair(conn: sqlite3.Connection, pair: Dict[str, Any]) -> Dict[str, int]:
    """同批 bar 配对写入两表。

    - 计算表（`COMPUTE_WRITE_TABLE` = `stock_daily_adj`）：hfq 价 + 真实 turnover + adjFactor
    - 展示表（`DISPLAY_READ_TABLE` = `stock_daily`）：raw 价 + 真实 turnover（无 adjFactor）

    审计用 audit 列表单独返回给调用方复核乘性/台阶，绝不参与 WRITE。
    """
    symbol = pair["symbol"]
    # 注意：这里不能直接复用 pair["bars"] 写 raw 表 —— bars 里是 hfq 价。
    # 展示表需要 raw 价，由 audit 里的 raw_close + 原始 open/high/low 重建。
    # 为避免二次联网，fetch_pair 已在 bars 里同时带 raw 的 OHLC（见下）。
    adj_rows = [(symbol, b["date"], b["open"], b["high"], b["low"], b["close"],
                 b["volume"], b["turnover"], b["adjFactor"]) for b in pair["bars"]]
    raw_rows = [(symbol, b["date"], b["raw_open"], b["raw_high"], b["raw_low"],
                 b["raw_close"], b["volume"], b["turnover"]) for b in pair["bars"]]
    conn.executemany(
        "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover,adjFactor) "
        "VALUES(?,?,?,?,?,?,?,?,?)" % COMPUTE_WRITE_TABLE, adj_rows)
    conn.executemany(
        "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover) "
        "VALUES(?,?,?,?,?,?,?,?)" % DISPLAY_READ_TABLE, raw_rows)
    conn.commit()
    return {"adj": len(adj_rows), "raw": len(raw_rows)}


# ══════════════════════════════════════════════════════════════
# 审计：adjFactor 乘性与台阶（§8.2 判据 1），仅复核不计算
# ══════════════════════════════════════════════════════════════
def audit_multiplicative(pair: Dict[str, Any]) -> Dict[str, Any]:
    """复核 hfq/raw 乘性一致性：adjFactor = hfq_close/raw_close 逐日自洽。

    台阶检测：adjFactor 相邻日的比值 != 1 视为一个台阶（除息日附近）。
    本函数**只读**、只输出审计结论，任何返回值都不进入价格计算。
    """
    steps: List[Dict[str, Any]] = []
    prev: Optional[float] = None
    prev_date: Optional[str] = None
    for a in pair["audit"]:
        f = a.get("adjFactor")
        if f is None or f <= 0:
            continue
        if prev is not None and prev > 0 and abs(f / prev - 1.0) > 1e-6:
            steps.append({"date": a["date"], "prevDate": prev_date,
                          "factor": round(f, 8), "prevFactor": round(prev, 8),
                          "stepRatio": round(f / prev, 8)})
        prev, prev_date = f, a["date"]
    return {"symbol": pair["symbol"], "nSteps": len(steps), "steps": steps[:20],
            "firstFactor": (pair["audit"][0]["adjFactor"]
                            if pair["audit"] else None),
            "lastFactor": (pair["audit"][-1]["adjFactor"]
                           if pair["audit"] else None)}


# ══════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════
def _bs_code(symbol: str) -> str:
    """6 位纯代码 → baostock 码（60/68→sh.，其余→sz.）。"""
    if symbol.startswith(("60", "68", "9")):
        return "sh." + symbol
    return "sz." + symbol


def _audit_existing_db(db_abs: str, symbols_csv: str) -> int:
    """只读复核隔离库：点名票的 hfq/raw 比值一致性 + adjFactor 台阶日期。

    这是 team-lead 要的硬证据输出（raw/hfq 比值、台阶是否落除息日），可复跑、
    不联网、不写库。
    """
    if not os.path.exists(db_abs):
        print("✗ 隔离库不存在：%s（先跑 --execute 建库）" % db_abs)
        return 3
    conn = sqlite3.connect(db_abs)
    try:
        syms = [s.strip() for s in symbols_csv.split(",") if s.strip()]
        if not syms:
            syms = [r[0] for r in conn.execute(
                "SELECT DISTINCT symbol FROM %s ORDER BY symbol" % TABLE_ADJ)]
        print("\n=== raw/hfq 比值复核（adjFactor = hfq_close/raw_close，仅审计）===")
        for sym in syms:
            # 全量乘性自洽误差
            q = ("SELECT MAX(ABS((a.close/r.close)-a.adjFactor)), COUNT(*) "
                 "FROM %s a JOIN %s r ON a.symbol=r.symbol AND a.date=r.date "
                 "WHERE r.close>0 AND a.symbol=?" % (TABLE_ADJ, TABLE_RAW))
            row = conn.execute(q, (sym,)).fetchone()
            max_err, n = row[0], row[1]
            # adjFactor 台阶（相邻日比值 !=1）
            steps = []
            prev = None
            for d, f in conn.execute(
                    "SELECT date, adjFactor FROM %s WHERE symbol=? ORDER BY date"
                    % TABLE_ADJ, (sym,)):
                if prev is not None and prev[1] and abs(f / prev[1] - 1.0) > 1e-6:
                    steps.append((d, prev[0], f / prev[1]))
                prev = (d, f)
            first_last = conn.execute(
                "SELECT MIN(adjFactor), MAX(adjFactor) FROM %s WHERE symbol=?"
                % TABLE_ADJ, (sym,)).fetchone()
            print("  %s 配对=%d max|hfq/raw-adjF|=%.2e adjF∈[%.6f,%.6f] 台阶=%d"
                  % (sym, n, max_err or 0.0, first_last[0] or 0.0,
                     first_last[1] or 0.0, len(steps)))
            for d, pd, ratio in steps[:5]:
                print("      台阶 %s（前一交易日 %s）：adjFactor ×%.6f → 除息日"
                      % (d, pd, ratio))
        return 0
    finally:
        conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="价格口径修复：raw/hfq 两表分离重抓（§8.9 I）")
    ap.add_argument("--db", default="", help="隔离 sqlite 路径（禁止生产 data/；执行模式必填）")
    ap.add_argument("--symbols", default="", help="逗号分隔的 6 位票码（小样本用）")
    ap.add_argument("--start", default="2021-01-01")
    ap.add_argument("--end", default="2021-12-31")
    ap.add_argument("--reset", action="store_true", help="先 DROP 两表再建（仅隔离库）")
    ap.add_argument("--rename-legacy", action="store_true", help="演示旧表改名留证 SQL")
    ap.add_argument("--execute", action="store_true", help="真正落盘/联网；默认 dry-run")
    ap.add_argument("--quota-path", default="",
                    help="bs_guard 独立额度文件；默认 temp 目录（不碰生产额度）")
    ap.add_argument("--audit-db", action="store_true",
                    help="只读复核已有隔离库：点名票 hfq/raw 比值 + adjFactor 台阶；不联网不写库")
    ap.add_argument("--show-plan", action="store_true",
                    help="打印 §8.9 第 11 步 8 步执行顺序 + 第 13 项暂缓项 + 全量估算；不执行")
    ap.add_argument("--plan-full", action="store_true",
                    help="只打印全量执行规模估算（bar/请求/quota/耗时）；不联网不写库")
    args = ap.parse_args(argv)

    if args.plan_full:
        print(full_plan_estimate())
        return 0
    if args.show_plan:
        print(show_plan())
        print(full_plan_estimate())
        return 0

    if not args.db:
        print("✗ 执行模式必须给 --db <隔离库路径>（--show-plan 除外）")
        return 2

    print("=" * 72)
    print("rebuild_daily — raw/hfq 两表分离重抓（%s）"
          % ("EXECUTE" if args.execute else "DRY-RUN"))
    print("=" * 72)

    # 1) 隔离守卫（fail-closed）
    try:
        db_abs = assert_isolated_db(args.db)
    except RefuseError as exc:
        print("✗", exc)
        return 2
    print("✓ 隔离守卫通过：db=%s" % db_abs)

    # 2.5) 只读审计模式：复核已有隔离库的 raw/hfq 比值与 adjFactor 台阶（不联网）
    if args.audit_db:
        return _audit_existing_db(db_abs, args.symbols)

    # 3) 旧表改名留证方案（默认只打印 SQL）
    if args.rename_legacy:
        sql = rename_legacy_sql()
        print("旧表改名留证方案：%s" % sql)
        print("  验收：改名后 stock_daily_legacy_qfq 行数应 = %d"
              % LEGACY_EXPECTED_ROWS)
        if not args.execute:
            print("  （dry-run：未执行 ALTER TABLE，未触碰旧表字节）")

    if not args.execute:
        print("\n✓ dry-run 完成：未建表、未联网、未写任何库。")
        return 0

    # 3) 隔离库建表
    conn = sqlite3.connect(db_abs)
    try:
        info = create_tables(conn, reset=args.reset)
        print("✓ 建表完成：%s" % info)

        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
        if not symbols:
            print("未指定 --symbols，仅建表，不联网抓数。")
            return 0

        quota_path = args.quota_path or os.path.join(
            tempfile.gettempdir(), "bs_quota_rebuild_daily.json")
        import bs_guard
        guard = bs_guard.Guard(path=quota_path)
        print("✓ bs_guard 独立额度：%s（今日剩余 %s 次）"
              % (quota_path, guard.remaining()))

        results: Dict[str, Any] = {}
        for sym in symbols:
            try:
                pair = fetch_pair(sym, _bs_code(sym), args.start, args.end, guard)
                wrote = write_pair(conn, pair)
                audit = audit_multiplicative(pair)
                results[sym] = {"written": wrote, "audit": audit,
                                "n_raw": pair["n_raw"], "n_hfq": pair["n_hfq"],
                                "n_common": pair["n_common"]}
                print("  ✓ %s: raw=%d hfq=%d common=%d 写入 adj=%d/raw=%d "
                      "adjFactor 台阶=%d"
                      % (sym, pair["n_raw"], pair["n_hfq"], pair["n_common"],
                         wrote["adj"], wrote["raw"], audit["nSteps"]))
            except (RefuseError, RuntimeError) as exc:
                print("  ✗ %s: %s" % (sym, exc))
                results[sym] = {"error": str(exc)}
                if "黑名单" in str(exc):
                    break

        # 4) 审计摘要（raw/hfq 比值、台阶）——硬证据，落进 stdout
        print("\n审计摘要（adjFactor = hfq/raw，仅审计不参与计算）：")
        for sym, r in results.items():
            if "audit" in r:
                a = r["audit"]
                print("  %s first=%.8f last=%.8f steps=%d"
                      % (sym, a["firstFactor"] or 0.0, a["lastFactor"] or 0.0,
                         a["nSteps"]))

        # 5) 验收入库行数（隔离库）
        n_raw = conn.execute("SELECT COUNT(*) FROM %s" % TABLE_RAW).fetchone()[0]
        n_adj = conn.execute("SELECT COUNT(*) FROM %s" % TABLE_ADJ).fetchone()[0]
        print("\n隔离库行数：raw=%d adj=%d" % (n_raw, n_adj))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
