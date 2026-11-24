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

    # 每日增量（生产：两表同源同批配对追加，raw + hfq 一次抓两份）
    python rebuild_daily.py --incremental --db <db> --execute --yes

增量模式（2026-11-22 切表后唯一的写价入口）
------------------------------------------
`bulk_backfill.py` 只有一条写入口：`INSERT OR REPLACE INTO stock_daily`，**完全不碰**
`stock_daily_adj`。切表之后如果每日增量还走它，行情表天天前进、计算价表原地不动，
`stock_daily_adj` 会越来越旧 —— 因子链锚在过期价格上却毫无报错。所以增量必须走本文件
的 `--incremental`：`fetch_pair()` 一次拿 raw(adjustflag=3) + hfq(adjustflag=1) 两份
同批 bar，`write_pair()` 配对写两表（金额列同一个真实成交额）。

起点按**每只票**算：`MAX(MAX(stock_daily.date), MAX(stock_daily_adj.date)) + 1 天`
（一条 GROUP BY 取出，不逐票查）。`start > 今天` 的票计 skipped。
断点续传：progress 文件（`<db>.incr_progress.json`，按 runDate 分桶）+ `INSERT OR REPLACE`
幂等，重跑不会重复写、也不会漏票。失败票逐条列出票号 + 原因，**绝不静默吞错**。

生产写入需要两道显式令牌（与 `bulk_backfill.py` 同款）：`--execute` + `--yes`；
全量重抓（会 DROP/rename 三张表）仍然**只准隔离库**，`assert_isolated_db` 原样保留。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import date as _date, datetime as _dt, timedelta as _td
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

# ── 增量模式常量 ──
# 每 N 票落一次 progress（`write_pair` 内每票已经 commit，比「每 N 票 commit」更细，
# 中断最多丢 1 票；progress 是给人看 + 让重跑跳过已成的，故按 N 票落盘即可）。
INCREMENTAL_COMMIT_EVERY = 20
PROGRESS_SUFFIX = ".incr_progress.json"

# ── 网络错误自愈 / 熔断（2026-11-24 事故：连续 1263 只 10002007 白烧额度）──
# baostock 会话中途被掐时，`query_history_k_data_plus` 会稳定返回
# 10002007「网络接收错误」。它不是黑名单（10001011），不过 guard 也不认识它，
# 于是老代码会一只一只撞下去：0 写入、每票烧 2 次额度，直到把日额度打光。
# 现在的策略：连续 NET_ERR_RELOGIN_AFTER 票同类网络错 → 强制重登一次（会话自愈），
# 重登满 NET_ERR_MAX_RELOGIN 次后仍连续错 → 认输并中断，把剩余票留给重跑。
NET_ERR_RELOGIN_AFTER = 20
NET_ERR_MAX_RELOGIN = 2
NET_ERR_MARKERS = ("10002007", "网络接收错误")
RELOGIN_SLEEP_SEC = 2.0


def _is_net_err(msg: Any) -> bool:
    """这条错误是不是「网络接收类」（可重登自愈）。

    刻意只认 10002007 / 网络接收错误：黑名单 10001011、退市、字段缺失都不能算，
    否则会把「账号已被封」误判成「网络抖动」，重登一次等于又送一次封禁探测。
    """
    s = str(msg or "")
    return any(m in s for m in NET_ERR_MARKERS)


def _fail_symbol(rec: Any) -> str:
    """从 failed 记录里取票号 —— 兼容新 dict 格式与旧「纯票号字符串」格式。"""
    if isinstance(rec, dict):
        return str(rec.get("symbol") or "")
    return str(rec or "")


def _fail_reason(rec: Any) -> str:
    """从 failed 记录里取原因 —— 兼容 `reason` / `error` 两种写法与纯字符串。"""
    if isinstance(rec, dict):
        for k in ("reason", "error", "message"):
            if rec.get(k):
                return str(rec[k])
        return ""
    return ""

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


def is_prod_db(db_path: str) -> bool:
    """`db_path` 是否就是生产库（出厂 `data/sequoia_v2.db` 或落在生产 `data/` 内）。"""
    if not db_path:
        return False
    ap = _abspath(db_path)
    return ap == _abspath(PROD_DB) or os.path.dirname(ap) == _abspath(HERE_DATA)


def resolve_incremental_target(db_path: str, *, execute: bool, yes: bool) -> str:
    """增量模式的目标库判定（与 `assert_isolated_db` 物理分成两个函数）。

    为什么单独一个函数，而不是给 `assert_isolated_db` 加分支
    ------------------------------------------------------
    `assert_isolated_db` 保护的是**全量重抓**（会 DROP / RENAME 三张表，一旦落到生产
    就是 11-19 那类事故）。增量只做「两表配对追加新行」，风险面完全不同，但也不能因此
    放宽全量那条。物理分成两个函数，让「能不能写生产」在调用点一眼可读，不靠一个布尔
    参数在里面拐弯。

    Args:
        db_path: 目标 sqlite 路径。
        execute: 调用方是否给了 `--execute`（第一道令牌）。
        yes: 调用方是否给了 `--yes`（第二道令牌，非交互环境必须显式）。

    Returns:
        绝对路径。

    Raises:
        RefuseError: 目标落在生产 `data/` 内且两道令牌不齐；或隔离库不满足隔离要求。

    注意 `execute=False`（dry-run）**不**被拒绝：只读地打印一遍计划是安全的，
    真正要防的是「写」。dry-run 分支会以 `mode=ro` 打开库，不写 progress、不联网。
    """
    if not is_prod_db(db_path):
        # 隔离库：行为完全沿用全量模式的守卫，不放松一毫米。
        return assert_isolated_db(db_path)
    if not execute:
        # dry-run：只读预览计划，不写库/不写 progress/不联网。
        return os.path.abspath(db_path)
    import io_bindings
    if not io_bindings.confirm_prod_write(
            [os.path.abspath(db_path)], prog="rebuild_daily.py --incremental", yes=yes):
        raise RefuseError(
            "拒绝：写生产库 %s 需要二次确认（非交互环境请显式加 --yes）" % db_path)
    return os.path.abspath(db_path)


# ══════════════════════════════════════════════════════════════
# 增量模式：两表配对追加（起点按每票算）
# ══════════════════════════════════════════════════════════════
def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    """表是否存在（sqlite_master 探测；读操作，不建表、不写库）。"""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone()
    except sqlite3.DatabaseError:
        return False
    return row is not None


def incremental_start_map(conn: sqlite3.Connection) -> Dict[str, str]:
    """每只票的增量起点 = `MAX(两表各自 MAX(date))` + 1 天。

    **一条 SQL 取完**（`GROUP BY symbol`），不逐票查 —— 5000 票逐票查会多 5000 次
    往返，且开跑前的窗口越长、与调度器的两表竞态越难解释。

    用 `UNION ALL` 而不是 JOIN：某些票可能只在一张表里有数据（历史遗留 / 半途中断），
    JOIN 会让它们整票消失，等于静默漏票。

    Returns:
        `{symbol: "YYYY-MM-DD"}`（起点日期）。
    """
    sql = ("SELECT symbol, MAX(d) FROM ("
           "  SELECT symbol, MAX(date) AS d FROM %s GROUP BY symbol"
           "  UNION ALL"
           "  SELECT symbol, MAX(date) AS d FROM %s GROUP BY symbol"
           ") GROUP BY symbol" % (TABLE_RAW, TABLE_ADJ))
    out: Dict[str, str] = {}
    for sym, mx in conn.execute(sql):
        if not mx:
            continue
        try:
            d = _dt.strptime(str(mx)[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        out[str(sym)] = (d + _td(days=1)).strftime("%Y-%m-%d")
    return out


def plan_incremental(conn: sqlite3.Connection, symbols: Sequence[str],
                     end_date: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """算出本次增量的任务清单与跳过清单。

    Args:
        conn: 目标库连接（只读即可）。
        symbols: 要处理的 6 位票码；空序列 = 用库里已有 universe。
        end_date: 收尾日期（通常是今天）。

    Returns:
        `(tasks, skipped)`。task = `{symbol, bs_code, start, end}`；
        skipped = `{symbol, reason}`。
    """
    starts = incremental_start_map(conn)
    syms = list(symbols) if symbols else sorted(starts)
    tasks: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for sym in syms:
        start = starts.get(sym)
        if start is None:
            # 增量不负责建首段历史：库里一行都没有的票必须走全量 rebuild。
            skipped.append({"symbol": sym,
                            "reason": "库中无任何历史（增量不建首段，需全量 rebuild）"})
            continue
        if start > end_date:
            skipped.append({"symbol": sym,
                            "reason": "已最新（start=%s > end=%s）" % (start, end_date)})
            continue
        tasks.append({"symbol": sym, "bs_code": _bs_code(sym),
                      "start": start, "end": end_date})
    return tasks, skipped


def progress_path_for(db_abs: str) -> str:
    """断点续传 progress 文件路径（与目标库同目录，不碰生产其他路径）。"""
    return db_abs + PROGRESS_SUFFIX


def default_quota_path(db_abs: str) -> str:
    """bs_guard 额度文件的默认落点。

    * `BS_QUOTA_PATH` 环境变量给了就尊重（测试/CI 用临时文件）；
    * 生产库 → 生产额度账本 `data/bs_quota.json`（**必须**共用一个账本，否则
      独立临时账本会让黑名单/日额度形同虚设）；
    * 隔离库 → temp 目录下的独立账本，绝不污染生产额度计数。
    """
    env = os.environ.get("BS_QUOTA_PATH")
    if env:
        return env
    if is_prod_db(db_abs):
        return os.path.join(HERE_DATA, "bs_quota.json")
    return os.path.join(tempfile.gettempdir(), "bs_quota_rebuild_daily.json")


def load_progress(path: str, run_date: str) -> Dict[str, Any]:
    """读 progress；`runDate` 不是今天则视为空（跨日不继承 done 列表）。

    跨日必须重置：`done` 是「今天这次跑已经写成哪些票」，昨天的列表如果继承下来，
    今天真该抓的票会被直接跳过 —— 那是静默漏数，比报错严重得多。跨日之后的重跑
    靠 `INSERT OR REPLACE` 幂等 + 起点由库内 MAX(date) 重算，天然安全。
    """
    blank: Dict[str, Any] = {"runDate": run_date, "done": [], "updated": [],
                             "skipped": [], "failed": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return blank
    if not isinstance(data, dict) or data.get("runDate") != run_date:
        return blank
    for key in ("done", "updated", "skipped", "failed"):
        if not isinstance(data.get(key), list):
            data[key] = []
    data["runDate"] = run_date
    return data


def drop_stale_done(done, tasks, end_date, emit=None):
    """从 `done` 里剔除「声称写过、但库里还没到 end_date」的票。

    `done` 只证明「今天碰过这只票」，**不证明「库里已经有 end_date 这一行」**。
    2026-11-24 实测踩到：早上 09:37 跑过一次增量（当时 baostock 还没发布当日数据，
    抓到的最新一根是 11-23），5030 只照样全被记进 done；晚上 11-24 的真数据出来后
    再跑，整批被当成「今日已完成」直接跳过，updated=0 —— 数据永远补不上，而进度徽标
    还显示 100%，比没跑更误导。

    判据用 `tasks`：`plan_incremental()` 已经把库里已达 end_date 的票放进 skipped，
    所以能出现在 tasks 里就说明库内 MAX(date) 还没到 end，这种票必须重抓。

    反向必须成立且已被测试守住：**跑完之后 tasks 为空 → done 一个都不剔除**。
    否则调度器每天重跑一次就会把 5030 只全部重抓，额度当天耗尽。

    Args:
        done: 进度文件里的已完成票集合（或列表）。
        tasks: 本次 `plan_incremental()` 产出的待抓清单，元素需含 "symbol"。
        end_date: 本次收尾日期（仅用于提示文案）。
        emit: 可选输出函数。

    Returns:
        `(new_done, stale)` —— new_done 为剔除后的集合，stale 为被剔除的票集合。
    """
    done = set(str(s) for s in (done or []))
    task_syms = {t["symbol"] for t in (tasks or [])}
    stale = done & task_syms
    if stale and emit:
        emit("  进度文件误记为已完成的 %d 只，库里其实还没到 %s，本次重抓"
             % (len(stale), end_date))
    return done - stale, stale


def save_progress(path: str, prog: Dict[str, Any]) -> None:
    """原子写 progress（tmp + os.replace）；写失败只告警，不影响已落库的数据。"""
    data = dict(prog)
    data["updatedAt"] = _dt.now().isoformat(timespec="seconds")
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        print("  [警告] progress 写入失败（已落库数据不受影响）：%s" % exc)


def run_incremental(conn: sqlite3.Connection, tasks: List[Dict[str, Any]],
                    skipped: List[Dict[str, str]], *, db_abs: str, guard: Any,
                    end_date: str,
                    commit_every: int = INCREMENTAL_COMMIT_EVERY,
                    emit: Any = print) -> Dict[str, Any]:
    """执行增量抓取 + 两表配对写入（串行、断点续传、失败逐条列出）。

    Args:
        conn: 已连接的目标库。
        tasks: `plan_incremental()` 产出的任务清单。
        skipped: `plan_incremental()` 产出的跳过清单（会并入返回值）。
        db_abs: 目标库绝对路径（progress 文件放它旁边）。
        guard: `bs_guard.Guard` 实例（每票 2 次请求）。
        end_date: 收尾日期。
        commit_every: 每 N 票落一次 progress。
        emit: 输出函数（测试可注入收集器）。

    Returns:
        `{updated, skipped, failed, rows, progress, resumed}`。其中 `updated` /
        `failed` / `skipped` / `rows` 都是**本次调用**的，progress 文件里另有累计
        副本（供中断后对账；不要把两处数字混着读）。
    """
    run_date = _dt.now().strftime("%Y-%m-%d")
    ppath = progress_path_for(db_abs)
    prog = load_progress(ppath, run_date)
    done = set(str(s) for s in (prog.get("done") or []))
    # `done` 只证明「今天碰过这只票」，不证明「库里已有 end_date 那一行」——
    # 早上先跑一次（当时当日数据还没发布）会把整批记成已完成，晚上真数据就再也进不来。
    # 判据与反例（跑完后 tasks 为空时不许重抓）都在 drop_stale_done 的 docstring 里。
    done, stale_done = drop_stale_done(done, tasks, end_date, emit)
    # progress 里的累计副本：已成的票不再算失败（它后来补上了），保留其余历史记录
    prev_updated: List[Dict[str, Any]] = list(prog.get("updated") or [])
    # `_fail_symbol` 兼容旧格式（纯票号字符串）与 dict —— 生产上正在用的进度文件
    # 就是老格式，直接 f.get("symbol") 会在 str 上抛 AttributeError。
    prev_failed: List[Any] = [
        f for f in (prog.get("failed") or []) if _fail_symbol(f) not in done]
    prev_skipped: List[Dict[str, str]] = list(prog.get("skipped") or [])

    # 本次调用的记录（返回值只报本次，避免「updated=3」其实只抓了 1 只的误导）
    updated: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []
    skipped_all: List[Dict[str, str]] = list(skipped)

    pending = [t for t in tasks if t["symbol"] not in done]
    resumed = [t["symbol"] for t in tasks if t["symbol"] in done]
    if resumed:
        emit("  断点续传：跳过今日已完成的 %d 只（%s%s）"
             % (len(resumed), ",".join(resumed[:5]), "…" if len(resumed) > 5 else ""))

    # 今日计划票数（写进 progress 的 `total`，供 /api/sync-progress 判「跑完了没有」）。
    #
    # 为什么不是 `len(tasks)`：断点续传时 `plan_incremental()` 会把今天已经写过的票
    # 判成「已最新」扔进 skipped，于是 tasks 只剩剩下的那部分，而 progress 里的 `done`
    # 是**累计**的（3000 + 剩 2030）。若把 total 写成 len(tasks)=2030，前端会看到
    # done(3000) >= total(2030) 立刻判「已完成」—— 一个中断重跑就能骗过进度条。
    # 正确口径 = 今天该处理的票数 = 已完成的 + 还没做的（两者不相交，故直接相加）。
    # 首次跑就是 len(tasks)（done 为空）；退市/停牌导致 universe 少于 5030 时这个数也
    # 跟着小，`done >= total` 仍能正确判完成，不会被误判成「疑似中断」。
    plan_total = len(done) + len(pending)

    # 网络错自愈 / 熔断状态（见 NET_ERR_* 常量处的说明）
    consec_net_err = 0
    relogin_count = 0
    abort_msg = ""
    attempted = 0

    def _flush_progress() -> None:
        # 过滤要在**写入时**做，不能只在入口算一次 `prev_failed`：
        # 上一轮失败的票，会在本轮被 --symbols/重跑补回来，此刻它已经进了 `done`。
        # 若沿用入口那份快照，进度文件会一直挂着「失败 1263」而实际早已补齐 ——
        # 徽标就是这么把「已修好」显示成「还在错」的（2026-11-24 实测踩到）。
        still_failed = [f for f in (prev_failed + failed)
                        if _fail_symbol(f) not in done]
        data = {"runDate": run_date, "done": sorted(done),
                "total": plan_total,
                "updated": prev_updated + updated,
                "skipped": prev_skipped + skipped_all,
                "failed": still_failed}
        if abort_msg:
            # 中断原因必须落盘：否则前端只看到「进度不动 + 疑似中断」，事后无从复盘
            data["message"] = abort_msg
            data["aborted"] = True
        save_progress(ppath, data)

    rows_adj = 0
    rows_raw = 0
    # 前置准入：黑名单 / 今日额度。不足就整批不跑，绝不「跑到一半超额」。
    guard.require_can_run(0)

    for idx, task in enumerate(pending):
        sym = task["symbol"]
        remain = guard.remaining()
        if remain < 2:
            reason = "bs_guard 今日额度不足（剩余 %d < 2，raw+hfq 各需 1 次）" % remain
            emit("  ✗ %s: %s" % (sym, reason))
            failed.append({"symbol": sym, "reason": reason})
            for rest in pending[idx + 1:]:
                failed.append({"symbol": rest["symbol"], "reason": "额度不足，未执行"})
            break
        blacklisted = False
        fetched_ok = False
        net_err = False
        attempted += 1
        try:
            # fetch_pair 内部：raw/hfq 各 spend(1) + 节流；两表同源同批配对。
            pair = fetch_pair(sym, task["bs_code"], task["start"], task["end"], guard)
            if not pair["bars"]:
                emit("  · %s: %s~%s 区间内无新 bar（已最新）"
                     % (sym, task["start"], task["end"]))
                skipped_all.append({"symbol": sym, "reason": "区间内无新 bar"})
                done.add(sym)
            else:
                wrote = write_pair(conn, pair)
                rows_adj += wrote["adj"]
                rows_raw += wrote["raw"]
                done.add(sym)
                updated.append({"symbol": sym, "start": task["start"],
                                "end": task["end"], "bars": len(pair["bars"]),
                                "adj": wrote["adj"], "raw": wrote["raw"]})
                emit("  ✓ %s: %s~%s bars=%d 写入 adj=%d/raw=%d"
                     % (sym, task["start"], task["end"], len(pair["bars"]),
                        wrote["adj"], wrote["raw"]))
            fetched_ok = True
        except (RefuseError, RuntimeError) as exc:
            reason = str(exc)
            failed.append({"symbol": sym, "reason": reason})
            emit("  ✗ %s: %s" % (sym, reason))
            blacklisted = "黑名单" in reason or "10001011" in reason
            # 网络类错误单独标记：它既不是「这只票有问题」，也不是黑名单，
            # 而是**会话废了** —— 后面每只都会以同样方式失败，必须重登或中断。
            net_err = (not blacklisted) and _is_net_err(reason)
        if blacklisted:
            for rest in pending[idx + 1:]:
                failed.append({"symbol": rest["symbol"],
                               "reason": "baostock 黑名单，未执行"})
            break
        if fetched_ok:
            consec_net_err = 0            # 成功一只就清零（非网络错不影响该计数）
        elif net_err:
            consec_net_err += 1
            _note_net_failure(guard)      # 让账本 failures 能反映「打水漂的请求」
            if consec_net_err >= NET_ERR_RELOGIN_AFTER:
                if relogin_count >= NET_ERR_MAX_RELOGIN:
                    left = len(pending) - (idx + 1)
                    abort_msg = ("连续网络错误，已中断：已写入 %d 只，剩余 %d 只留待重跑"
                                 "（重登 %d 次仍失败）" % (len(updated), left, relogin_count))
                    emit("  ✗ " + abort_msg)
                    break
                relogin_count += 1
                emit("  ⚠ 连续 %d 次网络错误，已重新登录 baostock（第 %d/%d 次）"
                     % (consec_net_err, relogin_count, NET_ERR_MAX_RELOGIN))
                note_login = getattr(guard, "note_login", None)
                if callable(note_login):
                    try:
                        note_login()      # 重登也算一次对 baostock 的调用
                    except Exception:
                        pass
                _bs_relogin(emit)
                consec_net_err = 0
        if (idx + 1) % max(1, int(commit_every)) == 0:
            conn.commit()
            _flush_progress()

    conn.commit()
    _flush_progress()
    return {"updated": updated, "skipped": skipped_all, "failed": failed,
            "rows": {"adj": rows_adj, "raw": rows_raw}, "progress": ppath,
            "resumed": resumed, "end": end_date,
            "aborted": abort_msg, "relogin": relogin_count, "attempted": attempted}


def summarize_incremental(res: Dict[str, Any]) -> str:
    """增量结果的一屏汇总（updated / skipped / failed 三行 + 失败票号原因）。"""
    lines: List[str] = []
    lines.append("增量汇总（end=%s）：updated=%d skipped=%d failed=%d；写入 adj=%d / raw=%d"
                 % (res.get("end"), len(res.get("updated") or []),
                    len(res.get("skipped") or []), len(res.get("failed") or []),
                    (res.get("rows") or {}).get("adj", 0),
                    (res.get("rows") or {}).get("raw", 0)))
    if res.get("resumed"):
        lines.append("  断点续传跳过（今日已完成）：%s"
                     % ", ".join(res["resumed"][:10]))
    if res.get("aborted"):
        lines.append("  ⚠ 已中断：%s（重登 %d 次）" % (res["aborted"], res.get("relogin", 0)))
    elif res.get("relogin"):
        lines.append("  网络错误自愈：重登 baostock %d 次后恢复" % res["relogin"])
    if res.get("failed"):
        lines.append("  失败（逐条列出，不许静默吞错）：")
        for item in res["failed"]:
            lines.append("    - %s: %s" % (_fail_symbol(item), _fail_reason(item)))
    if res.get("skipped"):
        lines.append("  跳过 %d 只（示例前 5）：%s"
                     % (len(res["skipped"]),
                        "; ".join("%s=%s" % (s.get("symbol"), s.get("reason"))
                                  for s in res["skipped"][:5])))
    lines.append("  progress: %s" % res.get("progress"))
    # 机器可读的收尾行：调度器据此把计数写进 state（便于页面显示「补了几只、几只失败」）。
    # 人看的明细在上面，这一行只给程序读，格式改动要同步 scheduler._parse_incr_result。
    failed_syms = ",".join(_fail_symbol(f) for f in (res.get("failed") or [])[:20])
    lines.append("INCR_RESULT updated=%d skipped=%d failed=%d failedSymbols=%s"
                 % (len(res.get("updated") or []), len(res.get("skipped") or []),
                    len(res.get("failed") or []), failed_syms or "-"))
    return "\n".join(lines)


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


def _bs_relogin(emit: Any = print) -> bool:
    """强制重登 baostock（网络错自愈）：logout → sleep → login。

    会话被服务端掐掉后，同一进程里的 socket 已经废了，光重试 query 是不会好的 ——
    必须重新握手。返回 True 表示重登后可用。**失败也不抛**：调用方要能继续走
    「重登满次数就中断」的判定，而不是在这里炸掉。
    """
    import baostock as bs
    try:
        bs.logout()
    except Exception:
        pass                       # logout 失败无所谓，目的只是丢旧会话
    time.sleep(RELOGIN_SLEEP_SEC)
    _BS_STATE["ready"] = False     # 强制 _bs_login_once 真的去登录
    try:
        ok = _bs_login_once()
    except Exception as exc:
        emit("  [警告] 重登 baostock 异常：%s" % exc)
        return False
    return bool(ok)


def _note_net_failure(guard: Any) -> None:
    """把一次网络失败记进额度账本（`bs_quota.json` 的 failures 字段）。

    为什么不再动 `remaining()`：`fetch_pair()` 是**先 `spend(1)` 再 query**，失败请求
    早就已经算进 `calls` 了；再把 failures 叠进剩余额度就是重复扣减。这里只补
    「失败计数」这一个可观测字段 —— 事故当天账本里 `failures=0`，等于事后复盘
    完全看不出「有多少次是打水漂的」。
    """
    fn = getattr(guard, "note_failure", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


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


def _incremental_main(args: Any, db_abs: str) -> int:
    """`--incremental` 分支：读计划 → （dry-run 只打印）→ 配对抓取写入 → 汇总。"""
    end_date = args.end or _dt.now().strftime("%Y-%m-%d")
    if not os.path.exists(db_abs):
        print("✗ 目标库不存在：%s（增量模式不建表；先用全量 rebuild 建首段）" % db_abs)
        return 2
    # dry-run 用只读连接：连 `-shm` 都不该被这次「看一眼」创建出来。
    if args.execute:
        conn = sqlite3.connect(db_abs, timeout=60)
    else:
        conn = sqlite3.connect(
            "file:%s?mode=ro" % str(db_abs).replace("\\", "/"), uri=True, timeout=10)
    try:
        missing = [t for t in (TABLE_RAW, TABLE_ADJ) if not table_exists(conn, t)]
        if missing:
            print("✗ 缺表 %s（增量模式不建表/不 DROP；请先跑全量 rebuild）" % missing)
            return 2
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
        tasks, skipped = plan_incremental(conn, symbols, end_date)
        print("增量计划：end=%s 待抓 %d 只 / 跳过 %d 只%s"
              % (end_date, len(tasks), len(skipped),
                 ("（--symbols 指定 %d 只）" % len(symbols)) if symbols else "（universe=库内全部票）"))
        for s in skipped[:10]:
            print("  · 跳过 %s：%s" % (s["symbol"], s["reason"]))
        if not args.execute:
            for t in tasks[:10]:
                print("  → 待抓 %s：%s~%s" % (t["symbol"], t["start"], t["end"]))
            if len(tasks) > 10:
                print("  → …… 其余 %d 只" % (len(tasks) - 10))
            print("\n✓ dry-run 完成：未联网、未写任何库（生产库需 --execute + --yes）。")
            return 0
        if not tasks:
            print("✓ 无需增量（全部已最新）。")
            return 0

        quota_path = args.quota_path or default_quota_path(db_abs)
        import bs_guard
        guard = bs_guard.Guard(path=quota_path)
        print("✓ bs_guard 额度：%s（今日剩余 %s 次，需 %d 次）"
              % (quota_path, guard.remaining(), 2 * len(tasks)))

        res = run_incremental(conn, tasks, skipped, db_abs=db_abs, guard=guard,
                              end_date=end_date,
                              commit_every=args.commit_every or INCREMENTAL_COMMIT_EVERY)
        print("\n" + summarize_incremental(res))
        # 退出码只区分「结构性失败」与「跑完了」：
        #   * 部分票失败但确实写了数据 → 0（否则 4 只退市票会让因子链永久停摆，
        #     失败明细已经逐条打印 + INCR_RESULT 计数，不算吞错）；
        #   * 一只都没写成、却有人失败 → 3（真的没更新，必须让调度器判红）；
        #   * 因连续网络错误主动中断 → 4（**不能算成功**：剩下的票还没抓，
        #     算成功会让调度器认为今天跑过了、当天不再重试，缺口就那样留到明天）。
        if res.get("aborted"):
            print("✗ %s；退出码 4" % res["aborted"])
            return 4
        if not res["updated"] and res["failed"]:
            print("✗ 本次增量一条都没写成功（%d 只失败），退出码 3" % len(res["failed"]))
            return 3
        return 0
    finally:
        conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="价格口径修复：raw/hfq 两表分离重抓（§8.9 I）")
    ap.add_argument("--db", default="", help="sqlite 路径（全量模式禁止生产 data/；增量模式可用生产库+两锁）")
    ap.add_argument("--symbols", default="", help="逗号分隔的 6 位票码（小样本用）")
    ap.add_argument("--start", default="", help="全量模式起点，默认 2021-01-01")
    ap.add_argument("--end", default="",
                    help="收尾日期；增量模式默认今天，全量模式默认 2021-12-31")
    ap.add_argument("--incremental", action="store_true",
                    help="每日增量：按每票 MAX(两表) + 1 天起，raw/hfq 配对写两表")
    ap.add_argument("--commit-every", type=int, default=0,
                    help="增量模式每 N 票落一次 progress（默认 %d）" % INCREMENTAL_COMMIT_EVERY)
    ap.add_argument("--yes", action="store_true",
                    help="确认写入生产库（非交互环境必须显式给；仅增量模式用得到）")
    ap.add_argument("--reset", action="store_true", help="先 DROP 两表再建（仅隔离库）")
    ap.add_argument("--rename-legacy", action="store_true", help="演示旧表改名留证 SQL")
    ap.add_argument("--execute", action="store_true", help="真正落盘/联网；默认 dry-run")
    ap.add_argument("--quota-path", default="",
                    help="bs_guard 额度文件；生产默认 data/bs_quota.json，隔离库默认 temp")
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
        print("✗ 执行模式必须给 --db <库路径>（--show-plan 除外）")
        return 2

    print("=" * 72)
    print("rebuild_daily — raw/hfq 两表分离重抓（%s%s）"
          % ("EXECUTE" if args.execute else "DRY-RUN",
             " / 增量模式" if args.incremental else ""))
    print("=" * 72)

    # 1) 目标库判定
    #    全量重抓 → 只准隔离库（assert_isolated_db 原样保留，语义零改动）；
    #    增量追加 → 生产库需 --execute + --yes 两道令牌（resolve_incremental_target）。
    if args.incremental:
        try:
            db_abs = resolve_incremental_target(args.db, execute=args.execute,
                                                yes=args.yes)
        except RefuseError as exc:
            print("✗", exc)
            return 2
        print("✓ 目标库：%s（%s%s）"
              % (db_abs,
                 "生产库" if is_prod_db(args.db) else "隔离库",
                 ("·dry-run 只读，未联网未写库" if not args.execute
                  else ("·两锁已通过" if is_prod_db(args.db) else ""))))
        return _incremental_main(args, db_abs)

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

    args.start = args.start or "2021-01-01"
    args.end = args.end or "2021-12-31"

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
